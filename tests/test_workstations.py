import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID
from typer.testing import CliRunner

from llm_bonsai.cli import app
from llm_bonsai.clients.kube import Kube, revoked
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
    ca = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "minikubeCA")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(request.subject)
        .issuer_name(ca)
        .public_key(request.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(EXPIRES - timedelta(days=365))
        .not_valid_after(EXPIRES)
        .sign(workstations.new_key(), hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def binding_item(name: str, address: str, expires: str = EXPIRES.isoformat()) -> dict[str, Any]:
    notes = {
        "llm-bonsai/address": address,
        "llm-bonsai/joined": "2026-11-30T12:00:00+00:00",
        "llm-bonsai/expires": expires,
    }
    return {"metadata": {"name": f"llm-bonsai-workstation-{name}", "annotations": notes}}


class FakeCluster:
    """Answers `issue`'s and the list's kubectl calls, and records them with what they sent on stdin."""

    def __init__(self, *bindings: dict[str, Any]) -> None:
        self.bindings = list(bindings)
        self.calls: list[tuple[tuple[str, ...], str | None]] = []
        self.request_pem = ""

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        self.calls.append((cmd, stdin))
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "clusterrolebindings" in cmd:
            return json.dumps({"items": self.bindings})
        if "apply" in cmd and stdin and "CertificateSigningRequest" in stdin:
            spec = json.loads(stdin)["items"][0]["spec"]
            self.request_pem = base64.b64decode(spec["request"]).decode()
        if "jsonpath={.status.certificate}" in cmd:
            return base64.b64encode(signed(self.request_pem)).decode()
        if "kube-root-ca.crt" in cmd:
            return json.dumps({"data": {"ca.crt": "CLUSTER CA"}})
        return ""

    def kubectl(self) -> list[tuple[str, ...]]:
        return [cmd[cmd.index("lab-ctx") + 1 :] for cmd, _ in self.calls if "lab-ctx" in cmd]

    def applied(self, kind: str) -> dict[str, Any]:
        return next(
            json.loads(stdin)["items"][0] for cmd, stdin in self.calls if "apply" in cmd and stdin and kind in stdin
        )


def lab_kube(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster) -> Kube:
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    return Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))


def test_names_are_checked_and_a_host_name_becomes_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert workstations.checked_name("mac-1") == "mac-1"
    for wrong in ("Mac", "-mac", "mac_1", "a" * 41, "", "mac;rm"):
        with pytest.raises(LabError, match="can't name a workstation"):
            workstations.checked_name(wrong)
    monkeypatch.setattr("llm_bonsai.core.workstations.socket.gethostname", lambda: "Caua's MacBook-Pro.local")
    assert workstations.default_name() == "caua-s-macbook-pro"


def test_issuing_signs_the_request_and_binds_only_that_user_to_cluster_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    request = workstations.signing_request(workstations.new_key(), "mac")
    issued = workstations.issue(lab_kube(monkeypatch, tmp_path, cluster), NETWORK, "mac", request, "10.0.0.7")
    calls = cluster.kubectl()
    approve = calls.index(("certificate", "approve", "llm-bonsai-workstation-mac"))
    assert calls[approve - 2 : approve] == [
        ("delete", "csr", "llm-bonsai-workstation-mac", "--ignore-not-found"),  # one left from an earlier join
        ("apply", "-f", "-"),
    ]
    spec = cluster.applied("CertificateSigningRequest")["spec"]
    assert {key: value for key, value in spec.items() if key != "request"} == {
        "signerName": "kubernetes.io/kube-apiserver-client",
        "expirationSeconds": 365 * 24 * 3600,
        "usages": ["client auth"],
    }
    binding = cluster.applied("ClusterRoleBinding")
    assert binding["roleRef"]["name"] == "cluster-admin"
    assert binding["subjects"] == [
        {"apiGroup": "rbac.authorization.k8s.io", "kind": "User", "name": "llm-bonsai:workstation:mac"}
    ]
    notes = binding["metadata"]["annotations"]
    assert notes["llm-bonsai/address"] == "10.0.0.7" and notes["llm-bonsai/expires"] == EXPIRES.isoformat()
    assert issued.server == "https://bonsai.lan:16443" and issued.tls_server_name == "control-plane.minikube.internal"
    assert base64.b64decode(issued.cluster_ca) == b"CLUSTER CA" and issued.expires == EXPIRES.isoformat()
    assert not any("--raw" in call for call in calls)  # the admin's own key is never read


