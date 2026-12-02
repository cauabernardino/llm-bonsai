"""Workstations: the machines that drive the platform, each with a client certificate of its own (docs/adr/0003).

`join`, on the workstation, makes a private key that never leaves it and sends only a certificate signing
request, over SSH, to `workstations add` on the lab host. That submits it to the cluster's
CertificateSigningRequest API, approves it, and binds the certificate's user to cluster-admin. Deleting the
binding revokes the workstation, and the certificate expires after a year. `join` again issues a new one; the
old one stays valid until it expires, since both name the same user, so only `workstations remove` cuts off a
lost machine.
"""

import base64
import re
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pydantic import BaseModel, ConfigDict

from llm_bonsai.catalog import COMPONENT_LABEL, PART_OF, PART_OF_LABEL
from llm_bonsai.clients.kube import WORKSTATION_USER_PREFIX as USER_PREFIX
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.access import Access
from llm_bonsai.errors import LabError

# What minikube's API server certificate names: the published port is reached by the platform's domain instead.
TLS_SERVER_NAME = "control-plane.minikube.internal"
OBJECT_PREFIX = "llm-bonsai-workstation-"  # the CertificateSigningRequest and the ClusterRoleBinding
LABELS = {PART_OF_LABEL: PART_OF, COMPONENT_LABEL: "workstation"}
ADDRESS, JOINED, EXPIRES = "llm-bonsai/address", "llm-bonsai/joined", "llm-bonsai/expires"
VALID_SECONDS = 365 * 24 * 3600
NAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?")


def checked_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise LabError(f"{name!r} can't name a workstation: use up to 40 lowercase letters, digits and inner hyphens")
    return name


def default_name() -> str:
    """This machine's host name, as a workstation name: MacBook-Pro.local → macbook-pro."""
    label = socket.gethostname().split(".")[0].lower()
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", label)).strip("-")[:40].strip("-") or "workstation"


# On the workstation.


def new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def signing_request(key: ec.EllipticCurvePrivateKey, name: str) -> str:
    """A PEM certificate signing request for this workstation's user, and no groups."""
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, USER_PREFIX + name)])
    request = x509.CertificateSigningRequestBuilder().subject_name(subject).sign(key, hashes.SHA256())
    return request.public_bytes(serialization.Encoding.PEM).decode()


class Issued(BaseModel):
    """What `workstations add` prints for `join`: everything a kubeconfig needs but the private key."""

    model_config = ConfigDict(frozen=True, extra="ignore")  # a newer lab host may say more

    name: str
    server: str
    tls_server_name: str
    cluster_ca: str  # base64 PEM, as kubeconfig's certificate-authority-data
    certificate: str  # base64 PEM, as kubeconfig's client-certificate-data
    expires: str  # ISO 8601, UTC


def kubeconfig(issued: Issued, key: ec.EllipticCurvePrivateKey, context: str) -> dict[str, Any]:
    """Named after this machine's kube context for the platform, which may not be the lab host's."""
    key_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    user = OBJECT_PREFIX + issued.name
    return {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": context,
                "cluster": {
                    "server": issued.server,
                    "tls-server-name": issued.tls_server_name,
                    "certificate-authority-data": issued.cluster_ca,
                },
            }
        ],
        "users": [
            {
                "name": user,
                "user": {
                    "client-certificate-data": issued.certificate,
                    "client-key-data": base64.b64encode(key_pem).decode(),
                },
            }
        ],
        "contexts": [{"name": context, "context": {"cluster": context, "user": user}}],
        "current-context": context,
    }


# On the lab host, or any machine with the platform's admin rights.


