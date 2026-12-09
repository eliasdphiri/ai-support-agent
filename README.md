# AI Customer Support Agent

[![tests](https://github.com/eliasdphiri/ai-support-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/eliasdphiri/ai-support-agent/actions/workflows/tests.yml) [![charm](https://github.com/eliasdphiri/ai-support-agent/actions/workflows/charm.yml/badge.svg)](https://github.com/eliasdphiri/ai-support-agent/actions/workflows/charm.yml)

A FastAPI service that reads a support ticket, classifies it with an LLM, drafts a reply, and then makes one decision: send the reply automatically, or hand the ticket to a human. It ships with Prometheus metrics, Grafana dashboards, alert rules, and Docker and Kubernetes deployment files.

The service is built to keep working when its dependencies are missing. With no LLM keys, no database and no Redis it still starts, accepts tickets, and escalates every one of them to a human agent instead of failing.

## Status

This is a reference implementation. The table separates what runs and is tested in this repository from what is provided as configuration, and from what is planned.

| Area | State | Notes |
|---|---|---|
| Ticket API (create, fetch) | Implemented, tested | `src/main.py` |
| LLM classification and reply drafting | Implemented, tested with stubbed providers | `src/core/agent.py`, `src/services/llm.py` |
| Confidence-based escalation | Implemented, tested | Threshold set by `AI_CONFIDENCE_THRESHOLD` |
| Provider fallback (primary, then secondary) | Implemented, tested with stubbed providers | Anthropic first, OpenAI second by default |
| Ticket storage | Implemented, tested | PostgreSQL when configured, in-memory otherwise. The two tests that need a live PostgreSQL run when `TEST_DATABASE_URL` is set, as it is in the automated run on every push |
| API key authentication | Implemented, tested | `X-API-Key` header on the ticket endpoints, keys from `API_KEYS` (see [Authentication](#authentication)) |
| Rate limiting | Implemented, tested | Sliding window per API key, kept in process memory (see [Rate limiting](#rate-limiting)) |
| Health reporting | Implemented, tested | `GET /health` |
| Prometheus metrics | Implemented, tested | `GET /metrics` and a dedicated metrics port |
| Grafana dashboards and alert rules | Provided | Files parse in tests; not all panels have a data source yet (see [Monitoring](#monitoring)) |
| Docker image | Provided, built on every push | The automated run builds the image, starts the container, waits for `/health`, and checks that tickets are refused without the API key and accepted with it |
| Docker Compose | Provided | Checked statically by the tests; run it in your own environment |
| Kubernetes manifests | Provided | Checked statically by the tests; not applied to a cluster as part of this repository |
| Rock (Rockcraft) | Provided | `rockcraft.yaml`: Ubuntu 24.04 base, Pebble service, unprivileged user. Checked statically by the tests; built by the `charm` workflow (see [Deploy with Juju](#deploy-with-juju)) |
| Juju charm | Implemented, unit tested | `charm/`: configuration, Juju secrets, Pebble health check, status reporting, Prometheus relation. The `charm` workflow deploys it to MicroK8s |
| Knowledge-base retrieval, conversation memory, shared rate limit store | Planned | See [Roadmap](#roadmap) |

No live LLM calls are made by the test suite, so no LLM key is needed to run it.

## How it works

```mermaid
flowchart TD
    A[POST /api/v1/tickets] --> B[Validate payload]
    B --> C{LLM provider configured?}
    C -- no --> H[Escalate: llm_unavailable]
    C -- yes --> D[Primary provider]
    D -- fails --> E[Fallback provider]
    E -- fails --> H
    D --> F{Reply is valid JSON?}
    E --> F
    F -- no --> I[Escalate: invalid_llm_response]
    F -- yes --> G{Confidence at or above threshold?}
    G -- no --> J[Escalate: low_confidence]
    G -- yes --> K[Resolve automatically]
    H --> L[Store ticket, record metrics]
    I --> L
    J --> L
    K --> L
```

Each ticket ends in one of four outcomes:

| Outcome | `auto_resolved` | `escalation_reason` | When |
|---|---|---|---|
| Resolved automatically | `true` | `null` | The model's confidence is at or above `AI_CONFIDENCE_THRESHOLD` |
| Escalated | `false` | `low_confidence` | The model answered but was not confident enough |
| Escalated | `false` | `invalid_llm_response` | The reply could not be parsed or failed validation |
| Escalated | `false` | `llm_unavailable` | No provider is configured, or every configured provider failed |

Tickets are classified into `technical_support`, `billing_inquiry`, `feature_request`, `bug_report`, `account_management` or `general_inquiry`.

## Design decisions

| Decision | Reason |
|---|---|
| Escalate on any doubt | A wrong automatic answer costs more than a ticket that waits for a person. Missing keys, provider errors, malformed replies and low confidence all end in escalation, never in a 500. |
| Every dependency is optional | The service starts without LLM keys, PostgreSQL or Redis and reports what is missing on `/health`. This keeps local development and demos to one command. |
| Closed by default outside development | With no `API_KEYS`, the ticket endpoints are open only when `APP_ENV` is `development` or `test`. Any other environment answers `503`, so a deployment with a missing secret is never open by accident. |
| Ticket text is treated as data | The ticket is wrapped in `<ticket>` tags and the system prompt tells the model not to follow instructions found inside it. |
| Structured replies | The model is asked for a JSON object with `category`, `confidence` and `response`. The reply is validated, confidence is clamped to the range 0 to 1, and unknown categories fall back to `general_inquiry`. |
| Bounded request latency | One retry per provider and a per-request timeout (`LLM_TIMEOUT_SECONDS`) keep the worst case predictable. |
| Bounded metric cardinality | HTTP metrics are labelled by route template (`/api/v1/tickets/{ticket_id}`), not by raw path. |
| Cost visibility | Token usage and estimated cost are recorded per provider and model on every LLM call. |

## Quick start

Requires Python 3.11 or newer. No credentials are needed for a first run.

```bash
git clone https://github.com/eliasdphiri/ai-support-agent.git
cd ai-support-agent

python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

pip install -r requirements-dev.txt

pytest                          # run the test suite
python -m uvicorn src.main:app --port 8000
```

Submit a ticket:

```bash
curl -X POST http://localhost:8000/api/v1/tickets \
  -H "Content-Type: application/json" \
  -d '{"customer_id": "cust_12345", "subject": "Unable to access dashboard", "description": "Getting 403 error when trying to log in", "priority": "high", "channel": "email"}'
```

Without an LLM key the ticket is accepted and escalated:

```json
{
  "ticket_id": "TKT-5F6E8D0956F2",
  "status": "open",
  "category": "general_inquiry",
  "confidence": null,
  "auto_resolved": false,
  "escalated": true,
  "escalation_reason": "llm_unavailable",
  "response": null,
  "message": "Ticket received and escalated to a human agent"
}
```

To enable automatic replies, copy `.env.example` to `.env` and set `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or both. To require an API key on the ticket endpoints, set `API_KEYS` (see [Authentication](#authentication)).

## API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/tickets` | Create a ticket, classify it, and resolve or escalate it. Needs an API key, rate limited |
| `GET` | `/api/v1/tickets/{ticket_id}` | Fetch a stored ticket. Needs an API key, rate limited |
| `GET` | `/health` | Dependency status for liveness and readiness probes |
| `GET` | `/metrics` | Prometheus metrics |
| `GET` | `/` | Service name and version |
| `GET` | `/docs`, `/redoc` | Interactive documentation with an Authorize button for the API key, served only when `DEBUG=true` |

Ticket payload:

| Field | Type | Required | Rules |
|---|---|---|---|
| `customer_id` | string | yes | 1 to 100 characters |
| `subject` | string | yes | 1 to 500 characters |
| `description` | string | yes | 1 to 10,000 characters |
| `priority` | string | no | `low`, `medium` (default) or `high` |
| `channel` | string | no | 1 to 20 characters, default `api` |

Health response, with nothing configured:

```json
{
  "status": "degraded",
  "version": "2.4.1",
  "environment": "development",
  "uptime_seconds": 121,
  "authentication": "not_configured",
  "checks": {
    "database": "not_configured",
    "redis": "not_configured",
    "llm_api": "not_configured"
  }
}
```

`/health` answers `200` whenever the process is serving requests. The `status` field is `healthy` when every dependency is available and `degraded` otherwise, because the service keeps accepting tickets in degraded mode. The `authentication` field is `configured` once at least one API key is set; it does not change `status`.

### Authentication

The ticket endpoints require an API key in the `X-API-Key` header. `/health`, `/metrics` and `/` need no key, so probes and Prometheus keep working.

```bash
curl -X POST http://localhost:8000/api/v1/tickets \
  -H "Content-Type: application/json" \
  -H "X-API-Key: $API_KEY" \
  -d '{"customer_id": "cust_12345", "subject": "Unable to access dashboard", "description": "Getting 403 error when trying to log in"}'
```

Accepted keys are listed in `API_KEYS`, separated by commas. Give each client its own key, and rotate a key by adding the new one before removing the old one. A key can be generated with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

| Situation | Ticket endpoints answer |
|---|---|
| Key matches one of `API_KEYS` | The normal response |
| Key missing or wrong | `401` with `{"detail": "Invalid or missing API key"}` and a `WWW-Authenticate: APIKey` header |
| No keys configured, `APP_ENV` is `development` or `test` | The normal response, no key needed. A warning is logged at startup |
| No keys configured, any other `APP_ENV` | `503` with a message that API keys are not configured |

Keys are compared in constant time and are never written to logs or error responses. They travel in a header, so serve the API over TLS. The Docker image sets `APP_ENV=production`: a container started without `API_KEYS` answers `/health` but refuses ticket requests.

### Rate limiting

Each API key may send `RATE_LIMIT_REQUESTS` requests to the ticket endpoints in any `RATE_LIMIT_WINDOW_SECONDS` (60 requests per 60 seconds by default). While the endpoints are open without keys, requests are counted per client address instead. A request over the limit gets `429` with `{"detail": "Rate limit exceeded"}` and a `Retry-After` header holding the seconds to wait. Requests rejected with `401` do not count, and `RATE_LIMIT_REQUESTS=0` turns the limiter off.

The limiter is kept in process memory, one per worker or replica. With three replicas a client can send up to three times the configured limit, and the counts start again when a process restarts. One limit across all replicas needs a shared store such as Redis, which is on the [Roadmap](#roadmap). Behind a reverse proxy the client address is the proxy's unless uvicorn is told to trust it (`FORWARDED_ALLOW_IPS`), so set API keys there to give each client its own limit.

## Configuration

Settings are read from environment variables or a `.env` file. The full list with defaults is in `src/config.py`, and `.env.example` is a ready-to-copy template. Values left empty or still set to `CHANGE_ME` count as not configured.

| Variable | Default | Effect |
|---|---|---|
| `APP_ENV` | `development` | Environment name on `/health` and in metrics. Outside `development` and `test` the ticket endpoints refuse requests until `API_KEYS` is set |
| `API_KEYS` | none | Comma-separated keys accepted in the `X-API-Key` header on the ticket endpoints |
| `RATE_LIMIT_REQUESTS` | `60` | Requests per client and window on the ticket endpoints; `0` disables the limiter |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Length of the rate limit window |
| `ANTHROPIC_API_KEY` | none | Enables the Anthropic provider |
| `OPENAI_API_KEY` | none | Enables the OpenAI provider |
| `LLM_PRIMARY_PROVIDER` / `LLM_PRIMARY_MODEL` | `anthropic` / `claude-sonnet-5-5` | Provider and model tried first |
| `LLM_FALLBACK_PROVIDER` / `LLM_FALLBACK_MODEL` | `openai` / `gpt-4` | Provider and model tried second |
| `LLM_TIMEOUT_SECONDS` | `30` | Timeout per LLM request |
| `LLM_MAX_TOKENS` | `4096` | Output limit per LLM request |
| `AI_CONFIDENCE_THRESHOLD` | `0.75` | Minimum confidence for an automatic reply |
| `DATABASE_URL` | none | PostgreSQL connection; without it tickets live in process memory and are lost on restart |
| `REDIS_URL` | none | Redis connection, used for health reporting and queue depth metrics |
| `METRICS_ENABLED` | `true` | Serves `/metrics` and the metrics port |
| `PROMETHEUS_PORT` | `9090` | Dedicated metrics port |
| `HOURLY_TOKEN_BUDGET` | `1000000` | Published as a gauge for the token budget alert |
| `DEBUG` | `false` | Serves `/docs` and `/redoc`, enables auto reload |

To use PostgreSQL locally:

```bash
docker-compose up -d postgres redis
python scripts/init_db.py
```

## Monitoring

| File | Contents |
|---|---|
| `monitoring/metrics_exporter.py` | Metric definitions and the decorators that record them |
| `monitoring/prometheus.yml` | Scrape configuration for the Compose stack |
| `monitoring/prometheus-alert-rules.yml` | 22 alert rules in five groups: critical, availability, quality, resources, LLM |
| `monitoring/grafana-operations-dashboard.json` | Operations dashboard: ticket rate, resolution rate, latency, errors |
| `monitoring/grafana-cost-dashboard.json` | Cost dashboard: LLM spend, token usage, budgets |
| `monitoring/grafana/provisioning/` | Data source and dashboard provisioning for Grafana |
| `docs/MONITORING_SETUP.md` | Setup guide |

Metrics the service records today:

| Metric | Type | Labels |
|---|---|---|
| `ai_agent_tickets_processed_total` | counter | category, environment, channel |
| `ai_agent_tickets_resolved_auto_total` | counter | category, confidence_tier |
| `ai_agent_tickets_escalated_total` | counter | category, escalation_reason |
| `ai_agent_http_requests_total` | counter | method, endpoint, status |
| `ai_agent_http_requests_rejected_total` | counter | reason (`missing_api_key`, `invalid_api_key`, `rate_limited`) |
| `ai_agent_llm_api_requests_total` | counter | provider, model, status |
| `ai_agent_llm_api_errors_total` | counter | provider, error_type |
| `ai_agent_llm_tokens_total` | counter | provider, model, token_type |
| `ai_agent_llm_api_cost_dollars_total` | counter | provider, model |
| `ai_agent_response_duration_milliseconds` | histogram | none |
| `ai_agent_llm_response_duration_seconds` | histogram | provider, model |
| `ai_agent_queue_depth` | gauge | priority (needs Redis) |
| `ai_agent_db_connections_active`, `_idle`, `_max` | gauge | none (needs PostgreSQL) |
| `ai_agent_llm_token_budget_hourly` | gauge | none |
| `ai_agent_deployment_version` | info | version, commit, deploy time |

The exporter also defines series for infrastructure cost, customer satisfaction, vector search and database query timing. Nothing in this service writes to them yet, so the dashboard panels and alerts built on those series stay empty until a source is connected (a billing export or a feedback endpoint, for example).

LLM cost is an estimate from token counts and the list prices in `LLM_PRICING`. Update that table when provider prices change.

## Deployment

| Target | Files | What is included |
|---|---|---|
| Docker | `Dockerfile`, `.dockerignore` | Application image |
| Docker Compose | `docker-compose.yml`, `nginx/nginx.conf` | API, PostgreSQL, Redis, Prometheus, Grafana, Jaeger, Nginx, plus pgAdmin and Redis Commander for development |
| Kubernetes | `k8s/` | Namespace, ConfigMap, Secrets template, Deployment, Services, Ingress, HorizontalPodAutoscaler, PodDisruptionBudget, ServiceAccount |
| Juju on Kubernetes | `rockcraft.yaml`, `charm/` | Rock and Kubernetes charm (see [Deploy with Juju](#deploy-with-juju)) |

```bash
# Docker Compose
cp .env.example .env
docker-compose up -d
docker-compose logs -f agent-core

# Kubernetes
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/secrets.yaml
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/ingress.yaml
```

Before deploying:

| Item | Action |
|---|---|
| `k8s/secrets.yaml` | Contains placeholders only. Replace them, or better, supply secrets from your secret manager. |
| `k8s/ingress.yaml` | Hostnames are `example.com` placeholders. Set your own hosts and TLS secret. |
| `k8s/deployment.yaml` | The image reference is a placeholder registry path. Point it at your registry. |
| `docker-compose.yml` | Development passwords and the pgAdmin login are defaults for local use. Change them for any shared environment. |
| `API_KEYS` | Required: the image and the ConfigMap set `APP_ENV=production`, so the ticket endpoints answer `503` until real keys are supplied. On Kubernetes, replace the `api-keys` placeholder in `k8s/secrets.yaml`. The Compose stack runs with `APP_ENV=development` and stays open until `API_KEYS` is set in `.env`. |
| Rate limiting | Counted per pod, so the effective limit is `RATE_LIMIT_REQUESTS` times the number of replicas. The Ingress adds its own limit per client address. |

The tests check these files statically: every YAML and JSON file parses, the environment variables in the Deployment, ConfigMap and Compose file match the settings the application reads, probes and ports match the application, and Ingress backends point at Services that exist. They do not build the image or apply the manifests.

## Deploy with Juju

The service is also packaged for the Canonical stack: a rock built with Rockcraft and a Kubernetes charm written with `ops`, tested on MicroK8s.

| File | Contents |
|---|---|
| `rockcraft.yaml` | Rock on an Ubuntu 24.04 base. Pebble runs `python -m src.main` (the Dockerfile command) as the unprivileged `_daemon_` user, with a health check on `/health` |
| `charm/charmcraft.yaml` | Charm metadata, configuration options, the workload container, the `metrics-endpoint` relation and the pinned `prometheus_scrape` library |
| `charm/src/charm.py` | The charm: builds the Pebble layer from the configuration, reads the Juju secrets, reports the unit status |
| `charm/src/workload.py` | Command, user and port of the workload, and the client for `/health` |
| `charm/tests/unit/` | State transition tests with `ops.testing` |
| `charm/tests/integration/` | Deployment test with Jubilant against a real Juju model |
| `charm/concierge.yaml` | Test environment: MicroK8s with its registry, Juju, Rockcraft, Charmcraft |

Commands, from the repository root on Ubuntu:

| Step | Command |
|---|---|
| Install MicroK8s, Juju and the build tools | `sudo snap install --classic concierge`, then `sudo concierge prepare -c charm/concierge.yaml` |
| Build the rock | `rockcraft pack` |
| Push the rock to the MicroK8s registry | `rockcraft.skopeo --insecure-policy copy --dest-tls-verify=false oci-archive:ai-support-agent_2.4.1_amd64.rock docker://localhost:32000/ai-support-agent:2.4.1` |
| Fetch the charm library and pack the charm | `cd charm && charmcraft fetch-libs && charmcraft pack` |
| Create a model | `juju add-model support` |
| Deploy | `juju deploy ./ai-support-agent-k8s_amd64.charm --resource ai-support-agent-image=localhost:32000/ai-support-agent:2.4.1` |
| Store the API keys in a Juju secret | `juju add-secret agent-api-keys keys=<key-1>,<key-2>` (prints the secret URI) |
| Give the charm access to the secret | `juju grant-secret agent-api-keys ai-support-agent-k8s` |
| Point the charm at the secret | `juju config ai-support-agent-k8s api-keys=<secret URI>` |
| Add LLM keys (optional) | `juju add-secret agent-llm anthropic-api-key=<key>`, grant it, then `juju config ai-support-agent-k8s llm-credentials=<secret URI>` |
| Watch the unit | `juju status --watch 2s` |
| Send metrics to the Canonical Observability Stack | `juju integrate ai-support-agent-k8s:metrics-endpoint prometheus:metrics-endpoint` |

Configuration options:

| Option | Type | Default | Passed to the service as |
|---|---|---|---|
| `app-env` | string | `production` | `APP_ENV` |
| `log-level` | string | `INFO` | `LOG_LEVEL` |
| `api-keys` | secret | none | `API_KEYS`, from the `keys` field of the secret |
| `llm-credentials` | secret | none | `ANTHROPIC_API_KEY` and `OPENAI_API_KEY`, from the `anthropic-api-key` and `openai-api-key` fields |
| `rate-limit-requests` | int | `60` | `RATE_LIMIT_REQUESTS` (counted per unit) |
| `rate-limit-window-seconds` | int | `60` | `RATE_LIMIT_WINDOW_SECONDS` |

Unit status:

| Status | When |
|---|---|
| `blocked` | No API key is set and `app-env` is not `development` or `test`; an option has an invalid value; a secret is not granted or lacks the expected field |
| `maintenance` | Pebble is not reachable yet, the service is not running, or the `/health` check is failing (Pebble restarts the service) |
| `active` | The service is running and its health check passes. The message says so when no LLM key is set and every ticket is escalated |

Not in the charm yet: relations to PostgreSQL and Redis (each unit keeps tickets in memory), an ingress relation, and forwarding of the alert rules and dashboards to the observability stack.

Verified on a development machine: the charm unit tests and lint, `rockcraft.yaml` and `charmcraft.yaml` against the published Rockcraft and Charmcraft schemas, and the service started from the rock's file layout and command on Python 3.12. Not verified there: `rockcraft pack`, `charmcraft pack` in its build container and the deployment to MicroK8s, which need root and run only in the `charm` workflow.

## Tests

```bash
pytest                                   # whole suite
pytest --cov=src --cov=monitoring        # with coverage
cd charm && charmcraft fetch-libs        # once: download the charm library into charm/lib
tox -e lint,unit                         # charm lint and unit tests (needs tox and tox-uv)
```

| File | Covers |
|---|---|
| `tests/test_tickets.py` | Ticket creation and retrieval, every resolution and escalation path, provider fallback, validation errors |
| `tests/test_auth.py` | API key authentication: valid, missing and wrong keys, several keys, open mode in development, refusal in production without keys, open probe endpoints, startup warning, OpenAPI scheme |
| `tests/test_rate_limit.py` | Sliding window limiter on a fake clock, `429` and `Retry-After`, recovery after the window, per-key and per-address isolation, disabled limiter |
| `tests/test_health.py` | Health states for each dependency |
| `tests/test_database.py` | In-memory and SQL ticket stores, storage failures. Two tests use a live PostgreSQL and are skipped unless `TEST_DATABASE_URL` is set, which the automated run does |
| `tests/test_metrics.py` | Counters, histograms, cost calculation, HTTP request labelling |
| `tests/test_config.py` | Settings parsing, placeholder detection, CORS origins, API keys and rate limit settings |
| `tests/test_deployment_files.py` | Static checks of Docker, Compose, Kubernetes, Nginx, `.env.example`, `rockcraft.yaml` and `charm/charmcraft.yaml` |
| `charm/tests/unit/test_charm.py` | Charm behaviour with `ops.testing`: Pebble layer and health check, configuration, API key and LLM secrets, secret rotation, every unit status, opened port, Prometheus scrape job |
| `charm/tests/unit/test_rock.py` | The charm, the rock and the application agree: command, user, health check, environment variable names |
| `charm/tests/unit/test_workload.py` | The `/health` client against a local HTTP server |
| `charm/tests/integration/test_charm.py` | Deploys the rock and the charm to a Juju model: blocked without keys, active once the secret is granted, `/health`, `/metrics` and the ticket endpoint with and without the key. Runs in the `charm` workflow |

LLM providers are replaced with stubs in the tests, so the suite runs offline.

## Project layout

```
ai-support-agent/
├── src/
│   ├── main.py              FastAPI app, routes, middleware, lifespan
│   ├── config.py            Settings (environment variables)
│   ├── schemas.py           Request models
│   ├── security.py          API key authentication and rate limiter
│   ├── database.py          Ticket stores (PostgreSQL, in-memory)
│   ├── cache.py             Redis client and health probe
│   ├── core/agent.py        Prompt, reply parsing, resolve-or-escalate decision
│   └── services/llm.py      Provider clients and fallback chain
├── monitoring/              Metrics exporter, Prometheus and Grafana files
├── scripts/init_db.py       PostgreSQL schema
├── k8s/                     Kubernetes manifests
├── charm/                   Juju Kubernetes charm (ops), its tests and test environment
├── nginx/                   Reverse proxy configuration
├── tests/                   Test suite
├── docs/                    Monitoring setup and repository structure notes
├── Dockerfile
├── rockcraft.yaml           Rock definition (Rockcraft)
└── docker-compose.yml
```

## Roadmap

These are not in the code yet. The database schema and configuration already reserve room for several of them.

| Item | Purpose |
|---|---|
| Knowledge-base retrieval | Ground replies in product documentation and past resolutions instead of the model's general knowledge |
| Conversation memory | Carry context across the turns of one ticket |
| Shared rate limit store | Keep the rate limit counts in Redis so that one limit holds across workers and replicas |
| Managed credentials | Keys stored hashed with an owner, scopes and an expiry date, or JWT, in place of the static `API_KEYS` list |
| Feedback endpoint | Capture customer satisfaction so the quality dashboards have a real source |
| PII redaction | Strip sensitive data before text is sent to a provider or written to logs |
| Asynchronous processing | Queue tickets and process them in workers so the request path does not wait on the LLM |
| Additional intake channels | Email and chat adapters in front of the same ticket API |

## License

MIT. See [LICENSE](LICENSE).

## Author

Elias Dan Phiri

- GitHub: https://github.com/eliasdphiri
- LinkedIn: https://www.linkedin.com/in/eliasdanphiri
- Website: https://eliasdanphiri-site.web.app
- Issues: https://github.com/eliasdphiri/ai-support-agent/issues