def test_a_name_another_workstation_holds_is_refused_unless_it_renews(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster(binding_item("macbook-pro", "192.168.1.104"))
    kube = lab_kube(monkeypatch, tmp_path, cluster)
    request = workstations.signing_request(workstations.new_key(), "macbook-pro")
    with pytest.raises(LabError, match=r"named macbook-pro already joined, from 192\.168\.1\.104: pick another"):
        workstations.issue(kube, NETWORK, "macbook-pro", request, "192.168.1.110")
    assert not any("approve" in call for call in cluster.kubectl())
    renewed = workstations.issue(kube, NETWORK, "macbook-pro", request, "192.168.1.104", renew=True)
    assert renewed.name == "macbook-pro"


def test_a_request_for_another_user_a_group_or_nothing_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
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
    with pytest.raises(LabError, match="no certificate signing request on stdin"):
        workstations.issue(kube, NETWORK, "mac", "", "?")
    with pytest.raises(LabError, match="publishes nothing"):
        workstations.issue(kube, Access(), "mac", workstations.signing_request(key, "mac"), "?")


def answer(request_pem: str) -> str:
    """What `workstations add` prints on the lab host."""
    issued = workstations.Issued(
        name="mac",
        server="https://bonsai.lan:16443",
        tls_server_name="control-plane.minikube.internal",
        cluster_ca=base64.b64encode(b"CLUSTER CA").decode(),
        certificate=base64.b64encode(signed(request_pem)).decode(),
        expires=EXPIRES.isoformat(),
    )
    return issued.model_dump_json() + "\n"


def join_cluster(monkeypatch: pytest.MonkeyPatch, home: Path, lab_host_says: str = "") -> list[tuple[str, ...]]:
    """A workstation whose platform context is `my-lab`, a lab host whose login shell prints `lab_host_says` first,
    and a cluster whose ingress has a CA."""
    monkeypatch.setenv("LLM_BONSAI_HOME", str(home))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "my-lab")
    sent: list[tuple[str, ...]] = []

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        sent.append(cmd)
        if cmd[0] == "ssh":
            assert stdin is not None and "PRIVATE KEY" not in stdin  # only the request leaves this machine
            return lab_host_says + answer(stdin)
        if "get-contexts" in cmd:
            # The workstation's kubeconfig, once written, has its context; kubectl's own has none (not a lab host).
            return "my-lab\n" if "--kubeconfig" in cmd else "minikube\n"
        if "jsonpath={.users[0].name}" in cmd:
            return "llm-bonsai-workstation-mac"
        if "llm-bonsai-lab-config" in cmd:  # the lab config another workstation applied
            return json.dumps({"data": {"bonsai.toml": "version = 1\n", "applied-by": "other", "applied-at": "?"}})
        return json.dumps({"data": {"tls.crt": base64.b64encode(b"PAGES CA").decode()}})  # the ingress's CA Secret

    monkeypatch.setattr("llm_bonsai.commands.workstations.run", run)
    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    return sent


def test_join_writes_a_private_kubeconfig_named_after_this_machines_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent = join_cluster(monkeypatch, tmp_path, lab_host_says="Welcome to homelab!\n")  # a chatty ~/.profile
    result = CliRunner().invoke(app, ["join", "you@192.168.1.20", "--name", "mac"], terminal_width=200)
    assert result.exit_code == 0, result.output
    assert ("ssh", "you@192.168.1.20", "sh -lc 'llm-bonsai workstations add mac'") in sent
    assert "joined as mac, through https://bonsai.lan:16443; the certificate expires 2027-11-30" in result.output
    path = tmp_path / "kubeconfig"
    assert path.stat().st_mode & 0o777 == 0o600
    config = json.loads(path.read_text())
    assert config["current-context"] == "my-lab" and config["contexts"][0]["context"]["cluster"] == "my-lab"
    cluster, user = config["clusters"][0]["cluster"], config["users"][0]["user"]
    assert cluster["tls-server-name"] == "control-plane.minikube.internal"
    key = serialization.load_pem_private_key(base64.b64decode(user["client-key-data"]), password=None)
    certificate = x509.load_pem_x509_certificate(base64.b64decode(user["client-certificate-data"]))
    assert key.public_key() == certificate.public_key()  # the key made here, for the certificate signed there
    assert (tmp_path / "ca.crt").read_text() == "PAGES CA"
    assert (tmp_path / "lab-host").read_text() == "you@192.168.1.20\n"  # what the `host` commands run through
    assert (tmp_path / "bonsai.toml").read_text() == "version = 1\n"  # a new workstation gets the shared one

    (tmp_path / "bonsai.toml").write_text("version = 1\n# this machine's own\n")
    again = CliRunner().invoke(app, ["join", "you@192.168.1.20", "--name", "mac", "--yes"])
    assert again.exit_code == 0, again.output
    assert ("ssh", "you@192.168.1.20", "sh -lc 'llm-bonsai workstations add mac --renew'") in sent  # its own name
    assert (tmp_path / "bonsai.toml").read_text() == "version = 1\n# this machine's own\n"  # never replaced
    declined = CliRunner().invoke(app, ["join", "you@192.168.1.20", "--name", "mac"], input="n\n")
    assert declined.exit_code == 1 and "Replace" in declined.output


