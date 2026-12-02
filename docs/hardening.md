# Hardening the lab host

A lab host with network exposure is a server on your home network. It answers on SSH and, if you use it, Cockpit, plus the two ports Docker publishes for the platform: the HTTPS port for every page (8443) and the Kubernetes API (16443). This page narrows who can reach each one, keeps the host patched, and protects what's on its disk. It was run on the Debian 13 notebook from [Installing](install.md#1-prepare-a-linux-lab-host).

**The addresses on this page are examples, from that run:** the lab host at `192.168.1.105`, on the LAN `192.168.1.0/24`. Use your own in every command and file below. `ip -br addr` on the lab host shows its address and the LAN's prefix length (`/24`); for `192.168.1.105/24`, the LAN is `192.168.1.0/24`.

None of it is done by the CLI. Each step changes the lab host's operating system, so you run it there, with `sudo`. Keep one SSH session open while you change SSH or the firewall, so a mistake doesn't lock you out.

| What | Who reaches it, after this page |
|---|---|
| SSH (22) | the LAN, with a key only |
| Cockpit (9090) | the LAN |
| The pages, over HTTPS (8443) | the LAN |
| The Kubernetes API (16443) | the LAN, with a workstation's certificate |

The platform itself narrows the rest: in the cluster, [network policies](how-its-built.md#phase-11-closing-what-doesnt-need-to-be-open) keep each namespace to itself, and the ingress hides the gateway's map of its API.

## A fixed address

The domain points at the lab host, so its address must not change: reserve it for the lab host's MAC address in your router's DHCP settings. Workstations can keep changing addresses, because the firewall below admits the whole LAN.

## SSH with a key only

After `ssh-copy-id` ([Installing](install.md#1-prepare-a-linux-lab-host)) works, turn passwords off:

```bash
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' \
  | sudo tee /etc/ssh/sshd_config.d/10-key-only.conf
sudo sshd -t && sudo systemctl reload ssh
```

From the workstation, a login without the key must now fail:

```console
$ ssh -o PubkeyAuthentication=no you@192.168.1.105
you@192.168.1.105: Permission denied (publickey).
```

## Security updates

```bash
sudo apt install unattended-upgrades
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' \
  | sudo tee /etc/apt/apt.conf.d/20auto-upgrades
sudo unattended-upgrade --dry-run --debug 2>&1 | grep -i 'allowed origins'
```

- **It installs updates from Debian only,** once a day: security updates and stable point releases (`Allowed origins` lists them). Docker comes from Docker's own repository, so it isn't upgraded automatically. That's on purpose: restarting Docker stops the cluster, and [the boot service](install.md#5-on-the-lab-host-start-the-cluster-at-boot) brings it back only on the next boot. Upgrade Docker by hand, then run `sudo systemctl restart llm-bonsai-cluster`.
- **It doesn't reboot.** A new kernel waits for the next reboot. `/run/reboot-required` exists when one is due.

## A firewall

There are two firewalls, because Docker routes the published ports around the host's own:

- **The host's own ports** (SSH, Cockpit) go through the `INPUT` chain, which ufw manages.
- **Docker's published ports** are rewritten to the cluster's container before `INPUT`, and then forwarded. Docker's rules accept them ahead of ufw's, so ufw never sees them. Docker leaves one chain for your own rules, `DOCKER-USER`, which forwarded packets pass through first.

### The host's own ports: ufw

Replace `192.168.1.0/24` with your LAN:

```bash
sudo apt install ufw
sudo ufw default deny incoming
sudo ufw allow from 192.168.1.0/24 to any port 22 proto tcp     # SSH
sudo ufw allow from 192.168.1.0/24 to any port 9090 proto tcp   # Cockpit
sudo ufw enable
sudo ufw status verbose
```

To narrow SSH or Cockpit to the workstation, use its address instead of the LAN's, such as `from 192.168.1.104`.

### Docker's published ports: DOCKER-USER

Save this as `/usr/local/sbin/llm-bonsai-firewall`, with your LAN in `LAN`, and your ports if `host.toml` changed them. Then `sudo chmod 755` it:

```sh
#!/bin/sh
# Only the LAN reaches the ports Docker publishes for the platform: the pages (HTTPS) and the Kubernetes API.
# A chain of its own, jumped to from Docker's DOCKER-USER. Safe to re-run.
set -eu

LAN=192.168.1.0/24   # an example: your LAN
HTTPS=8443
KUBERNETES=16443

iptables -N LLM-BONSAI 2>/dev/null || iptables -F LLM-BONSAI
iptables -C DOCKER-USER -j LLM-BONSAI 2>/dev/null || iptables -I DOCKER-USER -j LLM-BONSAI

# Connections to a published port, matched on the port the client asked for: by now Docker has rewritten
# it to the container's (16443 to 8443, 8443 to 30443). Replies pass, being the other direction.
for port in "$HTTPS" "$KUBERNETES"; do
  iptables -A LLM-BONSAI -p tcp -m conntrack --ctstate DNAT --ctdir ORIGINAL --ctorigdstport "$port" \
    ! -s "$LAN" -j DROP
done
```

Run it at boot, after Docker and before the cluster, and again whenever Docker restarts. Save this as `/etc/systemd/system/llm-bonsai-firewall.service`:

```ini
[Unit]
Description=llm-bonsai: who may reach the platform's published ports
After=docker.service
PartOf=docker.service
Before=llm-bonsai-cluster.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/llm-bonsai-firewall

[Install]
WantedBy=docker.service
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now llm-bonsai-firewall.service
sudo iptables -L LLM-BONSAI -v -n
```

- **Match on `--ctorigdstport`, not `--dport`.** In `DOCKER-USER` the destination is already the container's port, and the API's is 8443, the same number as the pages' published port. The connection's original port is the one a client used.
- **`--ctstate DNAT`** limits the rules to connections Docker rewrote, so the cluster's own connections out are never matched.
- **IPv6.** Docker also listens on `[::]` for both ports. Without IPv6 on its network, the cluster's container has no IPv6 address, and Docker's proxy accepts those connections on the host itself: they go through `INPUT`, where ufw's default denies them. This network had no IPv6, so that path wasn't tested.
- **The Kubernetes API is open to the LAN, not to anyone on it.** Only a workstation's client certificate, from `join`, gets past the API server. To narrow it to your workstations' addresses as well, reserve those addresses too, and add a rule that drops port 16443 from any other.
- **After editing the script,** `sudo systemctl restart llm-bonsai-firewall` applies it.

### Check it

From the workstation, everything must work as before:

```bash
llm-bonsai status
llm-bonsai probe smoke
curl --cacert ~/.config/llm-bonsai/ca.crt https://langfuse.<domain>:8443/api/public/health
```

On the lab host, each rule's packet counter shows what it matched:

```bash
sudo iptables -L LLM-BONSAI -v -n
```

From inside the LAN, nothing is dropped, so that proves little. To see the rules bite, load them for a LAN you're not on, with the real ones back in three minutes:

```bash
sed 's#^LAN=.*#LAN=10.0.0.0/8#' /usr/local/sbin/llm-bonsai-firewall | sudo sh
sudo systemd-run --on-active=180 systemctl restart llm-bonsai-firewall
```

Meanwhile, from the workstation, both published ports time out, and SSH, which ufw allows, still answers:

```console
$ curl -m 5 --cacert ~/.config/llm-bonsai/ca.crt https://langfuse.<domain>:8443/api/public/health
curl: (28) Connection timed out after … milliseconds
$ kubectl --kubeconfig ~/.config/llm-bonsai/kubeconfig get nodes --request-timeout=5s
Unable to connect to the server: context deadline exceeded (Client.Timeout exceeded while awaiting headers)
$ nc -z 192.168.1.105 22
Connection to 192.168.1.105 port 22 [tcp/ssh] succeeded!
```

## Encrypt the disk

The platform's credentials are in the cluster's etcd, unencrypted, and its databases hold every prompt and answer that went through the gateway. All of it is under Docker's data root, `/var/lib/docker` or the `data-root` you picked. A stolen notebook gives all of it away, unless the disk is encrypted:

- **At install time,** pick "Guided - use entire disk and set up encrypted LVM" in Debian's installer. Put Docker's data root on the encrypted volume, or encrypt the second disk with LUKS too.
- **An existing install** can't be encrypted in place: it means reinstalling. Back up the credentials first (`llm-bonsai credentials backup`).
- **The cost: someone types the passphrase at every boot.** Until then, the platform is down: the cluster's boot service waits for the disk. On a machine without a screen, `dropbear-initramfs` lets you type it over SSH instead.
