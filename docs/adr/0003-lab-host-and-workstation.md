---
status: accepted (2026-11-30); shipped in order: the split of host.toml from bonsai.toml, credentials in the cluster, workstation identities, and `apply`
---

# Lab host and workstation: each fact has one owner

> Since 0.4, `apply` runs what the `setup <step>` commands did, `host check`/`host up` replace `setup preflight`/`setup cluster`, and `host down` replaces `teardown --cluster`. This record keeps the commands of its day.

Running the lab on a spare machine and driving it from a laptop (ADR 0002) showed two roles:

- the **lab host** runs the cluster;
- the **workstation** is where someone works from.

At first, each machine kept a full copy of the lab home, and the copies drifted. Keys that `setup teams` created from the laptop existed only in the laptop's `.env`. The roles were implicit: a lab home holding a `kubeconfig` meant "workstation".

Everything except creating the cluster already works over the Kubernetes API: every `setup` step, the probes, `status`. So the concerns split along that line, and each fact gets one owner:

| Fact | Owner | Where | Applied by |
|---|---|---|---|
| The machine: the cluster's CPUs, memory and disk; the domain and ports it publishes on | lab host | `host.toml` | `setup cluster`, on the lab host only |
| The lab: model groups, Ollama's memory, teams, eval suites; `ui`'s local ports | workstation | `bonsai.toml`, `evals/` | `setup …` from anywhere, over the API |
| What the lab host actually runs | the cluster | ConfigMap `kube-system/llm-bonsai-host` | written by `setup cluster` |

**Some facts matter to both sides.** The workstation needs the domain and the HTTPS port to build every URL, but the lab host decides them: the domain must resolve to it. So it isn't written in both places, where the copies could disagree. `setup cluster` records in a ConfigMap what the cluster really runs, as Docker shows it: the memory cap and the published ports. The domain, and the CPUs and disk, which minikube's docker driver doesn't enforce on Linux, are recorded as `host.toml` asks. Every workstation builds its URLs from that (`lab.access`). When `host.toml` asks for something an existing cluster doesn't have, `setup cluster` warns: it applies to a new cluster only. The ConfigMap lives in `kube-system`: it lasts as long as the cluster, and `teardown` doesn't touch it. A cluster without the ConfigMap is treated as local exposure.

**The cost:** on a workstation, the domain and the HTTPS port are known only with the cluster reachable. Nearly everything a workstation does needs the cluster anyway, and `config show` says when it can't reach it. We rejected keeping exposure, the domain and the HTTPS port in `bonsai.toml`: "how this machine publishes the lab" would then be configured on another machine. The domain first stayed there, and setting a lab host up then needed a `bonsai.toml` on it just for that. With local exposure the domain is always `localhost`.

**On one machine,** both files sit in the same lab home, and nothing changes in practice.

**To follow, under this decision:**

- **Workstations join with an identity of their own.** `join` issues each workstation a client certificate through the CertificateSigningRequest API, bound to cluster-admin by a ClusterRoleBinding. Deleting the binding revokes it, and the certificate expires. This replaces copying minikube's `system:masters` certificate with `config export`, which can't be revoked. The workstation makes its private key and sends only a signing request, over SSH: the lab host already trusts SSH, so the first contact needs nothing new, and no key ever travels. The certificate lasts a year (`join` again renews it), and the binding records the workstation's address and dates for `workstations list`.
- **`apply` reconciles.** It compares `bonsai.toml` with the config last applied, kept in the cluster, and runs only the steps the change needs. `config show` shows the drift. Each step records the inputs it applied, under its own name, rather than one copy of the whole file: running `setup teams` by hand keeps the record true, and a domain the lab host changed shows up as `langfuse` and `ingress` needing a rerun. The lab config applied is shared the same way, with who applied it: `config show` compares this machine's with it, `config pull` takes it, and applying a different one asks first. The workstation still owns editing the file; the cluster keeps the copy that counts.
- **Credentials live in the cluster.** They move to one Secret, so the workstation keeps only its kubeconfig and no `.env`. A second workstation needs nothing more. The cluster becomes what to back up (`credentials backup`). They live in `kube-system` with the lab host's facts: `teardown` keeps them, so a rebuilt lab keeps its passwords and keys, and `teardown --cluster` deletes them.
