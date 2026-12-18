import json
import os
import re
import socket
import subprocess
import tempfile
import time
import unittest
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

MODULE = Path(__file__).resolve().parents[1]
ALLOY = os.environ.get("ALLOY_BIN", "alloy")
LOKI = os.environ.get("LOKI_BIN", "loki")


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def get(address, path):
    with urlopen(f"http://127.0.0.1:{address}/{path}", timeout=2) as response:
        return response.read().decode()


def eventually(check, process, seconds=35):
    end = time.monotonic() + seconds
    while time.monotonic() < end and process.poll() is None:
        try:
            if check():
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise AssertionError(f"{process.args[0]} exited or condition timed out")


@contextmanager
def server(root, address, ready, *args):
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(args, cwd=root, stdout=log, stderr=log)
        try:
            eventually(lambda: get(address, ready), proc)
            yield proc
        except AssertionError as error:
            log.seek(0)
            error.add_note(log.read().decode()[-3000:])
            raise
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def local_loki(root, http):
    path = root / "loki.yaml"
    path.write_text(f"""auth_enabled: false
server:
  http_listen_address: 127.0.0.1
  http_listen_port: {http}
  grpc_listen_address: 127.0.0.1
  grpc_listen_port: {port()}
  log_level: warn
common:
  path_prefix: {root}/loki
  instance_addr: 127.0.0.1
  replication_factor: 1
  ring:
    kvstore:
      store: inmemory
  storage:
    filesystem:
      chunks_directory: {root}/chunks
      rules_directory: {root}/rules
schema_config:
  configs:
    - from: "2020-01-01"
      store: tsdb
      object_store: filesystem
      schema: v13
      index:
        prefix: index_
        period: 24h
analytics:
  reporting_enabled: false
""")
    return server(root, http, "ready", LOKI, f"-config.file={path}")


def pipeline(root, http, pods):
    config = (MODULE / "alloy.txt").read_text()
    targets = [
        f'{{__meta_kubernetes_namespace="{namespace}", __meta_kubernetes_pod_uid="{uid}", '
        f'__meta_kubernetes_pod_name="pod-{uid}", __meta_kubernetes_pod_container_name="{container}"}}'
        for uid, (namespace, container) in enumerate(pods)
    ]
    config = (
        config[: config.index("discovery.kubernetes")]
        + config[config.index("discovery.relabel") :]
    )
    config = config.replace(
        "discovery.kubernetes.pods.targets", "[" + ",".join(targets) + "]"
    )
    config = config.replace("/var/log/pods", str(root / "pods")).replace(
        "${LOG_LEVEL}", "warn"
    )
    endpoint = "loki-write.logging.svc.cluster.local:3100"
    if endpoint not in config:
        raise ValueError("Cannot redirect loki.write to the test endpoint")
    config = config.replace(endpoint, f"127.0.0.1:{http}")
    path = root / "config.alloy"
    path.write_text(config)
    return path


def append(path, /, **event):
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    with path.open("a") as log:
        log.write(f"{stamp} stdout F {json.dumps({'level': 'info', **event})}\n")


def sent(http):
    return sum(
        float(line.split()[-1])
        for line in get(http, "metrics").splitlines()
        if line.startswith("loki_write_sent_entries_total{")
    )


def checkpointed(storage, paths):
    checkpoint = next(storage.rglob("positions.yml"), None)
    if not checkpoint:
        return False
    offsets = re.findall(r'^\s*: "(\d+)"$', checkpoint.read_text(), re.MULTILINE)
    return sorted(map(int, offsets)) == sorted(path.stat().st_size for path in paths)


def query(http):
    params = urlencode({"query": '{namespace=~".+"}', "since": "5m"})
    data = json.loads(get(http, "loki/api/v1/query_range?" + params))["data"]["result"]
    return Counter(
        (
            stream["stream"]["container"],
            stream["stream"].get("kata_source"),
            json.loads(line)["msg"],
        )
        for stream in data
        for _, line in stream["values"]
    )


class PodLogsTest(unittest.TestCase):
    def test_kata_forwarders_and_checkpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            loki, alloy = port(), port()
            roles = ("cell", "workspace", "browser", "sandbox", "other")
            pods = [("opsforce-test", role) for role in roles] + [("other", "cell")]
            paths = [
                root / f"pods/pod_{uid}/{role}/0.log"
                for uid, (_, role) in enumerate(pods)
            ]
            config = pipeline(root, loki, pods)
            storage = root / "positions"

            def reader():
                return server(
                    root,
                    alloy,
                    "-/ready",
                    ALLOY,
                    "run",
                    "--disable-reporting",
                    f"--server.http.listen-addr=127.0.0.1:{alloy}",
                    f"--storage.path={storage}",
                    str(config),
                )

            append(paths[0], source="browser", msg="browser service listening", seq=1)
            append(paths[1], source="sandbox", msg="kata sandbox runner ready")
            append(paths[2], msg="raw browser")
            append(paths[3], msg="raw sandbox")
            append(paths[4], source="browser", msg="wrong container")
            append(paths[5], source="browser", msg="wrong namespace")
            append(paths[0], source="sandbox", msg="wrong source")
            append(paths[1], source="unbounded", msg="ordinary")
            expected = Counter(
                [
                    ("cell", "browser", "browser service listening"),
                    ("workspace", "sandbox", "kata sandbox runner ready"),
                    ("other", None, "wrong container"),
                    ("cell", None, "wrong namespace"),
                    ("cell", None, "wrong source"),
                    ("workspace", None, "ordinary"),
                ]
            )

            with local_loki(root, loki):
                with reader() as proc:
                    eventually(lambda: query(loki) == expected, proc)
                    self.assertEqual(sent(alloy), 6)
                collected = [paths[i] for i in (0, 1, 4, 5)]
                self.assertTrue(checkpointed(storage, collected))
                append(
                    paths[0],
                    source="browser",
                    msg="browser request",
                    action="request",
                    seq=2,
                )
                expected["cell", "browser", "browser request"] += 1
                with reader() as proc:
                    append(
                        paths[1],
                        source="sandbox",
                        msg="kata sandbox execution finished",
                        result="ok",
                    )
                    expected[
                        "workspace", "sandbox", "kata sandbox execution finished"
                    ] += 1
                    eventually(lambda: query(loki) == expected, proc)
                    self.assertEqual(sent(alloy), 2)
                    eventually(lambda: checkpointed(storage, collected), proc)
                    proc.kill()
                    proc.wait()

                append(
                    paths[1],
                    source="sandbox",
                    msg="kata sandbox execution started",
                    reused=True,
                )
                expected["workspace", "sandbox", "kata sandbox execution started"] += 1
                with reader() as proc:
                    eventually(lambda: query(loki) == expected, proc)
                    self.assertEqual(sent(alloy), 1)


if __name__ == "__main__":
    unittest.main()
