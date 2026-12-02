"""Network exposure: Traefik serves every page over HTTPS on <page>.<domain>, with a certificate from the
platform's own CA in cert-manager, and basic auth in front of Prometheus, which has no login of its own.

Langfuse and the gateway keep their own logins and keys: an outer login would take the Authorization
header that the gateway's keys and Langfuse's API keys travel in. See docs/adr/0002.
"""

from collections.abc import Sequence
from typing import Any

from llm_bonsai.catalog import (
    COMPONENT_LABEL,
    GATEWAY,
    INGRESS_NAMESPACE,
    LANGFUSE,
    PART_OF,
    PART_OF_LABEL,
    PROMETHEUS,
    PROMETHEUS_USER,
)
from llm_bonsai.clients.credentials import secret
from llm_bonsai.config.access import Access
from llm_bonsai.config.lab_config import PAGES, PageName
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
# On what `setup ingress` creates in the platform's namespaces, so `teardown` and local exposure can find it.
LABELS = {PART_OF_LABEL: PART_OF, COMPONENT_LABEL: "ingress"}
SELECTOR = ",".join(f"{key}={value}" for key, value in LABELS.items())
MIDDLEWARE_CRD = "middlewares.traefik.io"
# The gateway answers these without a key, and together they map its whole API (the OpenAPI schema is 2 MB):
# the ingress answers 404 instead. Its health checks stay public. With local exposure, only loopback reaches them.
HIDDEN_GATEWAY_PATHS = ("/routes", "/openapi.json")
NOT_FOUND = "not-found"

SERVICES: dict[PageName, Service] = {"langfuse": LANGFUSE, "gateway": GATEWAY, "prometheus": PROMETHEUS}


def traefik_values() -> dict[str, Any]:
    return {"ports": {"websecure": {"nodePort": NODE_PORT}}}


CERT_MANAGER_API = "cert-manager.io/v1"


def ca_objects(access: Access) -> list[dict[str, Any]]:
    """A CA of the platform's own, started by a self-signed issuer, and the issuer that signs with it.

    The CA may only sign names under the domain: clients trust it by hand, and anyone holding a cluster-admin
    kubeconfig can read its key, so it must not be able to vouch for any other site.
    """
    metadata = {"namespace": INGRESS_NAMESPACE}
    return [
        {
            "apiVersion": CERT_MANAGER_API,
            "kind": "Issuer",
            "metadata": {**metadata, "name": "llm-bonsai-self-signed"},
            "spec": {"selfSigned": {}},
        },
        {
            "apiVersion": CERT_MANAGER_API,
            "kind": "Certificate",
            "metadata": {**metadata, "name": CA_CERTIFICATE},
            "spec": {
                "isCA": True,
                "commonName": "llm-bonsai lab CA",
                "secretName": CA_CERTIFICATE,
                "duration": "87600h",  # ten years: every client trusts it by hand
                "privateKey": {"algorithm": "ECDSA", "size": 256},
                "nameConstraints": {"critical": True, "permitted": {"dnsDomains": [access.domain]}},
                "issuerRef": {"name": "llm-bonsai-self-signed", "kind": "Issuer"},
            },
        },
        {
            "apiVersion": CERT_MANAGER_API,
            "kind": "Issuer",
            "metadata": {**metadata, "name": CA_ISSUER},
            "spec": {"ca": {"secretName": CA_CERTIFICATE}},
        },
    ]


def ca_for_another_domain(installed: dict[str, Any], access: Access) -> bool:
    """Whether the CA Certificate on the cluster was made for another domain (or before its name constraints).

    cert-manager doesn't re-issue a CA when only its name constraints change, and a new CA wouldn't re-sign
    the pages' certificate either, so both have to be issued again from scratch."""
    wanted: object = next(o for o in ca_objects(access) if o["kind"] == "Certificate")["spec"]["nameConstraints"]
    found: object = installed["spec"].get("nameConstraints")
    return found != wanted


def pages_certificate(access: Access) -> dict[str, Any]:
    """The certificate the CA signs for every page's host, which Traefik serves from the ingress namespace."""
    return {
        "apiVersion": CERT_MANAGER_API,
        "kind": "Certificate",
        "metadata": {"namespace": INGRESS_NAMESPACE, "name": TLS_CERTIFICATE},
        "spec": {
            "secretName": TLS_CERTIFICATE,
            "dnsNames": [access.host(page) for page in PAGES],
            "privateKey": {"algorithm": "ECDSA", "size": 256},
            "issuerRef": {"name": CA_ISSUER, "kind": "Issuer"},
        },
    }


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


def hidden(access: Access, page: PageName, paths: Sequence[str]) -> dict[str, Any]:
    """An Ingress of its own that answers 404 for these exact paths of a page."""
    found = ingress(access, page, middleware=NOT_FOUND)
    metadata, http = found["metadata"], found["spec"]["rules"][0]["http"]
    metadata["name"] = f"{page}-{NOT_FOUND}"
    # Ahead of the page's own "/", whatever the rules' lengths, which Traefik orders by otherwise.
    metadata["annotations"]["traefik.ingress.kubernetes.io/router.priority"] = "1000"
    backend = http["paths"][0]["backend"]
    http["paths"] = [{"path": path, "pathType": "Exact", "backend": backend} for path in paths]
    return found


def middleware(name: str, namespace: str, spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "apiVersion": "traefik.io/v1alpha1",
        "kind": "Middleware",
        "metadata": {"name": name, "namespace": namespace, "labels": LABELS},
        "spec": spec,
    }


def ingress_objects(access: Access, prometheus_password: str) -> list[dict[str, Any]]:
    """An Ingress per page, the gateway's API map hidden, and basic auth in front of Prometheus.

    Prometheus' Ingress exists even before `setup prometheus`: until then Traefik answers 404,
    as for any host it has no route to."""
    namespace = PROMETHEUS.namespace
    return [
        ingress(access, "langfuse"),
        ingress(access, "gateway"),
        # Traefik has no middleware that refuses every request, so this one allows only an address no client
        # comes from.
        middleware(
            NOT_FOUND, GATEWAY.namespace, {"ipAllowList": {"sourceRange": ["0.0.0.0/32"], "rejectStatusCode": 404}}
        ),
        hidden(access, "gateway", HIDDEN_GATEWAY_PATHS),
        # Traefik reads plain username and password keys from a basic-auth Secret.
        secret(
            BASIC_AUTH,
            namespace,
            {"username": PROMETHEUS_USER, "password": prometheus_password},
            type_="kubernetes.io/basic-auth",
            labels=LABELS,
        ),
        middleware(BASIC_AUTH, namespace, {"basicAuth": {"secret": BASIC_AUTH}}),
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
