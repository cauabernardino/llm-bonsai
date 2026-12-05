# Pinned versions

Everything the platform installs is pinned; nothing floats. The images of the platform's own manifests (Postgres, Valkey, Prometheus) are pinned by digest too; charts pin theirs by tag. Renovate proposes the bumps; to bump one by hand, see [where things live](../CONTRIBUTING.md#where-things-live). The last column is where each comes from; for the charts, images and Kubernetes, it's also what Renovate looks for.

| Component | Version | From |
|---|---|---|
| Kubernetes (minikube 1.39) | 1.37.0 | `minikube start --kubernetes-version` |
| Ollama chart / image | 1.96.0 / 0.40.17 | `ollama` from https://helm.otwld.com/ |
| LiteLLM chart / image | 1.111.0 / v1.111.0 | `oci://ghcr.io/berriai/litellm/chart/litellm` |
| Postgres | 16.16-alpine | image `postgres` |
| Valkey | 9.2.1-alpine | image `valkey/valkey` |
| cert-manager chart | v1.21.3 | `oci://quay.io/jetstack/charts/cert-manager` |
| ClickHouse operator chart | 0.0.8 | `oci://ghcr.io/clickhouse/clickhouse-operator-helm` |
| Langfuse chart / app | 2.3.0 / 4.83.0 | `langfuse` from https://langfuse.github.io/langfuse-k8s |
| Langfuse's Postgres | 18.7 | image `postgres` |
| ClickHouse / Keeper | 26.8.36.3 | the Langfuse chart |
| Langfuse Python SDK | 5.2.0 | `langfuse` on PyPI |
| Prometheus (optional) | v3.16.0 | image `prom/prometheus` |
| Traefik chart / image (network exposure) | 42.4.3 / v3.7.20 | `traefik` from https://traefik.github.io/charts |
