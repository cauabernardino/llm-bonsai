# Installing

The platform runs in one place and is driven from one, which may be the same machine ([ADR 0003](adr/0003-lab-host-and-workstation.md)):

- the **lab host** runs the cluster. Its [host config](configuration.md#the-host-config), `host.toml`, says how big the cluster is and whether it publishes the platform to your network;
- the **workstation** is where you work from: `apply`, the probes, `ui`. Its [lab config](configuration.md#the-lab-config), `bonsai.toml`, describes the platform.

Pick a path:

- **[One machine](#one-machine):** a laptop or desktop that is both. Nothing to configure.
- **[A lab host and a workstation](#a-lab-host-and-a-workstation):** a spare machine on your network runs the platform, and you use it from your laptop.

Both keep their files in the [lab home](configuration.md#lab-home), `~/.config/llm-bonsai/`.

## What each machine needs

| | Lab host | Workstation only |
|---|---|---|
| OS | macOS or Linux, arm64 or amd64 | anything that runs the CLI |
| Memory | macOS: ~21 GiB (Docker Desktop ≥ 17 GB, plus 4 GiB for the rest); native Linux: 16 GB, run without a desktop | — |
| Docker | usable without `sudo`, 6 CPUs | — |
| Disk | 40 GiB free where Docker keeps its data | — |
| Tools | `kubectl` ≥ 1.36, `helm` ≥ 4.0, `minikube` ≥ 1.39, [`uv`](https://docs.astral.sh/uv/) | `kubectl`, `helm`, `uv` |

These are the defaults. A smaller `[cluster]` in `host.toml` lowers them, and `host check` checks against it.

## One machine

```bash
brew install kubernetes-cli helm minikube uv                       # on Linux, see "Prepare a Linux lab host"
uv tool install llm-bonsai                                         # puts `llm-bonsai` on your PATH
llm-bonsai --install-completion                                    # optional: tab completion in your shell
```

1. **Check the machine.** `llm-bonsai host check` is read-only, and says what to fix.
2. **Create the cluster.** `llm-bonsai host up` starts a minikube profile of its own, 6 CPUs, 14 GiB and 40 GB, and records what it runs in the cluster.
3. **Install the platform.** `llm-bonsai apply`: Ollama, Postgres, Valkey, Langfuse, LiteLLM, then the teams' keys. It records what each step applied in the cluster, so running it again later changes only what needs to. It takes 6–15 minutes the first time and downloads ~6.5 GiB. The platform's passwords and keys are generated into a Secret in the cluster: `llm-bonsai credentials show` lists them ([Credentials](configuration.md#credentials)).
4. **Check it.** `llm-bonsai status` shows every piece's pods; `llm-bonsai probe smoke` checks the request path end to end.
5. **Open the pages.** `llm-bonsai ui` forwards them to `localhost` until Ctrl-C, and lists each login.

The platform runs on its defaults, and `llm-bonsai config show` prints them. To change its model groups, teams or ports, see [Configuration](configuration.md#the-lab-config).

## A lab host and a workstation

The lab host publishes two ports to your network: HTTPS for every page, through an ingress, and the Kubernetes API, which the workstation's CLI drives the platform through. [ADR 0002](adr/0002-network-exposure.md) records why it works this way.

| Page | URL | Log in with |
|---|---|---|
| Langfuse | `https://langfuse.<domain>:8443` | `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` |
| LiteLLM | `https://gateway.<domain>:8443/ui` | `admin` / `LITELLM_UI_PASSWORD` |
| The gateway's API | `https://gateway.<domain>:8443/v1` | a team or member key |
| Prometheus | `https://prometheus.<domain>:8443` | `admin` / `PROMETHEUS_PASSWORD` (basic auth at the ingress) |
| The Kubernetes API | `https://<domain>:16443` | the workstation's own client certificate, from `join` |

Use it only on a network you trust: on Linux, Docker opens the ports around ufw and firewalld. [Hardening](hardening.md) narrows who reaches each one.

### 1. Prepare the lab host

Done once, by hand: each step needs you at the machine, or sudo. `llm-bonsai host add` checks Docker and the tools, and names what's missing. Each step ends with a one-line check. These were run on Debian 13, on a notebook with 16 GB; Ubuntu Server is the same, apart from the package repositories' names. A Mac needs only Docker Desktop, the tools, uv, and Remote Login (System Settings → General → Sharing); since `host add` uses a login `sh`, which reads `~/.profile` and not `~/.zprofile`, put Homebrew's `eval "$(/opt/homebrew/bin/brew shellenv)"` in `~/.profile` too.

- **The OS, without a desktop.** On 16 GB, a desktop's RAM is better spent on the platform. In Debian's installer, untick every desktop and tick "SSH server". For a web UI, see [Cockpit](#tip-manage-the-lab-host-from-a-browser). Choose disk encryption here too ([Hardening](hardening.md)).
  Check: `systemctl get-default` says `multi-user.target`.
- **A fixed address.** Reserve its IP for its MAC address in your router's DHCP settings, so the domain keeps pointing at it.
  Check: `hostname -I` shows the same address after a reboot.
- **SSH with a key,** from the workstation: `ssh-copy-id you@<lab host>`.
  Check, from the workstation: `ssh -o BatchMode=yes you@<lab host> true` logs in without asking.
- **Kept awake.** A notebook that sleeps, or powers off when its lid closes, takes the platform with it:

  ```bash
  sudo mkdir -p /etc/systemd/logind.conf.d
  printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\nHandlePowerKey=ignore\nHandlePowerKeyLongPress=poweroff\n' \
    | sudo tee /etc/systemd/logind.conf.d/lab-host.conf
  sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
  sudo systemctl kill -s HUP systemd-logind
  ```

  A short press of the power button then does nothing, and a long one powers off cleanly.
  Check: `systemctl is-enabled sleep.target` says `masked`.
- **[Docker Engine](https://docs.docker.com/engine/install/debian/)** from Docker's repository, usable without sudo: `sudo usermod -aG docker $USER`, then log in again. The docker group is root-equivalent, like on any Docker host. To keep Docker's data on a second disk, set `{ "data-root": "/srv/docker" }` in `/etc/docker/daemon.json` before the first start; `host check` measures free disk there.
  Check: `docker info` works without sudo.
- **The tools:** [kubectl](https://kubernetes.io/docs/tasks/tools/install-kubectl-linux/) from the Kubernetes repository, and the [helm](https://helm.sh/docs/intro/install/) and [minikube](https://minikube.sigs.k8s.io/docs/start/) release binaries, checked against their published sha256.
  Check: `kubectl version --client`, `helm version --short` and `minikube version --short` show at least 1.36, 4.0 and 1.39.
- **[uv](https://docs.astral.sh/uv/getting-started/installation/),** which `host add` installs the CLI with. `host add` runs everything through a login shell, which reads `~/.profile`, not `~/.bashrc`: uv's installer adds `~/.local/bin` there.
  Check, from the workstation: `ssh you@<lab host> sh -lc 'command -v uv'` prints its path.
- **Hardening,** once the platform runs: SSH with a key only, security updates, and a firewall that sees Docker's ports ([Hardening](hardening.md)).

#### An NVIDIA GPU

Optional. With `gpus = "nvidia"` in `host.toml`, Ollama runs on the lab host's NVIDIA GPU. What it buys depends on the card. On a notebook's GeForce MX330 (2 GiB, compute capability 6.1), with `qwen2.5:1.5b`, against the same notebook's CPU:

| | CPU | MX330 |
|---|---|---|
| Reading a 2,571-token prompt | 110–121 tokens/s | 375–384 tokens/s |
| Writing after it | 20–25 tokens/s | 23–24 tokens/s |
| Writing after a short prompt | 31–33 tokens/s | 25–27 tokens/s |

So a small GPU reads long prompts (an agent's context, a chat's history) about three times faster, and writes no faster: writing is bound by memory bandwidth, and a notebook GPU's is close to its RAM's. On the platform, `probe load` (short prompts, 64-token answers, 20 s per level) took longer for one request at a time (median 2.55 s against 1.99 s), and served more at once: 0.68 requests/s against 0.51 with two in flight, 0.58 against 0.48 with eight. Only 20 of the model's 29 layers fit in the 2 GiB, with the KV cache for the platform's two parallel requests; Ollama runs the rest on the CPU, and `models ps` shows the split. A bigger GPU holds the whole model, and writes faster too. It doesn't save RAM ([memory budget](memory.md#ollamas-memory)).

- **NVIDIA's driver,** from your distribution or [NVIDIA](https://docs.nvidia.com/datacenter/tesla/driver-installation-guide/), at the version [Ollama asks for](https://docs.ollama.com/gpu): 550 or newer, and 570 or newer for compute capability 5.0 to 6.2 (Maxwell and Pascal). Look up the card's compute capability on [NVIDIA's list](https://developer.nvidia.com/cuda-gpus). Older cards also have a last driver branch: Pascal's is 580, so it needs a driver from 570 to 580, from NVIDIA if your distribution packages none in that range. Reboot after installing it.
  Check: `nvidia-smi --query-gpu=name,compute_cap,driver_version --format=csv` names the card, with a driver new enough for its compute capability.
- **`nouveau` off.** The open-source driver must not take the card: on the MX330, `nouveau` set it up halfway, and the notebook never powered off, staying on after "Power down". NVIDIA's driver packages blacklist it; if yours don't, add `blacklist nouveau` to a file in `/etc/modprobe.d/` and rebuild the initramfs (`sudo update-initramfs -u` on Debian and Ubuntu).
  Check: `lsmod | grep nouveau` prints nothing, and `sudo poweroff` turns the machine off.
- **The [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html),** from NVIDIA's package repository, then `sudo nvidia-ctk runtime configure --runtime=docker` and `sudo systemctl restart docker`. `host check` looks for the runtime it adds.
  Check: `docker run --rm --gpus all ubuntu nvidia-smi -L` lists the card.
- **A new cluster.** Set `gpus = "nvidia"` under `[cluster]` in `host.toml`. minikube gives a cluster the GPU only when it creates it: on an existing one, `host down`, `host up` and `apply`, which deletes the platform's data ([back up the credentials](configuration.md#credentials) first). A cluster with the GPU runs on Docker's container runtime, which minikube needs for it.
  Check: `llm-bonsai status` says "and the NVIDIA GPU", and after a request `llm-bonsai models ps` shows how much of each model is on it.

### 2. Pick a domain

Every machine that uses the platform must resolve the domain, and every name under it, to the lab host:

- **[sslip.io](https://sslip.io)**, with no setup at all: `192-168-1-20.sslip.io` and every name under it resolve to `192.168.1.20`.
- **A name in your network's DNS**, with a wildcard for its subdomains.
- **`/etc/hosts` on each machine:** the domain itself (the Kubernetes API), plus `langfuse.`, `gateway.` and `prometheus.<domain>`. Phones can't do this.

`localhost` and IP addresses are refused: the pages are served on names under the domain.

### 3. From the workstation: add the lab host

Install the CLI, `kubectl` and `helm` on the workstation (on macOS: `brew install kubernetes-cli helm uv`, then `uv tool install llm-bonsai`). Then:

```bash
llm-bonsai host add you@<lab host>    # --domain bonsai.lan for a name of your own
llm-bonsai status                     # names the lab host, and shows the cluster
```

`host add` does the rest over SSH, through your own SSH config and agent:

1. It checks Docker, the tools and uv on the lab host, and names any step of [the preparation](#1-prepare-the-lab-host) still missing.
2. It installs llm-bonsai there, at this workstation's version, from PyPI. uv keeps it pinned there: `host upgrade` moves it.
3. It writes the lab host's `host.toml`, with `[publish]` on the domain: by default the sslip.io name of the address SSH reached it on. A `host.toml` already there is kept as it is.
4. It runs `host check` and `host up` there: the cluster, with both ports published, recorded in the cluster for workstations.
5. It runs `join`, below, unless this workstation already joined that lab host. When this lab home reaches another one, it asks first.

Running it again changes only what's missing. Afterwards the `host` commands run on the lab host from the workstation: `host check`, `host up`, `host down`, `host config` (opens `host.toml` in its editor there) and `host upgrade` (moves its llm-bonsai to this workstation's version). Both machines must run the same version, or the `host` commands refuse and say which to upgrade. The workstation keeps only the SSH target, in `lab-host` in its lab home; `host.toml` stays on the lab host ([ADR 0005](adr/0005-the-lab-host-over-ssh.md)).

**Docker publishes the ports only when minikube creates the cluster.** On an existing cluster, `host up` warns about what `host.toml` asks for and the cluster lacks, and records what it really has. To publish, start over: `host down`, then `host up`, then `apply`. The platform's data is lost.

**By hand instead,** on the lab host: `llm-bonsai config init --host --domain <domain>`, `host check` and `host up`; then `llm-bonsai join you@<lab host>` on the workstation.

**What `join` does:**

- **The private key never leaves the workstation.** `join` makes it here and sends only a certificate signing request, over SSH, to `llm-bonsai workstations add` on the lab host. That has the cluster's CA sign it, through the CertificateSigningRequest API, and binds the certificate's user, `llm-bonsai:workstation:<name>`, to the platform's admin rights.
- **The name** defaults to this machine's host name; `--name` picks another.
- **The certificate lasts a year.** `join` again issues a new one, and records the lab host's SSH target for the `host` commands; `llm-bonsai workstations list` shows when each expires. The old one stays valid until it expires, since both name the same user: to cut off a lost machine, use `workstations remove`.
- **Each workstation needs a name of its own.** A name another machine already holds is refused; `--name` picks another.
- **`join` brings the lab config too.** When this lab home has no `bonsai.toml`, `join` writes the one last applied, from whichever workstation ([shared](configuration.md#the-lab-config)). Eval suites aren't shared: copy `evals/` yourself.

### 4. On the lab host: start the cluster at boot

minikube creates its node container without a restart policy, so after a reboot the platform stays down. A systemd service starts it at boot and stops it cleanly at shutdown. Set it up once `host add` has created the cluster: before that, `minikube start` would create one without `host.toml`'s ports. Replace `you` with your user, and check minikube's path with `command -v minikube`. Then save the unit as `/etc/systemd/system/llm-bonsai-cluster.service`:

```ini
[Unit]
Description=llm-bonsai minikube cluster
Requires=docker.service
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
User=you
ExecStart=/usr/local/bin/minikube start -p llm-bonsai
ExecStop=/usr/local/bin/minikube stop -p llm-bonsai
TimeoutStartSec=15min
TimeoutStopSec=5min

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now llm-bonsai-cluster.service
```

### 5. On the workstation: the platform

```bash
llm-bonsai apply              # the platform, plus its ingress step: Traefik, the platform's CA, an Ingress per page
llm-bonsai probe smoke
llm-bonsai ui                 # lists the pages' URLs
```

The platform runs on its defaults. To change its model groups, teams or ports, see [Configuration](configuration.md#the-lab-config).

- **The credentials stay in the cluster.** `apply` generates them into a Secret there ([Credentials](configuration.md#credentials)), and saves the platform's CA as `ca.crt` in the workstation's lab home.
- **The ingress step** installs Traefik in the `ingress` namespace, serving the HTTPS port only. It adds the platform's CA in cert-manager, which signs a certificate for the three pages, and an Ingress per page. Prometheus has no login of its own, so it gets basic auth, with a password generated into the credentials as `PROMETHEUS_PASSWORD`. `teardown` keeps Traefik and the CA, so clients go on trusting the same CA after a rebuild.

### 6. Trust the CA

The pages' certificate is signed by the platform's CA, `ca.crt` in the lab home. The CA may only sign names under your domain, but it's still safer to trust it in one browser profile, or per program, than system-wide:

- **Firefox:** Settings → Privacy & Security → Certificates → View Certificates → Authorities → Import, then tick "websites".
- **Chrome and Safari on macOS** use the login keychain: `security add-trusted-cert -r trustRoot -k ~/Library/Keychains/login.keychain-db ~/.config/llm-bonsai/ca.crt`.
- **Programs** take it directly:

  ```bash
  curl --cacert ca.crt https://gateway.<domain>:8443/v1/models -H "Authorization: Bearer $LITELLM_KEY_SUPPORT_BOT"
  SSL_CERT_FILE=ca.crt python my_app.py    # the OpenAI SDK, through httpx
  ```

A browser on macOS that says "Unable to connect" while `curl` works needs the Local Network permission ([troubleshooting](troubleshooting.md)).

### Working from the workstation

- **The CLI says when the platform is elsewhere.**
  - `status` and `config show` name the lab host and how it's reached.
  - `apply` and the probes say once where they run; the probes add that their timings include the network.
  - `teardown` and `apply --prune` name the lab host in their question.
  - When the lab host doesn't answer, you get one message asking whether it's on, awake and on this network.
- **Only the lab host drives minikube and Docker.** From a workstation, the `host` commands run there over SSH. `teardown` works from anywhere, but only on the lab host can it delete what the cluster leaves on its node.
- **Each workstation has a certificate of its own,** with the platform's admin rights. Every kubectl and helm call goes through its kubeconfig, and so do the probes' port-forwards. If a workstation is lost, `llm-bonsai workstations remove <name>` from any other machine revokes it: its certificate no longer grants anything.
- **The context keeps its name.** If the lab host sets `LLM_BONSAI_CONTEXT`, set the same on the workstation.
- **Every machine shares the credentials.** They're in the cluster, so a second workstation needs only to `join`. `credentials show NAME` prints one.

### Changing the domain

Edit `domain` in the lab host's `host.toml` (`host config` from the workstation), and run `host up` to record it. No new cluster is needed. The workstation's kubeconfig names the old domain, so `join` again from the workstation. Then `apply` from there: the CA, the certificate, Langfuse's login and the gateway's URL all follow the domain. Trust the new `ca.crt`.

### Back to local

Remove `[publish]` from `host.toml`, then `host down`, `host up` and `apply` on the lab host: with nothing published, it's also the only machine that reaches the platform. The new cluster publishes nothing. Its ingress step removes the Ingresses, and Langfuse and the gateway go back to their local URLs.

### Tip: manage the lab host from a browser

On a Debian or Ubuntu lab host, [Cockpit](https://cockpit-project.org) is a light web admin UI, which saves a desktop's RAM for the platform. It shows services and logs, disks, network, updates, a terminal, and live CPU and memory graphs:

```bash
sudo apt install cockpit     # then open https://<lab host>:9090 and log in with your Linux user
```

- **What it costs.** Cockpit itself runs only while a page is open: systemd starts it when you connect, and it took ~80 MB on the test notebook. Debian's `cockpit` package also installs its recommended modules for disks, network and updates, and their daemons run all the time: udisks2 and NetworkManager took ~35 MB together. NetworkManager leaves the interfaces in `/etc/network/interfaces` alone and shows them as "unmanaged".
- It has its own login and its own self-signed certificate.
- It listens on port 9090, Prometheus's default port for `ui`. That doesn't matter with network exposure, where `ui` forwards nothing. With local exposure on the same machine, move one of them: `[ports] prometheus = 9091` in `bonsai.toml`.

## Upgrading and uninstalling

- **Upgrading:** `uv tool upgrade llm-bonsai` on each workstation, and `llm-bonsai host upgrade` from one of them for the lab host. Then `llm-bonsai apply`: it reruns the steps whose charts, images or manifests the new version changed. Upgrade every machine that applies: once a newer llm-bonsai has applied the platform, an older one refuses to (`status` shows which version applied it). The [release notes](https://github.com/cauabernardino/llm-bonsai/releases) say when a release needs more; `uv tool install llm-bonsai==0.4.0` pins a release.
- **Checking a download:** each release on GitHub carries `SHA256SUMS` and build provenance: `gh attestation verify llm_bonsai-0.4.0-py3-none-any.whl --repo cauabernardino/llm-bonsai`. PyPI shows the same provenance on each file's page.
- **Uninstalling:** `llm-bonsai host down`, `uv tool uninstall llm-bonsai` on each machine, then delete the lab home (`~/.config/llm-bonsai/`), which holds your own files. `host down` deletes the credentials with the cluster: `credentials backup` first, to keep them.
