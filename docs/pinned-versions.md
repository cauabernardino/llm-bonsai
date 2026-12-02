# Pinned versions

Everything the platform installs is pinned; nothing floats. The images of the platform's own manifests (Postgres, Valkey, Prometheus) are pinned by digest too; charts pin theirs by tag. To bump one, see [where things live](../CONTRIBUTING.md#where-things-live).

| Component | Version |
|---|---|
| Kubernetes (minikube 1.39) | 1.37.0 |
| Ollama chart / image | 1.96.0 / 0.40.17 |
| LiteLLM chart / image | 1.111.0 / v1.111.0 |
| Postgres | 16.16-alpine |
| Valkey | 9.2.1-alpine |
| cert-manager chart | v1.21.3 |
| ClickHouse operator chart | 0.0.8 |
| Langfuse chart / app | 2.3.0 / 4.83.0 |
| Langfuse's Postgres | 18.7 |
| ClickHouse / Keeper | 26.8.36.3 |
| Langfuse Python SDK | 5.2.0 |
| Prometheus (optional) | v3.16.0 |
| Traefik chart / image (network exposure) | 42.4.3 / v3.7.20 |
