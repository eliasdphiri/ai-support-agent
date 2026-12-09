"""
Deployment files must parse and must agree with the code.

Checks that environment variable names, ports, module paths and mounted files
used by the Dockerfile, docker-compose.yml, the Kubernetes manifests and
.env.example match src/config.py and the files in the repository.
"""

import importlib.util
import json
import re

import pytest
import yaml

from src.config import Settings, is_placeholder
from src.main import app

SETTINGS_FIELDS = set(Settings.model_fields)
# Declared defaults, independent of the environment the tests run in
API_PORT = Settings.model_fields["API_PORT"].default
PROMETHEUS_PORT = Settings.model_fields["PROMETHEUS_PORT"].default

# Variables consumed by docker-compose.yml itself, not by the application
COMPOSE_ONLY_VARIABLES = {"POSTGRES_PASSWORD", "REDIS_PASSWORD"}
# Injected from the Kubernetes downward API for use in logs and debugging
POD_METADATA_VARIABLES = {"POD_NAME", "POD_NAMESPACE", "POD_IP"}

SKIPPED_DIRECTORIES = {".git", ".venv", "venv", "htmlcov", ".pytest_cache", ".mypy_cache"}


def repo_files(repo_root, *suffixes):
    return sorted(
        path
        for path in repo_root.rglob("*")
        if path.is_file()
        and path.suffix in suffixes
        and not SKIPPED_DIRECTORIES.intersection(path.relative_to(repo_root).parts)
    )


def load_yaml_documents(path):
    with path.open(encoding="utf-8") as handle:
        return [document for document in yaml.safe_load_all(handle) if document is not None]


def k8s_documents(repo_root, kind):
    documents = []
    for path in sorted((repo_root / "k8s").glob("*.yaml")):
        documents.extend(doc for doc in load_yaml_documents(path) if doc.get("kind") == kind)
    return documents


def route_paths():
    return {route.path for route in app.routes}


# ============================================================================
# Every YAML and JSON file parses
# ============================================================================

def test_all_yaml_files_parse(repo_root):
    files = repo_files(repo_root, ".yml", ".yaml")

    assert len(files) >= 10
    for path in files:
        assert load_yaml_documents(path), f"{path} is empty"


def test_all_json_files_parse(repo_root):
    files = repo_files(repo_root, ".json")

    assert len(files) >= 2
    for path in files:
        with path.open(encoding="utf-8") as handle:
            assert json.load(handle), f"{path} is empty"


# ============================================================================
# Kubernetes
# ============================================================================

def test_configmap_keys_are_settings(repo_root):
    (configmap,) = k8s_documents(repo_root, "ConfigMap")

    unknown = set(configmap["data"]) - SETTINGS_FIELDS
    assert not unknown, f"ConfigMap keys that src/config.py does not read: {sorted(unknown)}"
    # ConfigMap values must be accepted by the settings validators
    Settings(_env_file=None, **configmap["data"])


def deployment_container(repo_root):
    (deployment,) = k8s_documents(repo_root, "Deployment")
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    return deployment, container


def test_deployment_environment_matches_settings_and_secrets(repo_root):
    _, container = deployment_container(repo_root)
    (configmap,) = k8s_documents(repo_root, "ConfigMap")
    secrets = {doc["metadata"]["name"]: doc for doc in k8s_documents(repo_root, "Secret")}

    config_refs = [source["configMapRef"]["name"] for source in container["envFrom"]]
    assert config_refs == [configmap["metadata"]["name"]]

    for variable in container["env"]:
        name = variable["name"]
        assert name in SETTINGS_FIELDS | POD_METADATA_VARIABLES, name
        secret_ref = variable.get("valueFrom", {}).get("secretKeyRef")
        if secret_ref:
            secret = secrets[secret_ref["name"]]
            assert secret_ref["key"] in secret["stringData"], secret_ref


def test_kubernetes_placeholder_secrets_are_not_treated_as_credentials(repo_root):
    secrets = {doc["metadata"]["name"]: doc for doc in k8s_documents(repo_root, "Secret")}

    for key, value in secrets["ai-agent-secrets"]["stringData"].items():
        assert is_placeholder(value), f"{key} must stay an obvious placeholder"