def test_join_explains_what_the_lab_host_got_wrong(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    join_cluster(monkeypatch, tmp_path)

    def missing(*cmd: str, **kwargs: object) -> str:
        raise LabError(f"`{' '.join(cmd)}` exited with 127:\nsh: 1: llm-bonsai: not found")

    def chatty(*cmd: str, **kwargs: object) -> str:
        return "Last login: today\n"

    monkeypatch.setattr("llm_bonsai.commands.workstations.run", missing)
    result = CliRunner().invoke(app, ["join", "you@lab", "--name", "mac"])
    assert "isn't on the PATH of a login shell on you@lab" in str(result.exception)

    def refused(*cmd: str, **kwargs: object) -> str:
        raise LabError(
            f"`{' '.join(cmd)}` exited with 1:\nerror: a workstation named mac already joined, from\n10.0.0.9"
        )

    monkeypatch.setattr("llm_bonsai.commands.workstations.run", refused)
    result = CliRunner().invoke(app, ["join", "you@lab", "--name", "mac"])
    assert (
        str(result.exception) == "the lab host you@lab refused: a workstation named mac already joined, from 10.0.0.9"
    )
    monkeypatch.setattr("llm_bonsai.commands.workstations.run", chatty)
    result = CliRunner().invoke(app, ["join", "you@lab", "--name", "mac"])
    assert isinstance(result.exception, LabError)
    assert "answered something other than a certificate" in str(result.exception)
    assert not (tmp_path / "kubeconfig").exists()


def test_join_refuses_on_the_lab_host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "llm-bonsai")

    def minikube(*cmd: str, **kwargs: object) -> str:
        return "llm-bonsai\n"  # kubectl's own config has the platform's context

    monkeypatch.setattr("llm_bonsai.clients.kube.run", minikube)
    result = CliRunner().invoke(app, ["join", "you@lab", "--name", "mac"])
    assert isinstance(result.exception, LabError) and "this machine is the lab host" in str(result.exception)


def test_list_marks_expired_certificates_and_remove_revokes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster(
        binding_item("mac", "192.168.1.104"), binding_item("old", "192.168.1.9", "2025-01-01T00:00:00+00:00")
    )
    kube = lab_kube(monkeypatch, tmp_path, cluster)
    found = workstations.joined(kube)
    assert [workstation.name for workstation in found] == ["mac", "old"]
    now = datetime(2026, 12, 1, tzinfo=UTC)
    assert [workstation.expired(now) for workstation in found] == [False, True]
    selector = "app.kubernetes.io/part-of=llm-bonsai,app.kubernetes.io/component=workstation"
    assert ("get", "clusterrolebindings", "-l", selector, "-o", "json") in cluster.kubectl()

    deleted = {"llm-bonsai-workstation-mac"}

    def run(*cmd: str, **kwargs: object) -> str:
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        name = cmd[cmd.index("clusterrolebinding") + 1]
        return f'clusterrolebinding.rbac.authorization.k8s.io "{name}" deleted\n' if name in deleted else ""

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    assert workstations.remove(kube, "mac") and not workstations.remove(kube, "gone")
    with pytest.raises(LabError, match="can't name a workstation"):
        workstations.remove(kube, "../all")


def test_this_workstation_is_none_on_the_lab_host(tmp_path: Path) -> None:
    assert workstations.this_workstation(Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))) is None


def test_a_revoked_workstation_is_told_so_and_how_to_come_back() -> None:
    forbidden = 'Error from server (Forbidden): nodes is forbidden: User "llm-bonsai:workstation:mac" cannot list'
    error = revoked(forbidden)
    assert error is not None and "revoked with `llm-bonsai workstations remove`" in str(error)
    assert revoked('nodes is forbidden: User "someone-else" cannot list') is None


def test_removing_a_workstation_that_never_joined_asks_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "llm-bonsai")

    def run(*cmd: str, **kwargs: object) -> str:
        assert "delete" not in cmd
        return "llm-bonsai\n" if "get-contexts" in cmd else json.dumps({"items": []})

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    result = CliRunner().invoke(app, ["workstations", "remove", "nope"])
    assert "no workstation named nope" in str(result.exception) and "Revoke" not in result.output
