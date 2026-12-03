"""Validate deployment contracts on rendered manifests, without a cluster."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
HELM = os.getenv("HELM_BIN") or shutil.which("helm")
pytestmark = pytest.mark.skipif(not HELM, reason="Helm is required for chart contract tests")


def render(*overrides, success=True):
    command = [HELM, "template", "core", str(ROOT / "charts/eaaf-core"),
               "--set", "image.repository=eaaf-core", "--set", "image.tag=review",
               "--set", "litellm.image.repository=eaaf-litellm", "--set", "litellm.image.tag=review",
               "--set", "credentials.existingSecret=existing-keys"]
    for override in overrides:
        command.extend(["--set", override])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if not success:
        assert result.returncode != 0
        return []
    assert result.returncode == 0, result.stderr
    return list(yaml.safe_load_all(result.stdout))


def test_replicated_core_uses_only_existing_secrets_and_internal_services():
    resources = render()
    assert not any(item["kind"] in ("Secret", "PersistentVolumeClaim", "Ingress") for item in resources)
    gateway = next(item for item in resources if item["kind"] == "Deployment" and item["metadata"]["name"].endswith("-gateway"))
    assert gateway["spec"]["replicas"] == 2
    pod = gateway["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    container = pod["containers"][0]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert container["readinessProbe"]["httpGet"]["path"] == "/readyz"
    assert container["livenessProbe"]["httpGet"]["path"] == "/healthz"
    environment = {entry["name"]: entry for entry in container["env"]}
    assert environment["EAAF_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["name"] == "existing-keys"
    assert "EAAF_USAGE_DB" not in environment
    assert "OPENAI_API_KEY" not in environment
    assert all(item["spec"]["type"] == "ClusterIP" for item in resources if item["kind"] == "Service")
    assert len([item for item in resources if item["kind"] == "NetworkPolicy"]) == 3


def test_provider_keys_are_only_injected_into_the_router_and_configs_stay_in_sync():
    resources = render("providers.openai.enabled=true", "providers.anthropic.enabled=true")
    router = next(item for item in resources if item["kind"] == "Deployment" and item["metadata"]["name"].endswith("-litellm"))
    names = {entry["name"] for entry in router["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} <= names
    assert "EAAF_DATABASE_URL" not in names
    config = next(item for item in resources if item["kind"] == "ConfigMap")["data"]
    assert "eaaf-openai-models.yaml" in config["eaaf-selected.yaml"]
    assert "eaaf-anthropic-models.yaml" in config["eaaf-selected.yaml"]
    for name in ("applications.yaml", "litellm.yaml", "litellm.openai-models.yaml", "litellm.anthropic-models.yaml"):
        assert (ROOT / "charts/eaaf-core/config" / name).read_bytes() == (ROOT / "config" / name).read_bytes()


def test_private_tls_and_optional_autoscaling_render_correctly():
    resources = render("gateway.tls.enabled=true", "gateway.tls.existingSecret=existing-tls", "gateway.autoscaling.enabled=true", "database.caSecretName=database-ca")
    gateway = next(item for item in resources if item["kind"] == "Deployment" and item["metadata"]["name"].endswith("-gateway"))
    assert "replicas" not in gateway["spec"]
    assert gateway["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]["httpGet"]["scheme"] == "HTTPS"
    assert any(volume.get("secret", {}).get("secretName") == "database-ca" for volume in gateway["spec"]["template"]["spec"]["volumes"])
    assert any(item["kind"] == "HorizontalPodAutoscaler" for item in resources)


def test_bedrock_identity_is_dedicated_to_router_without_static_aws_keys():
    resources = render('providers.bedrock.enabled=true', 'providers.bedrock.region=eu-north-1')
    deployments = {item['metadata']['name'].rsplit('-', 1)[-1]: item['spec']['template']['spec']
                   for item in resources if item['kind'] == 'Deployment'}
    assert deployments['litellm']['serviceAccountName'] == 'core-eaaf-core-litellm'
    assert deployments['gateway']['serviceAccountName'] == 'core-eaaf-core'
    names = {entry['name'] for entry in deployments['litellm']['containers'][0]['env']}
    assert 'AWS_REGION' in names and not {'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_BEARER_TOKEN_BEDROCK'} & names
    config = next(item for item in resources if item['kind'] == 'ConfigMap')['data']
    assert 'eaaf-bedrock-models.yaml' in config['eaaf-selected.yaml']
    assert 'bedrock/global.amazon.ergo-1.0' in config['eaaf-bedrock-models.yaml']
    render('providers.bedrock.enabled=true', success=False)


@pytest.mark.parametrize("override", ["credentials.existingSecret=", "gateway.replicaCount=0", "image.repository=", "gateway.tls.enabled=true"])
def test_invalid_installations_are_refused(override):
    render(override, success=False)
