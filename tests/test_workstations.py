import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID
from typer.testing import CliRunner

from llm_bonsai.cli import app
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core import workstations
from llm_bonsai.errors import LabError

NETWORK = Access(publish=Publish(domain="bonsai.lan"))
EXPIRES = datetime(2027, 11, 30, 12, tzinfo=UTC)


def signed(request_pem: str) -> bytes:
    """What the cluster's CA would issue for a request: here, signed by a throwaway CA."""
    request = x509.load_pem_x509_csr(request_pem.encode())
    ca_key = workstations.new_key()
    ca = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "minikubeCA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(request.subject)
        .issuer_name(ca)
        .public_key(request.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(EXPIRES - timedelta(days=365))
        .not_valid_after(EXPIRES)
        .sign(ca_key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


class FakeCluster:
    """Answers `issue`'s kubectl calls, and records them with what they sent on stdin."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.request_pem = ""

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        self.calls.append((cmd, stdin))
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "apply" in cmd and stdin and "CertificateSigningRequest" in stdin:
            spec = json.loads(stdin)["items"][0]["spec"]
            self.request_pem = base64.b64decode(spec["request"]).decode()
        if "jsonpath={.status.certificate}" in cmd:
            return base64.b64encode(signed(self.request_pem)).decode()
        if "view" in cmd:
            return json.dumps({"clusters": [{"cluster": {"certificate-authority-data": "Q0E="}}]})
        return ""

    def applied(self, kind: str) -> dict[str, object]:
        return next(
            json.loads(stdin)["items"][0] for cmd, stdin in self.calls if "apply" in cmd and stdin and kind in stdin
        )


def lab_kube(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster) -> Kube:
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    return Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))


def test_names_are_checked_and_a_host_name_becomes_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert workstations.checked_name("mac-1") == "mac-1"
    for wrong in ("Mac", "-mac", "mac_1", "a" * 41, ""):
        with pytest.raises(LabError, match="can't name a workstation"):
            workstations.checked_name(wrong)
    monkeypatch.setattr("llm_bonsai.core.workstations.socket.gethostname", lambda: "Caua's MacBook-Pro.local")
    assert workstations.default_name() == "caua-s-macbook-pro"


def test_issuing_signs_the_request_and_binds_only_that_user_to_cluster_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    key = workstations.new_key()
    issued = workstations.issue(
        lab_kube(monkeypatch, tmp_path, cluster), NETWORK, "mac", workstations.signing_request(key, "mac"), "10.0.0.7"
    )
    kubectl = [cmd[cmd.index("lab-ctx") + 1 :] for cmd, _ in cluster.calls if "lab-ctx" in cmd]
    assert kubectl[:3] == [
        ("delete", "csr", "llm-bonsai-workstation-mac", "--ignore-not-found"),  # one left from an earlier join
        ("apply", "-f", "-"),
        ("certificate", "approve", "llm-bonsai-workstation-mac"),
    ]
    request = cluster.applied("CertificateSigningRequest")
    assert request["spec"] == {
        "request": request["spec"]["request"],  # type: ignore[index]
        "signerName": "kubernetes.io/kube-apiserver-client",
        "expirationSeconds": 365 * 24 * 3600,
        "usages": ["client auth"],
    }
    binding = cluster.applied("ClusterRoleBinding")
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "cluster-admin",
    }
    assert binding["subjects"] == [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": "llm-bonsai:workstation:mac"}
    ]
    notes = binding["metadata"]["annotations"]  # type: ignore[index]
    assert notes["llm-bonsai/address"] == "10.0.0.7" and notes["llm-bonsai/expires"] == EXPIRES.isoformat()
    assert issued.server == "https://bonsai.lan:16443" and issued.tls_server_name == "control-plane.minikube.internal"
    assert issued.cluster_ca == "Q0E=" and issued.expires == EXPIRES.isoformat()


def test_a_request_for_another_user_or_a_group_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kube = lab_kube(monkeypatch, tmp_path, FakeCluster())
    key = workstations.new_key()
    with pytest.raises(LabError, match="must name the user llm-bonsai:workstation:mac"):
        workstations.issue(kube, NETWORK, "mac", workstations.signing_request(key, "other"), "?")
    masters = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "llm-bonsai:workstation:mac"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:masters"),
        ]
    )
    pem = x509.CertificateSigningRequestBuilder().subject_name(masters).sign(key, hashes.SHA256())
    with pytest.raises(LabError, match="and nothing else"):
        workstations.issue(kube, NETWORK, "mac", pem.public_bytes(serialization.Encoding.PEM).decode(), "?")
    with pytest.raises(LabError, match="publishes nothing"):
        workstations.issue(kube, Access(), "mac", workstations.signing_request(key, "mac"), "?")


def test_the_kubeconfig_holds_the_key_made_on_this_machine() -> None:
    key = workstations.new_key()
    issued = workstations.Issued(
        name="mac",
        context="llm-bonsai",
        server="https://bonsai.lan:16443",
        tls_server_name="control-plane.minikube.internal",
        cluster_ca="Q0E=",
        certificate="Q0VSVA==",
        expires=EXPIRES.isoformat(),
    )
    config = workstations.kubeconfig(issued, key)
    assert config["contexts"] == [
        {"name": "llm-bonsai", "context": {"cluster": "llm-bonsai", "user": "llm-bonsai-workstation-mac"}}
    ]
    user = config["users"][0]["user"]
    loaded = serialization.load_pem_private_key(base64.b64decode(user["client-key-data"]), password=None)
    assert loaded.public_key().public_numbers() == key.public_key().public_numbers()  # type: ignore[union-attr]
    assert config["clusters"][0]["cluster"]["tls-server-name"] == "control-plane.minikube.internal"


def test_join_writes_a_private_kubeconfig_and_the_labs_ca(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "llm-bonsai")
    sent: list[tuple[tuple[str, ...], str | None]] = []

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        sent.append((cmd, stdin))
        if cmd[0] == "ssh":
            assert stdin is not None and "PRIVATE KEY" not in stdin  # only the request leaves this machine
            certificate = base64.b64encode(signed(stdin)).decode()
            return json.dumps(
                {
                    "name": "mac",
                    "context": "llm-bonsai",
                    "server": "https://bonsai.lan:16443",
                    "tls_server_name": "control-plane.minikube.internal",
                    "cluster_ca": "Q0E=",
                    "certificate": certificate,
                    "expires": EXPIRES.isoformat(),
                }
            )
        if "get-contexts" in cmd:
            return "llm-bonsai\n"
        return json.dumps({"data": {"tls.crt": base64.b64encode(b"PAGES CA").decode()}})  # the ingress's CA Secret

    monkeypatch.setattr("llm_bonsai.commands.workstations.run", run)
    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    result = CliRunner().invoke(app, ["join", "you@192.168.1.20", "--name", "mac"], terminal_width=200)
    assert result.exit_code == 0, result.output
    assert sent[0][0] == ("ssh", "you@192.168.1.20", "sh -lc 'llm-bonsai workstations add mac'")
    assert "joined as mac, through https://bonsai.lan:16443; the certificate expires 2027-11-30" in result.output
    kubeconfig = tmp_path / "kubeconfig"
    assert kubeconfig.stat().st_mode & 0o777 == 0o600
    assert json.loads(kubeconfig.read_text())["users"][0]["name"] == "llm-bonsai-workstation-mac"
    assert (tmp_path / "ca.crt").read_text() == "PAGES CA"
    again = CliRunner().invoke(app, ["join", "you@192.168.1.20", "--name", "mac"], input="n\n")
    assert again.exit_code == 1 and "Replace" in again.output  # asks before replacing a kubeconfig


def test_list_reads_the_bindings_and_remove_revokes_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bindings = {
        "items": [
            {
                "metadata": {
                    "name": "llm-bonsai-workstation-mac",
                    "annotations": {
                        "llm-bonsai/address": "192.168.1.104",
                        "llm-bonsai/joined": "2026-11-30T12:00:00+00:00",
                        "llm-bonsai/expires": EXPIRES.isoformat(),
                    },
                }
            }
        ]
    }
    calls: list[tuple[str, ...]] = []

    def run(*cmd: str, **kwargs: object) -> str:
        calls.append(cmd)
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "delete" in cmd:
            return (
                'clusterrolebinding.rbac.authorization.k8s.io "llm-bonsai-workstation-mac" deleted\n'
                if ("llm-bonsai-workstation-mac" in cmd)
                else ""
            )
        return json.dumps(bindings)

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    kube = Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))
    assert workstations.joined(kube) == [
        workstations.Workstation("mac", "192.168.1.104", "2026-11-30T12:00:00+00:00", EXPIRES.isoformat())
    ]
    assert "app.kubernetes.io/part-of=llm-bonsai,app.kubernetes.io/component=workstation" in calls[-1]
    assert workstations.remove(kube, "mac") and not workstations.remove(kube, "gone")