def issue(kube: Kube, access: Access, name: str, request_pem: str, address: str, renew: bool = False) -> Issued:
    """Sign the workstation's request with the cluster's CA, and bind its user to cluster-admin. A name another
    workstation already holds is refused unless `renew`: two machines would share one identity."""
    if not access.network:
        raise LabError(
            "the lab host publishes nothing to the network, so no other machine can reach its Kubernetes API: "
            "add [publish] to its host.toml first (docs/install.md#a-lab-host-and-a-workstation)"
        )
    try:
        requested = x509.load_pem_x509_csr(request_pem.encode())
    except ValueError:
        raise LabError("no certificate signing request on stdin: `llm-bonsai join` sends one") from None
    common_names = requested.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if [attribute.value for attribute in common_names] != [USER_PREFIX + name] or len(requested.subject) != 1:
        raise LabError(f"the signing request must name the user {USER_PREFIX}{name}, and nothing else")
    holder = next((workstation for workstation in joined(kube) if workstation.name == name), None)
    if holder is not None and not renew:
        raise LabError(
            f"a workstation named {name} already joined, from {holder.address}: pick another with `--name`, "
            "or revoke it first with `llm-bonsai workstations remove`"
        )
    certificate = signed_certificate(kube, OBJECT_PREFIX + name, request_pem)
    expires = x509.load_pem_x509_certificate(certificate).not_valid_after_utc
    kube.apply_objects([binding(name, address, expires)])
    # Every namespace has the cluster's CA in this ConfigMap: no admin key needs reading to get it.
    cluster_ca = (kube.configmap_data("kube-public", "kube-root-ca.crt") or {}).get("ca.crt", "")
    return Issued(
        name=name,
        server=access.kubernetes_url,
        tls_server_name=TLS_SERVER_NAME,
        cluster_ca=base64.b64encode(cluster_ca.encode()).decode(),
        certificate=base64.b64encode(certificate).decode(),
        expires=expires.isoformat(),
    )


def signed_certificate(kube: Kube, object_name: str, request_pem: str, timeout_s: int = 30) -> bytes:
    """Submit, approve and wait for a client certificate: the PEM the cluster's CA signed."""
    kube.kubectl("delete", "csr", object_name, "--ignore-not-found")  # one left from an earlier join
    kube.apply_objects([signing_request_object(object_name, request_pem)])
    kube.kubectl("certificate", "approve", object_name)
    deadline = time.monotonic() + timeout_s
    while True:
        found = kube.kubectl("get", "csr", object_name, "-o", "jsonpath={.status.certificate}")
        if found:
            return base64.b64decode(found)
        if time.monotonic() > deadline:
            raise LabError(f"the cluster approved {object_name} but issued no certificate in {timeout_s}s")
        time.sleep(1)


def signing_request_object(object_name: str, request_pem: str) -> dict[str, Any]:
    return {
        "apiVersion": "certificates.k8s.io/v1",
        "kind": "CertificateSigningRequest",
        "metadata": {"name": object_name, "labels": LABELS},
        "spec": {
            "request": base64.b64encode(request_pem.encode()).decode(),
            "signerName": "kubernetes.io/kube-apiserver-client",
            "expirationSeconds": VALID_SECONDS,
            "usages": ["client auth"],
        },
    }


def binding(name: str, address: str, expires: datetime) -> dict[str, Any]:
    joined = datetime.now(UTC).replace(microsecond=0)
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "ClusterRoleBinding",
        "metadata": {
            "name": OBJECT_PREFIX + name,
            "labels": LABELS,
            "annotations": {ADDRESS: address, JOINED: joined.isoformat(), EXPIRES: expires.isoformat()},
        },
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "cluster-admin"},
        "subjects": [{"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": USER_PREFIX + name}],
    }


@dataclass(frozen=True)
class Workstation:
    name: str
    address: str
    joined: str
    expires: str  # ISO 8601, or "?" for a binding without the annotation

    def expired(self, now: datetime) -> bool:
        try:
            return datetime.fromisoformat(self.expires) <= now
        except ValueError:
            return False


def joined(kube: Kube) -> list[Workstation]:
    selector = ",".join(f"{key}={value}" for key, value in LABELS.items())
    found = kube.kubectl_json("get", "clusterrolebindings", "-l", selector)
    workstations: list[Workstation] = []
    for item in found["items"]:
        metadata = item["metadata"]
        notes: dict[str, str] = metadata.get("annotations") or {}
        name = str(metadata["name"]).removeprefix(OBJECT_PREFIX)
        workstations.append(Workstation(name, notes.get(ADDRESS, "?"), notes.get(JOINED, "?"), notes.get(EXPIRES, "?")))
    return sorted(workstations, key=lambda workstation: workstation.name)


def remove(kube: Kube, name: str) -> bool:
    """Revoke a workstation: without its binding, its certificate still says who it is, but may do nothing."""
    said = kube.kubectl("delete", "clusterrolebinding", OBJECT_PREFIX + checked_name(name), "--ignore-not-found")
    return bool(said.strip())


def this_workstation(kube: Kube) -> str | None:
    """The workstation this lab home's kubeconfig belongs to; None for the lab host's own, or minikube's admin."""
    if kube.location.kubeconfig is None:
        return None
    user = kube.kubectl("config", "view", "--minify", "-o", "jsonpath={.users[0].name}").strip()
    return user.removeprefix(OBJECT_PREFIX) if user.startswith(OBJECT_PREFIX) else None
