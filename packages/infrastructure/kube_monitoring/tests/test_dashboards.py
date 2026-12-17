import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


INFRA = Path(__file__).resolve().parents[2]
DASHBOARDS = INFRA / "kube_monitoring/dashboards"


def targets(path, title):
    dashboard = json.loads(path.read_text())
    return next(panel["targets"] for panel in dashboard["panels"] if panel["title"] == title and panel.get("targets"))


def check_query(expr, series, samples):
    spec = {
        "tests": [{
            "interval": "1m",
            "input_series": [{"series": name, "values": str(value)} for name, value in series.items()],
            "promql_expr_test": [{
                "expr": expr,
                "eval_time": "0m",
                "exp_samples": [{"labels": labels, "value": value} for labels, value in samples.items()],
            }],
        }]
    }
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.yaml"
        path.write_text(json.dumps(spec))
        subprocess.run(["promtool", "test", "rules", str(path)], check=True)


class DashboardTests(unittest.TestCase):
    def test_vpa_uses_the_provisioned_datasource(self):
        dashboard = json.loads((INFRA / "kube_vpa/dashboard.json").read_text())
        variables = dashboard["templating"]["list"]
        source = next(item for item in variables if item["type"] == "datasource")
        self.assertEqual(source["current"]["value"], "thanos")
        objects = variables + dashboard["panels"] + [t for panel in dashboard["panels"] for t in panel["targets"]]
        for obj in objects:
            if "datasource" in obj:
                self.assertEqual(obj["datasource"]["uid"], "${" + source["name"] + "}")

    @unittest.skipUnless(shutil.which("promtool"), "requires promtool")
    def test_only_pools_with_limits_contribute_to_percentages(self):
        path = INFRA / "kube_karpenter/dashboard.json"
        for resource in ("CPU", "Memory"):
            expr = targets(path, f"NodePool {resource} % Limits")[0]["expr"].replace("$nodepool", ".*")
            labels = f'resource_type="{resource.lower()}"'
            series = {
                f'karpenter_nodepools_usage{{nodepool="limited",{labels}}}': 25,
                f'karpenter_nodepools_usage{{nodepool="other",{labels}}}': 100,
            }
            check_query(expr, series, {})
            series[f'karpenter_nodepools_limit{{nodepool="limited",{labels}}}'] = 100
            check_query(expr, series, {"{}": 0.25})

    @unittest.skipUnless(shutil.which("promtool"), "requires promtool")
    def test_browser_uses_one_parent_until_named_samples_exist(self):
        ns = "opsforce-example"
        pod = "browser-abc-123"
        labels = f'job="kubelet",metrics_path="/metrics/cadvisor",namespace="{ns}",pod="{pod}"'
        metric = "container_memory_working_set_bytes"
        series = {
            f'{metric}{{{labels},id="/pod.slice"}}': 125,
            f'{metric}{{{labels},image="sandbox",id="/pod.slice/cri.scope"}}': 120,
            f'{metric}{{{labels},image="pause",container="POD"}}': 5,
        }
        for dashboard, title, output in [
            ("compute-namespace-pods", "Memory Usage (w/o cache)", f'{{pod="{pod}"}}'),
            ("compute-pod", "Memory Usage (WSS)", '{container="browser"}'),
        ]:
            expr = targets(DASHBOARDS / f"{dashboard}.json", title)[0]["expr"]
            expr = expr.replace("$cluster", "").replace("$namespace", ns).replace("$pod", pod)
            check_query(expr, series, {output: 125})
            named = f'{metric}{{{labels},image="browser",container="browser"}}'
            check_query(expr, {**series, named: 95}, {output: 95})


if __name__ == "__main__":
    unittest.main()