def test_deployment_ports_and_probes_match_the_application(repo_root):
    deployment, container = deployment_container(repo_root)
    ports = {port["name"]: port["containerPort"] for port in container["ports"]}

    assert ports == {"http": API_PORT, "metrics": PROMETHEUS_PORT}
    for probe in ("livenessProbe", "readinessProbe"):
        assert container[probe]["httpGet"]["path"] in route_paths()
        assert container[probe]["httpGet"]["port"] == "http"

    annotations = deployment["spec"]["template"]["metadata"]["annotations"]
    assert annotations["prometheus.io/port"] == str(PROMETHEUS_PORT)
    assert annotations["prometheus.io/path"] in route_paths()


def test_services_target_the_container_ports_and_pods(repo_root):
    deployment, container = deployment_container(repo_root)
    container_ports = {port["containerPort"] for port in container["ports"]}
    pod_labels = deployment["spec"]["template"]["metadata"]["labels"]

    services = k8s_documents(repo_root, "Service")
    assert services
    for service in services:
        for port in service["spec"]["ports"]:
            assert port["targetPort"] in container_ports, service["metadata"]["name"]
        for label, value in service["spec"]["selector"].items():
            assert pod_labels.get(label) == value, service["metadata"]["name"]


def test_ingress_backends_exist(repo_root):
    services = {
        service["metadata"]["name"]: {port["port"] for port in service["spec"]["ports"]}
        for service in k8s_documents(repo_root, "Service")
    }

    for ingress in k8s_documents(repo_root, "Ingress"):
        for rule in ingress["spec"]["rules"]:
            for path in rule["http"]["paths"]:
                backend = path["backend"]["service"]
                assert backend["port"]["number"] in services[backend["name"]], path["path"]


# ============================================================================
# Docker
# ============================================================================

def test_dockerfile_starts_an_existing_module_and_exposes_the_ports(repo_root):
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")

    command = json.loads(re.search(r"^CMD (\[.*\])$", dockerfile, re.MULTILINE).group(1))
    assert command[:2] == ["python", "-m"]
    assert importlib.util.find_spec(command[2]) is not None

    exposed = re.search(r"^EXPOSE (.+)$", dockerfile, re.MULTILINE).group(1).split()
    assert exposed == [str(API_PORT), str(PROMETHEUS_PORT)]

    health_url = re.search(r"curl -f (\S+)", dockerfile).group(1)
    assert health_url == f"http://localhost:{API_PORT}/health"

    for copied in re.findall(r"^COPY (?!--from)(?:--\S+ )?(.+) \S+$", dockerfile, re.MULTILINE):
        for source in copied.split():
            assert (repo_root / source).exists(), f"Dockerfile copies missing path {source}"


def compose_services(repo_root):
    (compose,) = load_yaml_documents(repo_root / "docker-compose.yml")
    return compose["services"]


def test_compose_application_environment_matches_settings(repo_root):
    agent = compose_services(repo_root)["agent-core"]

    names = {entry.split("=", 1)[0] for entry in agent["environment"]}
    assert names <= SETTINGS_FIELDS, names - SETTINGS_FIELDS

    assert f"{API_PORT}:{API_PORT}" in agent["ports"]
    assert f"{PROMETHEUS_PORT}:{PROMETHEUS_PORT}" in agent["ports"]
    assert f"http://localhost:{API_PORT}/health" in agent["healthcheck"]["test"]


def test_compose_bind_mounts_exist(repo_root):
    for name, service in compose_services(repo_root).items():
        for volume in service.get("volumes", []):
            source = volume.split(":", 1)[0]
            if source.startswith("./"):
                assert (repo_root / source).exists(), f"{name} mounts missing path {source}"


def test_compose_services_do_not_reference_missing_modules(repo_root):
    for name, service in compose_services(repo_root).items():
        command = service.get("command")
        text = " ".join(command) if isinstance(command, list) else (command or "")
        for module in re.findall(r"\bsrc(?:\.\w+)+", text):
            assert importlib.util.find_spec(module.rsplit(":", 1)[0]) is not None, (name, module)


