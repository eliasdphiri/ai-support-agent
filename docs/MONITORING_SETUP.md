# Monitoring & Alerting Setup Guide

This guide provides step-by-step instructions for deploying the production monitoring infrastructure for the AI Customer Support Agent.

## Table of Contents
1. [Prerequisites](#prerequisites)
2. [Prometheus Setup](#prometheus-setup)
3. [Grafana Dashboard Import](#grafana-dashboard-import)
4. [Alert Configuration](#alert-configuration)
5. [Metrics Instrumentation](#metrics-instrumentation)
6. [Testing & Validation](#testing--validation)
7. [Troubleshooting](#troubleshooting)

---

## Prerequisites

### Required Components
- **Kubernetes Cluster** (EKS, GKE, or AKS)
- **Prometheus** (v2.40+)
- **Grafana** (v8.0+)
- **Prometheus AlertManager** (v0.25+)
- **PagerDuty** account (for critical alerts)

### Required Access
- Kubernetes cluster admin privileges
- Grafana admin access
- PagerDuty API key
- AWS CloudWatch access (for cost metrics)

---

## Prometheus Setup

### 1. Deploy Prometheus Operator

Using Helm:

```bash
# Add Prometheus community Helm repo
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

# Install Prometheus Operator
helm install prometheus prometheus-community/kube-prometheus-stack \
  --namespace monitoring \
  --create-namespace \
  --set prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues=false \
  --set prometheus.prometheusSpec.retention=30d \
  --set prometheus.prometheusSpec.storageSpec.volumeClaimTemplate.spec.resources.requests.storage=100Gi
```

### 2. Configure ServiceMonitor

Create a ServiceMonitor to scrape AI agent metrics. It selects the
`ai-support-agent-metrics` Service from `k8s/service.yaml` (namespace
`ai-support`, port `metrics`). `jobLabel: app` makes the scrape job name
`ai-agent`, which is the job name the alert rules and dashboards use:

```yaml
# ai-agent-servicemonitor.yaml
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: ai-agent-metrics
  namespace: monitoring
  labels:
    app: ai-agent
spec:
  jobLabel: app
  namespaceSelector:
    matchNames:
      - ai-support
  selector:
    matchLabels:
      app: ai-agent
      component: metrics
  endpoints:
  - port: metrics
    interval: 30s
    path: /metrics
    scheme: http
```

Apply the configuration:

```bash
kubectl apply -f ai-agent-servicemonitor.yaml
```

### 3. Expose Metrics Endpoint

The application already exposes Prometheus metrics. The metrics are defined
in `monitoring/metrics_exporter.py` and served by `src/main.py`:

- on the dedicated metrics port `PROMETHEUS_PORT` (default `9090`) at `/metrics`,
  which is the port the ServiceMonitor above scrapes
- on the API port (default `8000`) at `/metrics`

Set `METRICS_ENABLED=false` to turn both off. Check the endpoint from a pod:

```bash
kubectl exec -n ai-support deploy/ai-support-agent -- curl -s http://localhost:9090/metrics | grep ai_agent_
```

For local development, `docker-compose up -d` starts Prometheus (port 9091)
and Grafana (port 3000) with `monitoring/prometheus.yml`, the alert rules and
both dashboards already loaded.

---

## Grafana Dashboard Import

### 1. Access Grafana

Forward Grafana port to local machine:

```bash
kubectl port-forward -n monitoring svc/prometheus-grafana 3000:80
```

Access Grafana at: `http://localhost:3000`

**Default credentials:**
- Username: `admin`
- Password: Retrieved via: `kubectl get secret -n monitoring prometheus-grafana -o jsonpath="{.data.admin-password}" | base64 --decode`

### 2. Configure Prometheus Data Source

1. Navigate to **Configuration**  **Data Sources**
2. Click **Add data source**
3. Select **Prometheus**
4. Configure:
   - **Name**: Prometheus
   - **URL**: `http://prometheus-kube-prometheus-prometheus.monitoring:9090`
   - **Access**: Server (default)
5. Click **Save & Test**

### 3. Import Operations Dashboard

**Option A: Via UI**

1. Click **+** icon  **Import**
2. Upload `monitoring/grafana-operations-dashboard.json`
3. Select Prometheus data source
4. Click **Import**

**Option B: Via API**

The API expects the dashboard JSON wrapped in a `dashboard` field:

```bash
jq '{dashboard: ., overwrite: true}' monitoring/grafana-operations-dashboard.json | \
  curl -X POST http://admin:password@localhost:3000/api/dashboards/db \
    -H "Content-Type: application/json" \
    -d @-
```

### 4. Import Cost Dashboard

Repeat the import process with `monitoring/grafana-cost-dashboard.json`

**Dashboard URLs after import:**
- Operations: `http://localhost:3000/d/ai-support-ops-001`
- Cost Monitoring: `http://localhost:3000/d/ai-support-cost-001`

---

## Alert Configuration

### 1. Deploy Alert Rules

`monitoring/prometheus-alert-rules.yml` is a plain Prometheus rule file (it
is not a Kubernetes manifest). With a standalone Prometheus, load it as a
ConfigMap and reference it under `rule_files`:

```bash
kubectl create configmap prometheus-ai-agent-rules \
  --from-file=monitoring/prometheus-alert-rules.yml \
  -n monitoring
```

**With the Prometheus Operator, apply it as a PrometheusRule:**

```yaml
# prometheus-rule.yaml
apiVersion: monitoring.coreos.com/v1
kind: PrometheusRule
metadata:
  name: ai-agent-alerts
  namespace: monitoring
  labels:
    prometheus: kube-prometheus
spec:
  # Paste the content of the "groups:" key from
  # monitoring/prometheus-alert-rules.yml here. It holds five groups:
  # ai_agent_critical_alerts, ai_agent_availability_alerts,
  # ai_agent_quality_alerts, ai_agent_resource_alerts, ai_agent_llm_alerts
  groups: []
```

```bash
kubectl apply -f prometheus-rule.yaml
```

### 2. Configure AlertManager

Create AlertManager configuration with PagerDuty integration:

```yaml
# alertmanager-config.yaml
apiVersion: v1
kind: Secret
metadata:
  name: alertmanager-prometheus-kube-prometheus-alertmanager
  namespace: monitoring
type: Opaque
stringData:
  alertmanager.yaml: |
    global:
      resolve_timeout: 5m
      pagerduty_url: https://events.pagerduty.com/v2/enqueue
    
    route:
      group_by: ['alertname', 'severity']
      group_wait: 10s
      group_interval: 5m
      repeat_interval: 4h
      receiver: 'pagerduty-critical'
      routes:
      - match:
          severity: warning
        receiver: 'pagerduty-warning'
        continue: true
      - match:
          severity: critical
        receiver: 'pagerduty-critical'
    
    receivers:
    - name: 'pagerduty-critical'
      pagerduty_configs:
      - service_key: '<YOUR_PAGERDUTY_SERVICE_KEY>'
        severity: 'critical'
        description: '{{ .CommonAnnotations.summary }}'
        details:
          firing: '{{ .Alerts.Firing | len }}'
          resolved: '{{ .Alerts.Resolved | len }}'
          description: '{{ .CommonAnnotations.description }}'
          runbook: '{{ .CommonAnnotations.runbook }}'
    
    - name: 'pagerduty-warning'
      pagerduty_configs:
      - service_key: '<YOUR_PAGERDUTY_SERVICE_KEY>'
        severity: 'warning'
        description: '{{ .CommonAnnotations.summary }}'
```

Apply the configuration:

```bash
kubectl apply -f alertmanager-config.yaml
```

### 3. Test Alerts

The application has no fault injection endpoints. To test the notification
path, send a test alert straight to AlertManager:

```bash
kubectl port-forward -n monitoring svc/prometheus-kube-prometheus-alertmanager 9093:9093

amtool alert add HighErrorRate severity=critical \
  --annotation=summary="Test alert" \
  --alertmanager.url=http://localhost:9093
```

Verify the alert rules in Prometheus:
- Navigate to `http://localhost:9090/alerts`
- Look for the `HighErrorRate` alert (inactive while the error rate is normal)

---

## Metrics Instrumentation

### Exposed Metrics

All metrics are defined in `monitoring/metrics_exporter.py`. Prometheus
exposes counters with a `_total` suffix and the deployment info metric with
an `_info` suffix; these are the names to use in queries.

#### Counter Metrics

| Metric | Labels | Updated by |
|--------|--------|------------|
| `ai_agent_tickets_processed_total` | `category`, `environment`, `channel` | `track_ticket_processing` |
| `ai_agent_tickets_resolved_auto_total` | `category`, `confidence_tier` | `track_ticket_processing` |
| `ai_agent_tickets_escalated_total` | `category`, `escalation_reason` | `track_ticket_processing` |
| `ai_agent_http_requests_total` | `method`, `endpoint`, `status` | request middleware in `src/main.py` |
| `ai_agent_http_requests_rejected_total` | `reason` | authentication and rate limit checks in `src/security.py` |
| `ai_agent_llm_api_requests_total` | `provider`, `model`, `status` | `track_llm_call` |
| `ai_agent_llm_api_errors_total` | `provider`, `error_type` | `track_llm_call` |
| `ai_agent_llm_tokens_total` | `provider`, `model`, `token_type` | `track_llm_call` |
| `ai_agent_llm_api_cost_dollars_total` | `provider`, `model` | `track_llm_call` |
| `ai_agent_aws_compute_cost_dollars_total` | `resource_type` | not set by the application |
| `ai_agent_aws_database_cost_dollars_total` | `service` | not set by the application |
| `ai_agent_aws_infrastructure_cost_dollars_total` | none | not set by the application |
| `ai_agent_vector_db_cost_dollars_total` | none | not set by the application |
| `ai_agent_monitoring_cost_dollars_total` | `tool` | not set by the application |
| `ai_agent_total_monthly_cost_dollars_total` | none | not set by the application |

#### Histogram Metrics

| Metric | Labels | Updated by |
|--------|--------|------------|
| `ai_agent_response_duration_milliseconds` | none | `track_ticket_processing` |
| `ai_agent_llm_response_duration_seconds` | `provider`, `model` | `track_llm_call` |
| `ai_agent_vector_search_duration_milliseconds` | none | not set by the application |
| `ai_agent_database_query_duration_milliseconds` | `query_type` | not set by the application |

#### Gauge Metrics

| Metric | Labels | Updated by |
|--------|--------|------------|
| `ai_agent_queue_depth` | `priority` | `update_queue_metrics` (Redis lists `queue:high`, `queue:medium`, `queue:low`) |
| `ai_agent_db_connections_active` | none | `update_db_connection_metrics` |
| `ai_agent_db_connections_idle` | none | `update_db_connection_metrics` |
| `ai_agent_db_connections_max` | none | `update_db_connection_metrics` |
| `ai_agent_llm_token_budget_hourly` | none | `set_token_budget` (`HOURLY_TOKEN_BUDGET`) |
| `ai_agent_customer_satisfaction_score` | none | not set by the application |
| `ai_agent_confidence_score` | `category` | not set by the application |
| `ai_agent_cost_budget_monthly` | `category` | `update_cost_budget_tracking` (not called by the application) |
| `ai_agent_support_agent_cost_savings_dollars` | none | `update_cost_budget_tracking` (not called by the application) |
| `ai_agent_monthly_cost_savings_dollars` | none | `update_cost_budget_tracking` (not called by the application) |

`ai_agent_deployment_version_info` (labels `version`, `commit_sha`,
`deployed_at`, `python_version`) is set once at startup by `set_deployment_info`.

Metrics marked "not set by the application" are declared so that the
dashboards and alert rules load, but they stay at zero until you feed them
from your own sources (for example a billing export or a CSAT survey tool).
Panels and alerts that depend on them show no data until then.

### Example Instrumentation

```python
from monitoring.metrics_exporter import track_llm_call, track_ticket_processing


@track_llm_call(provider='anthropic', model='claude-sonnet-5-5')
async def call_llm(prompt):
    # Return a dict with a "usage" entry so tokens and cost are tracked:
    # {"text": "...", "usage": {"input_tokens": 120, "output_tokens": 40}}
    ...


@track_ticket_processing
async def process_ticket(ticket, *, environment='production'):
    # Return a dict; these keys drive the ticket counters:
    # {"category": "billing_inquiry", "auto_resolved": True, "confidence": 0.91}
    # {"category": "bug_report", "escalated": True, "escalation_reason": "low_confidence"}
    ...
```

The application uses these decorators in `src/core/agent.py` and
`src/services/llm.py`.

---

## Testing & Validation

### 1. Verify Metrics Collection

Check if Prometheus is scraping metrics:

```bash
# Port-forward Prometheus
kubectl port-forward -n monitoring svc/prometheus-kube-prometheus-prometheus 9090:9090

# Query a metric
curl "http://localhost:9090/api/v1/query?query=ai_agent_tickets_processed_total"
```

### 2. Validate Dashboards

Access each dashboard and verify:

**Operations Dashboard:**
- [ ] All panels load without errors
- [ ] Metrics show realistic data
- [ ] Time range selector works
- [ ] Auto-refresh is enabled (10s)

**Cost Dashboard:**
- [ ] Cost metrics are populated
- [ ] Budget tracking shows percentages
- [ ] ROI calculations are correct

### 3. Test Alert Rules

```bash
# Check if alert rules are loaded
kubectl port-forward -n monitoring svc/prometheus-kube-prometheus-prometheus 9090:9090

# Visit http://localhost:9090/rules
# Verify all alert groups are present
```

### 4. Simulate Alert Conditions

The application has no test or fault injection endpoints, so conditions are
simulated from the outside.

**Test High Queue Depth:**

The queue depth gauge is read every 30 seconds from the Redis lists
`queue:high`, `queue:medium` and `queue:low` (requires `REDIS_URL`).

```bash
# Add 600 entries to the high priority queue (CriticalQueueDepth fires above 500 for 2 minutes)
for i in $(seq 1 600); do
  redis-cli -u "$REDIS_URL" RPUSH queue:high "test-$i" > /dev/null
done

# Clean up
redis-cli -u "$REDIS_URL" DEL queue:high
```

**Test Ticket Metrics:**

```bash
# Submit a ticket and watch ai_agent_tickets_processed_total increase
curl -X POST http://localhost:8000/api/v1/tickets \
  -H "Content-Type: application/json" \
  -d '{"customer_id": "test-1", "subject": "Test", "description": "Monitoring test ticket"}'

curl -s http://localhost:8000/metrics | grep ai_agent_tickets_processed_total
```

---

## Troubleshooting

### Common Issues

#### Dashboards Not Showing Data

**Symptom:** All panels show "No Data"

**Solutions:**
1. Verify Prometheus data source configuration
2. Check if metrics are being scraped:
   ```bash
   # View Prometheus targets
   kubectl port-forward -n monitoring svc/prometheus-kube-prometheus-prometheus 9090:9090
   # Navigate to http://localhost:9090/targets
   ```
3. Ensure ServiceMonitor is created and labels match

#### Alerts Not Firing

**Symptom:** Known issues don't trigger alerts

**Solutions:**
1. Check alert rule syntax:
   ```bash
   promtool check rules monitoring/prometheus-alert-rules.yml
   ```
2. Verify AlertManager is running:
   ```bash
   kubectl get pods -n monitoring | grep alertmanager
   ```
3. Check AlertManager logs:
   ```bash
   kubectl logs -n monitoring alertmanager-prometheus-kube-prometheus-alertmanager-0
   ```

#### High Memory Usage

**Symptom:** Prometheus pod OOMKilled

**Solutions:**
1. Reduce retention period:
   ```bash
   helm upgrade prometheus prometheus-community/kube-prometheus-stack \
     --set prometheus.prometheusSpec.retention=15d
   ```
2. Increase memory limits:
   ```yaml
   prometheus:
     prometheusSpec:
       resources:
         requests:
           memory: 4Gi
         limits:
           memory: 8Gi
   ```

#### Missing Cost Metrics

**Symptom:** Cost dashboard shows no data

**Solutions:**
1. LLM cost panels need LLM traffic: `ai_agent_llm_api_cost_dollars_total` only
   increases when the application calls an LLM provider.
2. The application does not collect infrastructure, vector database or
   monitoring tool costs. Feed the cost counters declared in
   `monitoring/metrics_exporter.py` from your billing source. Example with AWS
   Cost Explorer (requires `boto3`, which is not in `requirements.txt`):
   ```python
   import boto3

   from monitoring.metrics_exporter import aws_infrastructure_cost_dollars

   def add_aws_costs(start: str, end: str) -> None:
       """Add the AWS cost of a finished period (dates as YYYY-MM-DD) to the counter"""
       ce = boto3.client('ce', region_name='us-east-1')
       response = ce.get_cost_and_usage(
           TimePeriod={'Start': start, 'End': end},
           Granularity='DAILY',
           Metrics=['UnblendedCost']
       )
       for day in response['ResultsByTime']:
           aws_infrastructure_cost_dollars.inc(float(day['Total']['UnblendedCost']['Amount']))
   ```
   Call it once per finished day so that each day is counted a single time.

---

## Production Checklist

Before going live, verify:

- [ ] All dashboards imported successfully
- [ ] Prometheus scraping all targets (check `/targets`)
- [ ] Alert rules loaded and valid
- [ ] AlertManager routing configured
- [ ] PagerDuty integration tested
- [ ] Metric retention set appropriately (30 days)
- [ ] Grafana authentication configured
- [ ] Dashboard permissions set
- [ ] SSL/TLS enabled for external access
- [ ] Backup strategy implemented for Prometheus data
- [ ] High availability configured (3+ Prometheus replicas)
- [ ] Runbooks created for each alert
- [ ] Team trained on dashboard interpretation

---

## Maintenance

### Regular Tasks

**Daily:**
- Monitor alert volume in PagerDuty
- Check for dashboard loading issues

**Weekly:**
- Review alert thresholds for accuracy
- Analyze cost trends
- Update runbooks based on incidents

**Monthly:**
- Prune old Prometheus data
- Review and optimize slow queries
- Update dashboard layouts based on team feedback
- Audit PagerDuty escalation policies

---

## Additional Resources

- [Prometheus Documentation](https://prometheus.io/docs/)
- [Grafana Documentation](https://grafana.com/docs/)
- [AlertManager Configuration](https://prometheus.io/docs/alerting/latest/configuration/)
- [PromQL Tutorial](https://prometheus.io/docs/prometheus/latest/querying/basics/)
- [Grafana Dashboard Best Practices](https://grafana.com/docs/grafana/latest/dashboards/build-dashboards/best-practices/)

---

## Support

For issues or questions:
- **GitHub Issues**: https://github.com/eliasdphiri/ai-support-agent/issues
- **Team Slack**: #ai-agent-monitoring

---

**Last Updated:** December 2025
**Document Version:** 1.0
