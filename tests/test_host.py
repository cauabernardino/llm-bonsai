"""The `host` commands from a workstation: over SSH to the lab host, with one llm-bonsai version on both."""

import shlex
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from llm_bonsai import __version__
from llm_bonsai.cli import app
from llm_bonsai.clients.lab import Lab
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core import remote
from llm_bonsai.errors import LabError

TARGET = "you@192.168.1.20"
PREPARED = """Welcome to homelab!
@@ docker
29.10.0
@@ kubectl
{"clientVersion": {"gitVersion": "v1.37.3"}}
@@ helm
v4.3.2+g8346aaa
@@ minikube
minikube version: v1.39.0
@@ uv
uv 0.13.7
@@ address
192.168.1.5 50123 192.168.1.20 22
"""
UNPREPARED = """@@ docker
permission denied while trying to connect to the docker API at unix:///var/run/docker.sock
@@ failed
@@ kubectl
{"clientVersion": {"gitVersion": "v1.37.3"}}
@@ helm
v3.19.0+g3d8990f
@@ minikube
sh: 1: minikube: not found
@@ failed
@@ uv
sh: 1: uv: not found
@@ failed
@@ address

"""


def remote_command(cmd: tuple[str, ...] | list[str]) -> str:
    """What runs on the lab host, out of `ssh [-t] target "sh -lc '…'"`."""
    assert cmd[0] == "ssh" and TARGET in cmd
    return shlex.split(cmd[-1])[2]


