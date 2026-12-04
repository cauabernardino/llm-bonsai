---
status: accepted (2026-11-30); builds the network mode that ADR 0001 deferred
---

# Network exposure: Traefik on a published port, a lab CA, and the Kubernetes API for remote management

> Since 0.4, `apply` runs what the `setup <step>` commands did, `host check`/`host up` replace `setup preflight`/`setup cluster`, and `host down` replaces `teardown --cluster`. This record keeps the commands of its day.

With network exposure, the lab runs on a **lab host** and is used and managed from other machines on the same network. It started as `[access] exposure = "network"` in `bonsai.toml`; since [ADR 0003](0003-lab-host-and-workstation.md), it's `[publish]` in the lab host's `host.toml`.

**How traffic gets in.** minikube's docker driver puts the cluster inside a container, and on macOS nothing in that container can be reached from the network. `setup cluster` therefore asks Docker to publish two ports on every interface of the lab host when it creates the cluster:

- the HTTPS port (default 8443), to Traefik's NodePort;
- the Kubernetes port (default 16443), to the API server.

Nothing has to keep running in the foreground. We rejected three alternatives:

- **`minikube tunnel`.** On this driver it tunnels every Ingress on ports 80 and 443 through `sudo ssh`, and every LoadBalancer Service in the cluster.
- **`kubectl port-forward --address 0.0.0.0`.** It pins one pod, and dies when the command does.
- **Publishing only when needed.** Docker can't add ports to an existing container. That is the price of this design: switching an existing lab to network exposure means a new cluster.

**The ingress.** Traefik (the official chart) serves each page on its own host: `langfuse.<domain>`, `gateway.<domain>` and `prometheus.<domain>`.

- Langfuse can't be served under a path prefix without being rebuilt, so the pages are told apart by host, not by path.
- Traefik is a single pod of under 100 MiB. It works with plain Ingress objects, and it streams server-sent events unbuffered by default, which the gateway's streamed answers need.
- We rejected ingress-nginx, which was retired upstream in March 2026. We also rejected Envoy Gateway: about 300 MiB, and a default request timeout that cuts streams.

**TLS.** cert-manager, already installed for the ClickHouse operator, holds a CA of the lab's own and signs one certificate for the three hosts. Every client trusts the CA by hand: it is saved as `ca.crt` in the lab home.

- There's no public CA for a LAN name, so Let's Encrypt is out.
- The CA and Traefik live in the `ingress` namespace, which `teardown` keeps, like cert-manager. Clients keep trusting the same CA across rebuilds.

**Auth.** Langfuse and the gateway keep their own logins and keys. A login in front of them would take the `Authorization` header that the gateway's keys and Langfuse's API keys travel in, and programs, not only people, use both. Prometheus has no login, so the ingress puts basic auth in front of it, with a generated password (in `.env` at first; in the lab's credentials, in the cluster, since [ADR 0003](0003-lab-host-and-workstation.md)). Single sign-on would need an identity provider the lab doesn't have.

**Remote management.** `config export` wrote a lab home for another machine: the lab's `.env`, lab config, eval suites, `ca.crt`, and a `kubeconfig` with the cluster's admin client certificate. [ADR 0003](0003-lab-host-and-workstation.md) replaced it with `join`, which gives each workstation a revocable certificate of its own, and moved the credentials into the cluster.

- That certificate reaches the published API port. It names `control-plane.minikube.internal` as the server, a name already in the API server's certificate, so changing the domain later needs no new cluster.
- When a lab home holds a `kubeconfig`, every kubectl and helm call goes through it, and the probes' port-forwards travel over the API connection.
- The commands that drive minikube or Docker (`setup preflight`, `setup cluster`, `teardown --cluster`) refuse to run away from the lab host.
- We rejected reaching the API over SSH: one more thing to keep running, which the CLI couldn't manage. A client certificate is how clusters are administered, and only someone who holds it gets in.
- **The certificate can't be revoked.** It is minikube's admin certificate, in `system:masters`, which no RBAC rule can take away. Losing the machine it was copied to means a new cluster.
- **The CA may only sign names under the domain** (X.509 name constraints). Whoever holds the kubeconfig can read the CA's key, and clients trust the CA by hand, so it must not be able to vouch for any other site.

**What anyone on the network can reach:**

- the published API port, which needs the client certificate;
- the three pages, over TLS, each behind its own login;
- the gateway's public endpoints, as on any LiteLLM deployment: its health checks, and at first its OpenAPI schema and route list, which the ingress now answers with 404.

The cluster's other services (the databases, Valkey, Ollama) stay unreachable from outside, as before.

**Docker publishes around the host firewall on Linux.** Its own iptables rules come before ufw's and firewalld's, so the two published ports are open to whatever network the lab host is on, firewall or not. Run network exposure only on a network you trust. [Hardening](../hardening.md) later added rules in Docker's `DOCKER-USER` chain, which it does honour.