def test_nginx_proxies_to_the_application_port(repo_root):
    config = (repo_root / "nginx" / "nginx.conf").read_text(encoding="utf-8")

    assert f"agent-core:{API_PORT}" in config
    assert "agent-core" in compose_services(repo_root)


# ============================================================================
# .env.example
# ============================================================================

def env_example(repo_root):
    values = {}
    for line in (repo_root / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


def test_env_example_variables_are_settings(repo_root):
    values = env_example(repo_root)

    unknown = set(values) - SETTINGS_FIELDS - COMPOSE_ONLY_VARIABLES
    assert not unknown, f".env.example variables that src/config.py does not read: {sorted(unknown)}"


def test_env_example_loads_and_contains_no_credentials(repo_root):
    loaded = Settings(_env_file=repo_root / ".env.example")

    assert not loaded.llm_configured
    assert not loaded.pinecone_configured
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PINECONE_API_KEY", "SECRET_KEY", "JWT_SECRET_KEY"):
        assert env_example(repo_root)[key] == "CHANGE_ME"


@pytest.mark.parametrize("variable", sorted(COMPOSE_ONLY_VARIABLES))
def test_compose_only_variables_are_used_by_compose(repo_root, variable):
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")

    assert "${" + variable in compose


# ============================================================================
# Rock and charm
# ============================================================================

# Read by the Python interpreter, not by the application
INTERPRETER_VARIABLES = {"PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE"}


def rockcraft_project(repo_root):
    (project,) = load_yaml_documents(repo_root / "rockcraft.yaml")
    return project


def charmcraft_project(repo_root):
    (project,) = load_yaml_documents(repo_root / "charm" / "charmcraft.yaml")
    return project


def test_rock_service_starts_an_existing_module_without_root(repo_root):
    project = rockcraft_project(repo_root)
    (service,) = project["services"].values()

    interpreter, flag, module = service["command"].split()
    assert (interpreter, flag) == ("/bin/python3", "-m")
    assert importlib.util.find_spec(module) is not None
    assert service["user"] == project["run-user"] == "_daemon_"

    names = set(service["environment"]) - INTERPRETER_VARIABLES
    assert names <= SETTINGS_FIELDS, names - SETTINGS_FIELDS
    assert project["version"] == Settings.model_fields["APP_VERSION"].default


def test_rock_health_check_matches_the_application(repo_root):
    project = rockcraft_project(repo_root)
    (service,) = project["services"].values()
    ((name, check),) = project["checks"].items()

    assert check["http"]["url"] == f"http://localhost:{API_PORT}/health"
    assert "/health" in route_paths()
    assert service["on-check-failure"] == {name: "restart"}


def test_rock_parts_copy_existing_paths_into_the_working_directory(repo_root):
    project = rockcraft_project(repo_root)
    (service,) = project["services"].values()
    parts = project["parts"]

    for requirements in parts["dependencies"]["python-requirements"]:
        assert (repo_root / requirements).is_file()

    application = parts["app"]
    working_directory = service["working-dir"].lstrip("/")
    for source, target in application["organize"].items():
        assert (repo_root / source).exists(), f"rockcraft.yaml copies missing path {source}"
        assert target == f"{working_directory}/{source}"
    assert sorted(application["stage"]) == sorted(application["organize"].values())


def test_charm_container_and_defaults_match_the_rock_and_the_application(repo_root):
    charm = charmcraft_project(repo_root)
    rock = rockcraft_project(repo_root)

    ((container_name, container),) = charm["containers"].items()
    assert container_name == rock["name"]
    assert charm["resources"][container["resource"]]["type"] == "oci-image"

    options = charm["config"]["options"]
    defaults = {
        "log-level": "LOG_LEVEL",
        "rate-limit-requests": "RATE_LIMIT_REQUESTS",
        "rate-limit-window-seconds": "RATE_LIMIT_WINDOW_SECONDS",
    }
    for option, setting in defaults.items():
        assert options[option]["default"] == Settings.model_fields[setting].default
    # Credentials are Juju secrets, never plain configuration values
    assert options["api-keys"]["type"] == "secret"
    assert options["llm-credentials"]["type"] == "secret"
    (rock_service,) = rock["services"].values()
    assert options["app-env"]["default"] == rock_service["environment"]["APP_ENV"]
