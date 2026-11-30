---
status: accepted (2026-11-29); the configurable domain shipped in 0.2.0; the network mode is [ADR 0002](0002-network-exposure.md)
---

# Local first; network access later through ingress, TLS and auth

The lab's web pages are reached on a configurable domain (default `localhost`) through `kubectl port-forward`, which listens only on loopback, so the domain must resolve to this machine. Reaching the lab from another machine is a planned, separate mode: an ingress per service with TLS from the cert-manager the lab already installs, and a login in front of everything (Prometheus has none of its own). We rejected widening the port-forwards with `--address 0.0.0.0`: it is one flag away, but it would put unauthenticated, unencrypted admin pages on the network. Every URL the lab prints or configures is built from the access settings in one place (`lab.config.access`), so adding the network mode changes that place rather than `localhost` strings scattered through the code. Since [ADR 0003](0003-lab-host-and-workstation.md), that place is `lab.access`, and the domain is the lab host's: local exposure is always `localhost`.
