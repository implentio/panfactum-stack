locals {
  reliability_enabled = nonsensitive(var.reliability_alerts.slack_webhook_url != null)
  reliability_rules   = yamldecode(nonsensitive(var.reliability_alerts.rules_yaml))
  reliability_names = sort(distinct(concat(
    flatten([for group in local.reliability_rules.groups : [for rule in group.rules : rule.alert]]),
    tolist(nonsensitive(var.reliability_alerts.external_alerts))
  )))
  reliability_secret_name = "alertmanager-reliability-slack"
  reliability_config = {
    route = {
      receiver        = "unrouted"
      group_by        = ["alertname", "namespace"]
      group_wait      = "1m"
      group_interval  = "15m"
      repeat_interval = "12h"
      routes = [{
        receiver = "reliability-slack"
        matchers = ["alertname=~\"${join("|", local.reliability_names)}\""]
      }]
    }
    receivers = [
      { name = "unrouted" },
      {
        name = "reliability-slack"
        slack_configs = [{
          api_url_file  = "/etc/alertmanager/secrets/${local.reliability_secret_name}/url"
          send_resolved = true
          title         = "[{{ .Status | toUpper }}] {{ .CommonLabels.alertname }} {{ .CommonLabels.namespace }}"
          text          = "{{ range .Alerts }}{{ or .Annotations.summary .Labels.alertname }}{{ with .Labels.pod }} Pod {{ . }}{{ end }}{{ with .Labels.container }} ({{ . }}){{ end }}\n{{ end }}"
        }]
      }
    ]
  }
}

resource "kubernetes_secret" "reliability_slack" {
  count = local.reliability_enabled ? 1 : 0

  metadata {
    name      = local.reliability_secret_name
    namespace = local.namespace
    labels    = module.util_alertmanager.labels
  }

  data = {
    url = var.reliability_alerts.slack_webhook_url
  }

  lifecycle {
    precondition {
      condition     = length(local.reliability_names) > 0 && alltrue([for name in local.reliability_names : can(regex("^[a-zA-Z_][a-zA-Z0-9_]*$", name))])
      error_message = "List at least one exact alert name and use only letters, numbers and underscores."
    }
  }
}