class FakeLabHost:
    def __init__(self, version: str | None = __version__, survey: str = PREPARED, host_toml: bool = False) -> None:
        self.version = version
        self.survey = survey
        self.host_toml = host_toml
        self.ran: list[str] = []
        self.exit_codes: dict[str, int] = {}

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        command = remote_command(cmd)
        self.ran.append(command)
        if command == "llm-bonsai --version":
            if self.version is None:
                raise LabError(f"`{shlex.join(cmd)}` exited with 127:\nsh: 1: llm-bonsai: not found")
            return f"Welcome to homelab!\n{self.version}\n"
        if command.startswith("echo '@@ docker'"):
            return self.survey + ("@@ host.toml\nexists\n" if self.host_toml else "@@ host.toml\n")
        if "config init --host" in command:
            assert not self.host_toml, "host add never writes over a host.toml"
            self.host_toml = True
            return "wrote host.toml\n"
        raise AssertionError(f"unexpected on the lab host: {command}")

    def subprocess_run(self, cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        command = remote_command(cmd)
        self.ran.append(("tty: " if "-t" in cmd else "") + command)
        if command.startswith("uv tool install"):
            self.version = __version__
        return subprocess.CompletedProcess(cmd, self.exit_codes.get(command, 0))


@pytest.fixture
def workstation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A lab home that joined a lab host and recorded its SSH target."""
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    (tmp_path / "kubeconfig").write_text("{}")
    remote.remember(LabLocation(home=tmp_path, kube_context="llm-bonsai"), TARGET)
    return tmp_path


def nowhere(lab: Lab) -> bool:
    return False


def as_mac(kube: object) -> str:
    return "mac"


def reach(monkeypatch: pytest.MonkeyPatch, host: FakeLabHost) -> None:
    monkeypatch.setattr("llm_bonsai.clients.shell.run", host.run)
    monkeypatch.setattr("llm_bonsai.core.remote.subprocess", SimpleNamespace(run=host.subprocess_run))
    monkeypatch.setattr("llm_bonsai.commands.host.runs_the_lab", nowhere)  # kubectl here has no platform


def test_the_command_survives_the_lab_hosts_login_shell() -> None:
    """The argv's last word is parsed twice there: by the login shell ssh starts, then by `sh -lc`."""
    command = shlex.join(["printf", "%s|", "a b", "it's", "$HOME"])
    said = subprocess.run(["sh", "-c", remote.argv(TARGET, command)[-1]], capture_output=True, text=True, check=True)
    assert said.stdout.endswith("a b|it's|$HOME|")


def test_an_ssh_target_is_never_an_option() -> None:
    for target in ("-oProxyCommand=touch /tmp/x", "you@host extra", ""):
        with pytest.raises(LabError, match="isn't an SSH target"):
            remote.argv(target, "true")


def test_a_lab_host_ssh_cant_reach_says_so(monkeypatch: pytest.MonkeyPatch, workstation: Path) -> None:
    def unreachable(*cmd: str, **kwargs: object) -> str:
        raise LabError(f"`{shlex.join(cmd)}` exited with 255:\nssh: connect to host 192.168.1.20 port 22: timed out")

    monkeypatch.setattr("llm_bonsai.clients.shell.run", unreachable)
    refused = CliRunner().invoke(app, ["host", "check"])
    assert str(refused.exception) == (
        f"ssh couldn't reach {TARGET}: check that `ssh {TARGET} true` logs in without a password"
    )


def test_a_survey_ignores_a_chatty_profile_and_finds_the_address() -> None:
    found = remote.parse_survey(PREPARED)
    assert found.address == "192.168.1.20" and found.failed == frozenset()
    assert remote.missing_steps(found) == []
    assert remote.default_domain(found.address) == "192-168-1-20.sslip.io"


def test_an_unprepared_lab_host_is_told_each_step_it_lacks() -> None:
    found = remote.parse_survey(UNPREPARED)
    assert found.address is None
    assert remote.missing_steps(found) == [
        "Docker without sudo: add yourself to the docker group, then log in again",
        "helm ≥ 4.0: found 3.19",
        "minikube ≥ 1.39: not installed",
        "uv: not installed",
    ]
    with pytest.raises(LabError, match="--domain"):
        remote.default_domain(found.address)
    for address in ("fe80::1", "127.0.0.1", "169.254.1.2"):
        with pytest.raises(LabError, match="--domain"):
            remote.default_domain(address)


def test_host_commands_run_on_the_lab_host_and_keep_its_exit_code(
    monkeypatch: pytest.MonkeyPatch, workstation: Path
) -> None:
    host = FakeLabHost()
    reach(monkeypatch, host)
    assert CliRunner().invoke(app, ["host", "check"]).exit_code == 0
    assert host.ran == ["llm-bonsai --version", "llm-bonsai host check"]
    host.exit_codes["llm-bonsai -v host up"] = 1
    failed = CliRunner().invoke(app, ["-v", "host", "up"])
    assert failed.exit_code == 1 and host.ran[-1] == "llm-bonsai -v host up"


def test_host_down_asks_here_naming_the_lab_host(monkeypatch: pytest.MonkeyPatch, workstation: Path) -> None:
    host = FakeLabHost()
    reach(monkeypatch, host)
    declined = CliRunner().invoke(app, ["host", "down"], input="n\n")
    assert declined.exit_code == 1 and f"cluster on {TARGET}" in declined.output
    assert host.ran == ["llm-bonsai --version"]  # checked before asking
    assert CliRunner().invoke(app, ["host", "down"], input="y\n").exit_code == 0
    assert host.ran[-1] == "llm-bonsai host down --yes"


@pytest.mark.parametrize(
    ("version", "advice"),
    [(None, f"`llm-bonsai host add {TARGET}`"), ("0.0.1", "`llm-bonsai host upgrade`"), ("99.0.0", "uv tool upgrade")],
)
def test_two_versions_of_the_cli_never_drive_one_lab_host(
    monkeypatch: pytest.MonkeyPatch, workstation: Path, version: str | None, advice: str
) -> None:
    host = FakeLabHost(version=version)
    reach(monkeypatch, host)
    refused = CliRunner().invoke(app, ["host", "up"])
    assert isinstance(refused.exception, LabError) and advice in str(refused.exception)
    assert host.ran == ["llm-bonsai --version"]


def test_host_upgrade_moves_the_lab_host_to_this_version(monkeypatch: pytest.MonkeyPatch, workstation: Path) -> None:
    host = FakeLabHost(version="0.0.1")
    reach(monkeypatch, host)
    upgraded = CliRunner().invoke(app, ["host", "upgrade"])
    assert upgraded.exit_code == 0, upgraded.output
    assert f"uv tool install llm-bonsai=={__version__}" in host.ran
    again = CliRunner().invoke(app, ["host", "upgrade"])
    assert f"already runs llm-bonsai {__version__}" in again.output


def test_host_config_opens_the_file_on_the_lab_host(monkeypatch: pytest.MonkeyPatch, workstation: Path) -> None:
    host = FakeLabHost()
    reach(monkeypatch, host)
    monkeypatch.setattr("llm_bonsai.commands.host.interactive", lambda: True)
    assert CliRunner().invoke(app, ["host", "config"]).exit_code == 0
    assert host.ran[-1] == "tty: llm-bonsai host config"  # a terminal there, for its editor


def test_on_the_lab_host_host_config_prints_it_when_not_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    missing = CliRunner().invoke(app, ["host", "config"])
    assert "config init --host" in str(missing.exception)
    assert CliRunner().invoke(app, ["config", "init", "--host", "--domain", "bonsai.lan"]).exit_code == 0
    shown = CliRunner().invoke(app, ["host", "config"])
    assert tomllib.loads(shown.output)["publish"] == {"domain": "bonsai.lan", "https": 8443, "kubernetes": 16443}
    refused = CliRunner().invoke(app, ["config", "init", "--domain", "bonsai.lan"])
    assert "use it with --host" in str(refused.exception)


def test_host_add_refuses_an_unprepared_machine_and_touches_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    host = FakeLabHost(version=None, survey=UNPREPARED)
    reach(monkeypatch, host)
    refused = CliRunner().invoke(app, ["host", "add", TARGET])
    assert isinstance(refused.exception, LabError)
    assert remote.PREPARE in str(refused.exception) and "helm ≥ 4.0: found 3.19" in str(refused.exception)
    assert len(host.ran) == 1 and not (tmp_path / "lab-host").exists()


def test_host_add_installs_configures_starts_and_joins_then_changes_only_whats_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    host = FakeLabHost(version=None)
    reach(monkeypatch, host)
    joined: list[tuple[str, str | None]] = []

    def join(lab: Lab, target: str, name: str | None, yes: bool) -> None:
        """What `join` leaves in the lab home: the kubeconfig, then the SSH target."""
        joined.append((target, name))
        (tmp_path / "kubeconfig").write_text("{}")
        remote.remember(lab.location, target)

    monkeypatch.setattr("llm_bonsai.commands.host.join_lab_host", join)
    monkeypatch.setattr("llm_bonsai.core.workstations.this_workstation", as_mac)
    added = CliRunner().invoke(app, ["host", "add", TARGET, "--name", "mac"], terminal_width=200)
    assert added.exit_code == 0, added.output
    on_host = [command for command in host.ran if command != "llm-bonsai --version"]
    assert on_host == [
        on_host[0],  # the survey
        f"uv tool install llm-bonsai=={__version__}",
        "llm-bonsai config init --host --domain 192-168-1-20.sslip.io",
        "llm-bonsai host check",
        "llm-bonsai host up",
    ]
    assert joined == [(TARGET, "mac")] and (tmp_path / "lab-host").read_text() == f"{TARGET}\n"

    host.ran.clear()
    again = CliRunner().invoke(app, ["host", "add", TARGET, "--name", "mac", "--domain", "bonsai.lan"])
    assert again.exit_code == 0, again.output
    assert not any(command.startswith(("uv tool install", "llm-bonsai config")) for command in host.ran)
    assert "kept as it is; --domain bonsai.lan isn't applied" in again.output
    assert f"joined {TARGET} already, as mac" in again.output and len(joined) == 1


def test_host_add_asks_before_replacing_another_lab_hosts_kubeconfig(
    monkeypatch: pytest.MonkeyPatch, workstation: Path
) -> None:
    host = FakeLabHost()
    reach(monkeypatch, host)
    declined = CliRunner().invoke(app, ["host", "add", "you@other-host"], input="n\n")
    assert declined.exit_code == 1 and "Replace" in declined.output
    assert host.ran == [] and (workstation / "lab-host").read_text() == f"{TARGET}\n"  # nothing touched
