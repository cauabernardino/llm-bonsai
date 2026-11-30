"""Network exposure: Traefik serves every page over HTTPS on <page>.<domain>, with a certificate from the
lab's own CA in cert-manager, and basic auth in front of Prometheus, which has no login of its own.

Langfuse and the gateway keep their own logins and keys: an outer login would take the Authorization
header that the gateway's keys and Langfuse's API keys travel in. See docs/adr/0002.
"""

from typing import Any

from llm_bonsai.catalog import GATEWAY, INGRESS_NAMESPACE, LANGFUSE, PROMETHEUS, PROMETHEUS_USER
from llm_bonsai.config.lab_config import PAGES, Access, PageName
from llm_bonsai.core.install.credentials import secret
from llm_bonsai.models.lab import Chart, Service

TRAEFIK = Chart(
    release="traefik",
    chart="traefik",
    repo="https://traefik.github.io/charts",
    version="42.4.3",
    namespace=INGRESS_NAMESPACE,
    values="traefik/values.yaml",
    create_namespace=True,
    wait_timeout="5m",
)
INGRESS_CLASS = TRAEFIK.release  # the chart names its IngressClass after the release
# The websecure entrypoint's NodePort, which `setup cluster` publishes on the lab host's https port.
NODE_PORT = 30443

# Each Certificate shares its name with the Secret cert-manager writes it to.
CA_CERTIFICATE = "llm-bonsai-ca"
TLS_CERTIFICATE = "llm-bonsai-tls"  # also in infra/traefik/values.yaml, as the default certificate
CA_ISSUER = "llm-bonsai-ca"
CA_FILE = "ca.crt"  # in the lab home: what browsers and clients on other machines trust
BASIC_AUTH = "prometheus-basic-auth"
# On what `setup ingress` creates in the lab's namespaces, so `teardown` and local exposure can find it.
LABELS = {"app.kubernetes.io/part-of": "llm-bonsai", "app.kubernetes.io/component": "ingress"}
SELECTOR = ",".join(f"{key}={value}" for key, value in LABELS.items())
MIDDLEWARE_CRD = "middlewares.traefik.io"

SERVICES: dict[PageName, Service] = {"langfuse": LANGFUSE, "gateway": GATEWAY, "prometheus": PROMETHEUS}


def traefik_values() -> dict[str, Any]:
    return {"ports": {"websecure": {"nodePort": NODE_PORT}}}


def tls_objects(access: Access) -> list[dict[str, Any]]:
    """A CA of the lab's own, and the certificate it signs for every page's host.

    A self-signed issuer starts the CA; the CA then signs the pages' certificate. Everything lives in the
    ingress namespace, next to Traefik, which reads the certificate from there.
    """
    metadata = {"namespace": INGRESS_NAMESPACE}
    issuer = {"apiVersion": "cert-manager.io/v1", "kind": "Issuer"}
    certificate = {"apiVersion": "cert-manager.io/v1", "kind": "Certificate"}
    return [
        {**issuer, "metadata": {**metadata, "name": "llm-bonsai-self-signed"}, "spec": {"selfSigned": {}}},
        {
            **certificate,
            "metadata": {**metadata, "name": CA_CERTIFICATE},
            "spec": {
                "isCA": True,
                "commonName": "llm-bonsai lab CA",
                "secretName": CA_CERTIFICATE,
                "duration": "87600h",  # ten years: every client trusts it by hand
                "privateKey": {"algorithm": "ECDSA", "size": 256},
                "issuerRef": {"name": "llm-bonsai-self-signed", "kind": "Issuer"},
            },
        },
        {**issuer, "metadata": {**metadata, "name": CA_ISSUER}, "spec": {"ca": {"secretName": CA_CERTIFICATE}}},
        {
            **certificate,
            "metadata": {**metadata, "name": TLS_CERTIFICATE},
            "spec": {
                "secretName": TLS_CERTIFICATE,
                "dnsNames": [access.host(page) for page in PAGES],
                "privateKey": {"algorithm": "ECDSA", "size": 256},
                "issuerRef": {"name": CA_ISSUER, "kind": "Issuer"},
            },
        },
    ]


def ingress(access: Access, page: PageName, middleware: str | None = None) -> dict[str, Any]:
    service = SERVICES[page]
    annotations = {
        "traefik.ingress.kubernetes.io/router.entrypoints": "websecure",
        "traefik.ingress.kubernetes.io/router.tls": "true",
    }
    if middleware:
        # Traefik's name for a Middleware object: <namespace>-<name>@kubernetescrd.
        annotations["traefik.ingress.kubernetes.io/router.middlewares"] = (
            f"{service.namespace}-{middleware}@kubernetescrd"
        )
    backend = {"service": {"name": service.name, "port": {"number": service.port}}}
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {"name": page, "namespace": service.namespace, "labels": LABELS, "annotations": annotations},
        "spec": {
            "ingressClassName": INGRESS_CLASS,
            "rules": [
                {
                    "host": access.host(page),
                    "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": backend}]},
                }
            ],
        },
    }


def ingress_objects(access: Access, prometheus_password: str) -> list[dict[str, Any]]:
    """An Ingress per page, and basic auth in front of Prometheus.

    Prometheus' Ingress exists even before `setup prometheus`: until then Traefik answers 404, as for any host it has no route to."""
    namespace = PROMETHEUS.namespace
    return [
        ingress(access, "langfuse"),
        ingress(access, "gateway"),
        # Traefik reads plain username and password keys from a basic-auth Secret.
        secret(
            BASIC_AUTH,
            namespace,
            {"username": PROMETHEUS_USER, "password": prometheus_password},
            kind="kubernetes.io/basic-auth",
            labels=LABELS,
        ),
        {
            "apiVersion": "traefik.io/v1alpha1",
            "kind": "Middleware",
            "metadata": {"name": BASIC_AUTH, "namespace": namespace, "labels": LABELS},
            "spec": {"basicAuth": {"secret": BASIC_AUTH}},
        },
        ingress(access, "prometheus", middleware=BASIC_AUTH),
    ]


def published_ports(docker_port: str) -> set[int]:
    """The host ports a container port is published on to every interface, from `docker port <name> <port>`
    (lines such as 0.0.0.0:8443, [::]:8443, or 127.0.0.1:49946, which only this machine reaches)."""
    found: set[int] = set()
    for line in docker_port.splitlines():
        address, _, port = line.strip().rpartition(":")
        if address in ("0.0.0.0", "[::]") and port.isdigit():  # noqa: S104 (reading Docker's bindings)
            found.add(int(port))
    return found
