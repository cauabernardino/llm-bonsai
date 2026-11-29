---
status: accepted (2026-11-29); the configurable domain and the network mode aren't built yet
---

# Local first; network access later through ingress, TLS and auth

The lab's web pages will be reached on a configurable domain (default `localhost`) through `kubectl port-forward`, which listens only on loopback, so the domain must resolve to this machine. Reaching the lab from another machine is a planned, separate mode: an ingress per service with TLS from the cert-manager the lab already installs, and a login in front of everything (Prometheus has none of its own). We rejected widening the port-forwards with `--address 0.0.0.0`: it is one flag away, but it would put unauthenticated, unencrypted admin pages on the network. Every URL the lab prints or configures will be built from the access settings in one place, so adding the network mode changes that place rather than the `localhost` strings scattered through the code today.
