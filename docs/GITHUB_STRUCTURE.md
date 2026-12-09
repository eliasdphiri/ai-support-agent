# AI Customer Support Agent - GitHub Repository Structure

Layout of the repository as it is hosted on GitHub.

```
ai-support-agent/

 README.md                                    # Main project documentation
 LICENSE                                      # MIT License
 .gitignore                                   # Git ignore rules
 .dockerignore                                # Docker ignore rules
 .env.example                                 # Environment variables template
 requirements.txt                             # Python production dependencies
 requirements-dev.txt                         # Python development dependencies
 pytest.ini                                   # Pytest configuration
 Dockerfile                                   # Production Docker image
 rockcraft.yaml                               # Rock definition (Rockcraft)
 docker-compose.yml                           # Local development environment

 docs/                                        # Documentation
    GITHUB_STRUCTURE.md                      # This file
    MONITORING_SETUP.md                      # Monitoring setup guide

 src/                                         # Application source code
    __init__.py
    main.py                                  # FastAPI application entry point
    config.py                                # Configuration management
    schemas.py                               # Pydantic request models
    security.py                              # API key authentication and rate limiter
    database.py                              # Ticket storage (PostgreSQL or in-memory)
    cache.py                                 # Redis client
   
    core/                                    # Core business logic
       __init__.py
       agent.py                             # Ticket classification, reply and escalation
   
    services/                                # External service integrations
       __init__.py
       llm.py                               # LLM providers (Anthropic, OpenAI fallback)
   
    utils/                                   # Utility functions
        __init__.py
        logging.py                           # Logging configuration

 scripts/                                     # Operational scripts
    init_db.py                               # Database initialization

 tests/                                       # Test suite
    conftest.py                              # Pytest configuration and fixtures
    test_config.py                           # Settings and placeholder handling
    test_health.py                           # Root, health and metrics endpoints
    test_auth.py                             # API key authentication on the ticket endpoints
    test_rate_limit.py                       # Rate limiter and 429 responses
    test_tickets.py                          # Ticket API with mocked LLM providers
    test_database.py                         # Ticket storage
    test_metrics.py                          # Metrics exporter, dashboards and alert rules
    test_deployment_files.py                 # Dockerfile, Compose and Kubernetes consistency

 monitoring/                                  # Monitoring & observability
    MONITORING_PACKAGE_README.md             # Monitoring package overview
    __init__.py
    metrics_exporter.py                      # Prometheus metrics definitions and helpers
    grafana-operations-dashboard.json        # Operations dashboard
    grafana-cost-dashboard.json              # Cost monitoring dashboard
    prometheus-alert-rules.yml               # Prometheus alerts
    prometheus.yml                           # Prometheus config (docker-compose)
    grafana/                                 # Grafana provisioning (docker-compose)
        provisioning/
            datasources/
               prometheus.yml
            dashboards/
                dashboards.yml

 k8s/                                         # Kubernetes manifests
    namespace.yaml                           # Namespace definition
    secrets.yaml                             # Secrets (template)
    configmap.yaml                           # Configuration
    deployment.yaml                          # Deployment, HPA, ServiceAccount, PodDisruptionBudget
    service.yaml                             # Service definitions
    ingress.yaml                             # Ingress rules

 charm/                                       # Juju Kubernetes charm
    charmcraft.yaml                          # Charm metadata, config options, relations
    concierge.yaml                           # Test environment (MicroK8s, Juju, build tools)
    pyproject.toml                           # Charm dependencies and tool settings
    uv.lock                                  # Locked charm dependencies
    tox.ini                                  # lint, unit and integration environments
    src/
       charm.py                              # The charm (ops)
       workload.py                           # Workload facts and /health client
    tests/
        unit/                                # ops.testing state transition tests
        integration/                         # Jubilant deployment test

 nginx/                                       # Nginx configuration
     nginx.conf                               # Reverse proxy config (docker-compose)
```

## Key Files Description

### Root Level
- **README.md**: Main project documentation with quick start, architecture overview, and links
- **LICENSE**: MIT License for open source
- **.env.example**: Template for environment variables (users copy to `.env`)
- **requirements.txt**: Production Python dependencies
- **requirements-dev.txt**: Development/testing dependencies
- **Dockerfile**: Multi-stage production Docker image
- **docker-compose.yml**: Local development environment with all services

### Source Code (`src/`)
- **main.py**: FastAPI application entry point (`/`, `/health`, `/metrics`, `/api/v1/tickets`)
- **config.py**: Settings loaded from environment variables
- **security.py**: API key authentication and rate limiting for the ticket endpoints
- **core/**: Core business logic (ticket classification, reply, escalation decision)
- **services/**: External service integrations (LLM providers)
- **database.py**: Ticket storage in PostgreSQL, with an in-memory fallback
- **cache.py**: Redis client used for queue depth metrics
- **utils/**: Common utilities

### Testing (`tests/`)
- **conftest.py**: Shared test configuration and fixtures
- **test_*.py**: Tests that run without network access or credentials (`pytest`)
- The PostgreSQL round trip in `test_database.py` runs only when `TEST_DATABASE_URL` is set

### Infrastructure (`k8s/`)
- **k8s/**: Kubernetes manifests for deployment

### Juju (`rockcraft.yaml`, `charm/`)
- **rockcraft.yaml**: Rock built with Rockcraft: Ubuntu base, Pebble service, unprivileged user
- **charm/**: Kubernetes charm written with `ops`; see "Deploy with Juju" in the README

### Monitoring (`monitoring/`)
- **grafana-*.json**: Grafana dashboard JSON files
- **prometheus-alert-rules.yml**: Prometheus alert rules
- **metrics_exporter.py**: Prometheus metrics used by the application

### Documentation (`docs/`)
- Repository structure and monitoring setup guide

## Git Branching Strategy

```
main                  # Production-ready code
 develop           # Integration branch
 feature/*         # Feature branches
 bugfix/*          # Bug fix branches
 hotfix/*          # Emergency fixes
 release/*         # Release preparation
```

## Quick Setup Commands

```bash
# Clone repository
git clone https://github.com/eliasdphiri/ai-support-agent.git
cd ai-support-agent

# Local development setup
cp .env.example .env
# Edit .env with your API keys

# Start services
docker-compose up -d postgres redis

# Install dependencies
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Initialize database
python scripts/init_db.py

# Run tests
pytest tests/ -v --cov=src

# Start application
python -m uvicorn src.main:app --reload
```

## Production Deployment

```bash
# Build and push Docker image
docker build -t 123456789012.dkr.ecr.us-east-1.amazonaws.com/ai-support-agent:2.4.1 .
docker push 123456789012.dkr.ecr.us-east-1.amazonaws.com/ai-support-agent:2.4.1

# Deploy to Kubernetes
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/secrets.yaml
kubectl apply -f k8s/configmap.yaml
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/service.yaml
kubectl apply -f k8s/ingress.yaml

# Verify deployment
kubectl get pods -n ai-support
kubectl logs -f deployment/ai-support-agent -n ai-support
```

## GitHub Repository Settings

### Recommended Settings
- **Branch Protection**: Require PR reviews, passing CI, up-to-date branches
- **Required Status Checks**: All CI workflows must pass
- **Code Owners**: Automatically request reviews from experts
- **Issues**: Enable with templates for bugs/features
- **Projects**: Use GitHub Projects for task tracking
- **Security**: Enable Dependabot, code scanning

### Badges to Add to README

```markdown
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-ready-brightgreen.svg)](https://hub.docker.com/)
```

---

This structure provides a professional, scalable, production-ready repository that demonstrates enterprise-level software engineering practices.
