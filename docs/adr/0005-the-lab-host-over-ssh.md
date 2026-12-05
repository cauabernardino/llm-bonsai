---
status: accepted (2026-12-04); extends ADR 0003, whose split of what each machine owns stays as it is
---

# The lab host over SSH, by the CLI running there

Since [ADR 0003](0003-lab-host-and-workstation.md), a workstation drives the platform over the Kubernetes API, but the lab host's own work (checking the machine, creating and deleting the cluster, `host.toml`) still meant logging in to it. Setting one up took a dozen steps across two machines, half of which needed no person at all.

**Decision.** From a workstation, the `host` commands run on the lab host over SSH, by running llm-bonsai there: `ssh <target> sh -lc 'llm-bonsai host up'`, the way `join` already ran `workstations add`.

- **SSH is the user's own.** The `ssh` binary, with the user's config, keys and agent. The workstation keeps only the target (`lab-host` in its lab home), which `join` and `host add` write.
- **The host-side code runs unchanged, where it always ran.** Preflight reads the lab host's memory and disk, `host up` calls minikube and `docker port`, and `host.toml` is read there. Nothing about the lab host is copied to the workstation: `host.toml` stays on the lab host, and the cluster's record of what it runs (`kube-system/llm-bonsai-host`) is still what workstations read.
- **One version on both machines.** Before running anything there, the workstation compares the lab host's `llm-bonsai --version` with its own, and refuses when they differ. `host add` installs its own version there from PyPI (`uv tool install llm-bonsai==<version>`), and `host upgrade` moves it later.
- **Root stays a person's job.** The steps that need sudo or someone at the machine (the OS, a fixed address, Docker and its group, the tools, the boot service, disk encryption) are a checklist in [Installing](../install.md#1-prepare-the-lab-host). `host add` checks Docker and the tools, and names what's missing, but never installs them.
- **One machine changes nothing.** Without an SSH target, the `host` commands run locally.

**We rejected:**

- **An SSH library in Python** (Paramiko, AsyncSSH). It would need its own handling of the user's config, agent, known hosts and jump hosts, which `ssh` already gets right.
- **Agentless execution:** running the host's steps from the workstation, sending shell commands over SSH. Preflight, `host up` and `docker port` would need to be written twice, as Python here and as shell there, and the two would drift.
- **Ansible,** or another configuration manager. It would be a second tool to install and learn, for a handful of commands on one machine. Its strength, installing system packages with sudo, is the part we chose to leave to a person.
- **Installing the system tools from the workstation.** Each needs sudo on the lab host. That would mean holding a sudo password, or asking for passwordless sudo, for steps done once per machine.

**Consequences.** A workstation's `host` commands take a round trip to check the version first. `uv tool install llm-bonsai==<version>` pins the lab host's CLI, so `uv tool upgrade` there does nothing: `host upgrade` moves it. The lab host needs PyPI, and a login shell that finds `~/.local/bin`. And a checkout reports the last release's version, so `host add` from a checkout installs that release on the lab host, not the checkout's code.
