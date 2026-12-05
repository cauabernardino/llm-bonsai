"""What `debug bundle` gathers, and what it keeps out."""

import json
import stat
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from llm_bonsai import cli
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core import debug
from llm_bonsai.errors import LabError

LITELLM_POD = {
    "kind": "Pod",
    "metadata": {
        "name": "litellm-1",
        "namespace": "gateway",
        "annotations": {
            debug.LAST_APPLIED: '{"env": [{"value": "sk-master"}]}',
            "checksum/config": "8f3a",
            "llm-bonsai/provider-keys": "c0ffee",
            "keep": "me",
        },
        "managedFields": [{"manager": "helm"}],
    },
    "spec": {
        "initContainers": [{"name": "migrate"}],
        "containers": [
            {
                "name": "litellm",
                "env": [
                    {"name": "LITELLM_MASTER_KEY", "value": "sk-master"},
                    {"name": "DATABASE_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "litellm-db", "key": "pw"}}},
                ],
            }
        ],
    },
    "status": {"containerStatuses": [{"name": "litellm", "restartCount": 2}]},
}


def test_env_values_and_kubectls_copy_of_the_object_are_left_out() -> None:
    found = json.dumps(debug.redact({"items": [LITELLM_POD]}))
    assert "sk-master" not in found and debug.REDACTED in found
    assert "litellm-db" in found  # a Secret's name says where from, not what
    assert '"keep": "me"' in found and "managedFields" not in found
    assert "checksum/config" not in found and "c0ffee" not in found


def test_each_container_with_its_restarts_init_ones_first() -> None:
    assert debug.containers(LITELLM_POD) == [("migrate", 0), ("litellm", 2)]


class FakeKube(Kube):
    """The gateway namespace holds one pod; every other read fails, as on a broken platform."""

    def __init__(self) -> None:
        super().__init__(LabLocation(home=Path("/nonexistent"), kube_context="lab-ctx"))
        self.calls: list[tuple[str, ...]] = []

    def require_context(self) -> None:
        pass

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        self.calls.append(args)
        if namespace == "gateway" and args[:2] == ("get", debug.KINDS):
            return json.dumps({"items": [LITELLM_POD]})
        if namespace == "gateway" and args[0] == "logs":
            if args[3] == "migrate":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")  # not every log is UTF-8
            return f"{args[3]} log{' (previous)' if '--previous' in args else ''}\n"
        raise LabError(f"`kubectl {' '.join(args)}` exited with 1:\nno answer")

    def helm(self, *args: str, capture: bool = True, stdin: str | None = None) -> str:
        raise LabError("helm: cluster unreachable")


def test_a_bundle_holds_what_it_could_read_and_lists_the_rest(tmp_path: Path) -> None:
    kube = FakeKube()
    found = debug.gather(kube)
    assert found.files["gateway/logs/litellm-1/litellm.log"] == b"litellm log\n"
    assert found.files["gateway/logs/litellm-1/litellm.previous.log"] == b"litellm log (previous)\n"
    assert "gateway/logs/litellm-1/migrate.previous.log" not in found.files  # it never restarted
    assert "sk-master" not in found.files["gateway/objects.json"].decode()
    assert any(error.startswith("helm.json: helm: cluster unreachable") for error in found.errors)
    assert any(error.startswith("gateway/logs/litellm-1/migrate.log: 'utf-8' codec") for error in found.errors)
    assert not any("secret" in call or "secrets" in call for call in kube.calls)
    configmaps = {call[2] for call in kube.calls if "configmap" in call}
    assert configmaps <= {"llm-bonsai-applied", "llm-bonsai-lab-config", "llm-bonsai-host"}  # its own only

    path = tmp_path / "bundle.tgz"
    debug.write(found, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with tarfile.open(path) as tar:
        names = tar.getnames()
        assert all(name.startswith("bundle/") for name in names)
        assert "bundle/errors.txt" in names and "bundle/README.txt" in names
    with pytest.raises(LabError, match="can't write"):
        debug.write(found, path)  # never over a file already there
    with pytest.raises(LabError, match="can't write"):
        debug.write(found, tmp_path / "missing" / "bundle.tgz")


def test_an_unexpected_error_ends_with_the_traceback_and_how_to_report_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise KeyError("oops")

    printed: list[str] = []

    def excepthook(kind: type[BaseException], error: BaseException, traceback: object) -> None:
        printed.append(f"traceback of {kind.__name__}")
        print(printed[-1], file=sys.stderr)

    monkeypatch.setattr(cli, "app", broken)
    monkeypatch.setattr(sys, "excepthook", excepthook)  # typer installs its own only when its app runs
    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 1 and printed == ["traceback of KeyError"]
    err = capsys.readouterr().err
    assert err.index("traceback of KeyError") < err.index("debug bundle")
    assert cli.ISSUES in err.replace("\n", "")
