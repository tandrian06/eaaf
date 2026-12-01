# Deploy the Core independently with Helm

`charts/eaaf-core` packages Gateway, LiteLLM and an optional mock provider as
separate Deployments and internal ClusterIP Services. Work has its own chart
in [eaaf-work](https://github.com/tandrian06/eaaf-work). Docker Compose remains
the default self-contained demonstration.

## Prerequisites and boundaries

- A Kubernetes cluster (chart requires 1.30+) and Helm; Helm 4.3.2 is used by CI.
- Reviewed Core and LiteLLM images built from the repository Dockerfiles. Supply
  registry repositories and immutable tags or digests; the chart does not assume
  that any particular public image has already been published.
- An existing PostgreSQL database. The chart never creates a database, storage
  volume, cloud resource or application credential.
- A pre-existing Secret in the release namespace containing `EAAF_DATABASE_URL`,
  the four `EAAF_GLOBAL_API_KEY`, `EAAF_HR_API_KEY`, `EAAF_IT_API_KEY`,
  `EAAF_MARKETING_API_KEY`, plus `LITELLM_MASTER_KEY` and `EAAF_MOCK_API_KEY`.
  Master/mock keys use the normal `sk-` prefix.
- If switching a running installation, follow [usage migration](usage-migration.md)
  first. An empty database starts a new accounting ledger.

Use the platform's secret provisioning mechanism to create that Secret. Helm
receives only its name. Do not put secret values in `values.yaml`, `--set`, Helm
release history or logs. Kubernetes Secret data must be protected with appropriate
RBAC and encryption at rest. AWS Secrets Manager integration and workload
identities belong to the subsequent EKS infrastructure increment.

## Install

Create the namespace and provision the credentials separately, then run:

```sh
helm upgrade --install core charts/eaaf-core --namespace eaaf \
  --set image.repository=YOUR_REGISTRY/eaaf-core --set image.tag=REVIEWED_SHA \
  --set litellm.image.repository=YOUR_REGISTRY/eaaf-litellm --set litellm.image.tag=REVIEWED_SHA \
  --set credentials.existingSecret=eaaf-core-credentials --wait --timeout 10m
```

The API is `http://core-eaaf-core-gateway:8000` within the same namespace.
It serves only the API; the bundled Chat UI is disabled. Clients need their
application key for model calls. Services have no public load balancer or ingress.

The default two Gateway replicas share PostgreSQL. Startup initialization is
serialized by the backend. A policy ConfigMap update triggers a rollout; all
replicas must use the same policy and identity configuration. Override the
`applications` map to customize policies; the initial chart wires the four standard
application key environment variables.

Gateway readiness uses `/readyz` (ledger dependency); liveness uses `/healthz`
(process only). Work's readiness also checks the Core. RollingUpdate permits one
extra Pod and zero unavailable Pods. Gateway has a disruption budget of one
available replica and preferred distribution across node hostnames. Single-node
clusters do not gain node-level availability from these settings.

Pods run without root, privilege escalation or service-account tokens, and with
read-only root filesystems. Writable temporary storage is bounded. Configure
image pull secrets for private registries through `imagePullSecrets`.

## TLS, model providers and access

- For Gateway TLS set `gateway.tls.enabled=true` and
  `gateway.tls.existingSecret` to a Secret with `tls.crt` and `tls.key`. Issue a
  certificate whose SANs match the client-facing Service DNS. Work can trust a
  private CA through its own chart's `gateway.caSecretName`.
- PostgreSQL connection options belong in the secret URL. For remote databases
  require `sslmode=verify-full`. If the CA is not in the image trust store, set
  `database.caSecretName` to a Secret containing `ca.crt`, and include
  `sslrootcert=/database-ca/ca.crt` in the URL. No TLS bypass is provided.
- OpenAI and Claude are disabled by default. Enable `providers.openai.enabled`
  and/or `providers.anthropic.enabled` and provision the respective `OPENAI_API_KEY`
  / `ANTHROPIC_API_KEY` in the credentials Secret. Only LiteLLM receives provider
  keys; only Gateway receives the database URL and application keys.
- The mock is enabled by default for acceptance testing. If disabling it, supply
  `mock.externalBaseUrl` for the configured mock aliases or review policies and
  router configuration before exposing them.
- Ingress NetworkPolicies permit only client-labelled Pods to reach Gateway,
  Gateway to reach LiteLLM, and LiteLLM to reach the mock. Work carries
  `eaaf.io/core-client=true`. By default clients must be in the same namespace;
  configure `networkPolicy.clientNamespaceSelector` for trusted client namespaces.
  Labels are not an authentication substitute; namespace RBAC must be controlled.
- A CNI enforcing NetworkPolicy is required. These policies restrict ingress;
  outbound network filtering and workload-to-workload encryption remain platform
  work. Internal HTTP between services in the local test is not a production
  transport-security configuration.

Secret changes require restarting consuming Pods. Increment `secretRevision`
through the reviewed deployment configuration to trigger that rollout. Coordinate
key changes across replicas, clients and providers; the chart does not rotate keys.

An optional CPU HPA is available under `gateway.autoscaling`. It requires a working
metrics API and capacity. Autoscaling remains disabled until measured load and
database-connection tests establish suitable settings. This chart alone does not
establish production readiness.

## Local disposable rehearsal

Use a dedicated Kind cluster named `eaaf-helm-check` and a separate kubeconfig.
The smoke script refuses other contexts. Build images locally:

```sh
docker build -t eaaf-core:helm-check .
docker build -f Dockerfile.litellm -t eaaf-litellm:helm-check .
# From the Work repository:
docker build -t eaaf-work:helm-check .
```

Create the cluster, load these images and `postgres:17-alpine`, then run from Core:

```sh
python tests/kubernetes/smoke.py --kubeconfig LOCAL_KUBECONFIG setup
helm upgrade --install core charts/eaaf-core --kubeconfig LOCAL_KUBECONFIG \
  --namespace eaaf-helm-check -f tests/kubernetes/values.yaml --wait --timeout 10m
# From the Work repository:
helm upgrade --install work charts/eaaf-work --kubeconfig LOCAL_KUBECONFIG \
  --namespace eaaf-helm-check --set image.repository=eaaf-work --set image.tag=helm-check \
  --set image.pullPolicy=Never --set gateway.url=http://core-eaaf-core-gateway:8000 --wait
# From Core:
python tests/kubernetes/smoke.py --kubeconfig LOCAL_KUBECONFIG check
```

The fixture PostgreSQL uses disposable `emptyDir` storage and fresh test keys;
it must never host production data. The test exercises Work RAG through LiteLLM,
both Gateway replicas, a shared four-request quota, audit and Pod replacement.
It is a functional rehearsal, not a load benchmark, multi-node failover test or
proof of network-policy enforcement by Kind's default networking.

If Kind cannot import multi-platform Docker images, export only the local platform
with `docker image save --platform=linux/amd64` and load that archive with
`kind load image-archive`. Finally delete only the dedicated test cluster with
`kind delete cluster --name eaaf-helm-check --kubeconfig LOCAL_KUBECONFIG`.

The current AWS VM deployment remains unchanged. Terraform EKS/RDS provisioning,
automated image publication, cloud secret synchronization, production ingress/TLS,
backup/restore, connection pooling and measured scaling are subsequent work.

## Rehearsal on 1 December 2026

The local Kind 0.33.0 / Kubernetes 1.37.0 rehearsal used Helm 4.3.2, two
Gateway Pods, one LiteLLM Pod, one mock Pod and an independently installed
Work release. All containers ran with the chart security settings enabled.

Passed: department RAG with source `hr-leave`, the same key on both Gateways,
four shared admissions followed by HTTP 429, anonymous rejection, shared audit
with eight simulated cents, and Gateway Pod replacement retaining authentication
and accounting. This does not validate production ingress, CNI enforcement,
provider APIs, cloud identity or multi-node availability.
