import json
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from llm_bonsai.cli import app
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config import host_config, lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import HostSettings, Publish
from llm_bonsai.config.lab_config import LabConfig, Ports
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core import apply
from llm_bonsai.core.install import applied, infra, ingress
from llm_bonsai.errors import LabError

LOCAL = None  # what a lab host publishes with local exposure: nothing
LAN = Publish(domain="bonsai.lan")
TEAM = '[[teams]]\nalias = "search"\nmodels = ["chat-small"]\nrpm_limit = 60\n'


def config_from(tmp_path: Path, text: str) -> LabConfig:
    (tmp_path / "bonsai.toml").write_text(f"version = 1\n{text}")
    return lab_config.load(tmp_path)


def steps(changes: list[apply.Change]) -> list[str]:
    return [change.step for change in changes]


def test_only_the_steps_whose_inputs_changed_are_planned(tmp_path: Path) -> None:
    before = apply.wanted(LabConfig(), LOCAL)
    assert apply.plan(before, before) == []
    memory = config_from(tmp_path, '[ollama]\nmemory_limit = "3Gi"\n')
    assert steps(apply.plan(apply.wanted(memory, LOCAL), before)) == ["ollama"]
    new_default_chat = config_from(
        tmp_path,
        '[[models]]\nname = "chat"\nollama = "llama3.2:1b"\nkind = "chat"\n'
        '[[models]]\nname = "embed"\nollama = "nomic-embed-text"\nkind = "embed"\n',
    )
    # The probe teams follow the default chat group, so their models change too.
    assert steps(apply.plan(apply.wanted(new_default_chat, LOCAL), before)) == ["ollama", "litellm", "teams"]
    assert steps(apply.plan(apply.wanted(config_from(tmp_path, TEAM), LOCAL), before)) == ["teams"]
    port = LabConfig(ports=Ports(langfuse=3100))
    assert steps(apply.plan(apply.wanted(port, LOCAL), before)) == ["langfuse"]  # its login URL
    assert steps(apply.plan(apply.wanted(LabConfig(ports=Ports(gateway=4100)), LOCAL), before)) == []  # `ui` only


def test_a_new_domain_on_the_lab_host_reruns_langfuse_and_the_ingress() -> None:
    before = apply.wanted(LabConfig(), LAN)
    moved = apply.wanted(LabConfig(), Publish(domain="other.lan"))
    assert steps(apply.plan(moved, before)) == ["langfuse", "ingress"]
    # Once the lab is published, Langfuse's URL is the ingress's: the local port no longer matters.
    assert apply.plan(apply.wanted(LabConfig(ports=Ports(langfuse=3100)), LAN), before) == []


def test_a_new_chart_version_counts_as_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    before = apply.wanted(LabConfig(), LAN)
    monkeypatch.setattr(apply, "OLLAMA", infra.OLLAMA.model_copy(update={"version": "99.0.0"}))
    assert steps(apply.plan(apply.wanted(LabConfig(), LAN), before)) == ["ollama"]
    traefik = ingress.TRAEFIK.model_copy(update={"version": "99.0.0"})
    monkeypatch.setattr(ingress, "TRAEFIK", traefik)
    assert steps(apply.plan(apply.wanted(LabConfig(), LAN), before)) == ["ollama", "ingress"]


def test_a_step_without_a_record_says_so() -> None:
    wanted = apply.wanted(LabConfig(), LOCAL)
    recorded = {step: value for step, value in wanted.items() if step != "teams"}
    (change,) = apply.plan(wanted, recorded)
    assert change == apply.Change("teams", recorded=False)
    assert change.describe() == "teams (the teams and members, their models and limits; no record of an earlier run)"


class FakeCluster:
    """Keeps the record ConfigMap as the API server would, and answers the rest of what the steps ask."""

    def __init__(self, gateway_running: bool = True) -> None:
        self.record: dict[str, str] | None = None
        self.gateway_running = gateway_running
        self.calls: list[tuple[str, ...]] = []

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        self.calls.append(cmd)
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "create" in cmd and stdin and applied.CONFIGMAP in stdin:
            if self.record is not None:
                raise LabError('Error from server (AlreadyExists): configmaps "llm-bonsai-applied" already exists')
            self.record = dict(json.loads(stdin)["data"])
            return ""
        if applied.CONFIGMAP in cmd:
            return self.record_call(cmd, stdin)
        if host_config.FACTS_CONFIGMAP in cmd:  # the lab host's record: local exposure
            return json.dumps(host_config.facts_configmap(HostSettings()))
        if "configmap" in cmd or "ingress" in cmd:
            return ""
        if "pods" in cmd:
            return "pod/litellm-0\n" if self.gateway_running else ""
        if "get" in cmd:
            return '{"items": []}'
        return ""

    def record_call(self, cmd: tuple[str, ...], stdin: str | None) -> str:
        if "patch" in cmd:
            if self.record is None:
                raise LabError('Error from server (NotFound): configmaps "llm-bonsai-applied" not found')
            for key, value in json.loads(stdin or "{}")["data"].items():
                if value is None:
                    self.record.pop(key, None)
                else:
                    self.record[key] = value
        elif "delete" in cmd:
            self.record = None
        elif self.record is not None:
            return json.dumps({"data": self.record})
        return ""


def kube_on(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster) -> Kube:
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    monkeypatch.setattr(infra, "run", cluster.run)
    return Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))


def test_each_step_records_what_it_applied_and_an_override_drops_the_gateways(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    kube = kube_on(monkeypatch, tmp_path, cluster)
    installer = infra.Installer(kube, credentials=None)  # type: ignore[arg-type]  # these steps don't read them
    installer.install_ollama(LabConfig())  # the first write creates the ConfigMap
    installer.install_litellm(LabConfig())
    installer.install_langfuse(Access())
    installer.install_ingress(Access())
    wanted = apply.wanted(LabConfig(), LOCAL)
    assert cluster.record == {step: wanted[step] for step in ("ollama", "litellm", "langfuse", "ingress")}

    installer.install_litellm(LabConfig(), ["gateway.replicaCount=2"])  # a probe's one-off override
    assert cluster.record is not None and "litellm" not in cluster.record  # so `apply` puts it back
    apply.record_teams(kube, LabConfig(), matches=True)
    assert steps(apply.plan(wanted, applied.recorded(kube))) == ["litellm"]
    apply.record_teams(kube, LabConfig(), matches=False)  # the gateway kept a team the file dropped
    assert steps(apply.plan(wanted, applied.recorded(kube))) == ["litellm", "teams"]

    applied.forget(kube)  # what `teardown` does first
    assert applied.recorded(kube) == {}


def test_two_first_writes_at_once_merge_rather_than_replace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    kube = kube_on(monkeypatch, tmp_path, cluster)
    real_run = cluster.run

    def other_machine_first(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        if "create" in cmd and cluster.record is None:
            cluster.record = {"teams": "[]"}  # another machine created it between our patch and our create
        return real_run(*cmd, stdin=stdin, **kwargs)

    monkeypatch.setattr("llm_bonsai.clients.kube.run", other_machine_first)
    applied.record(kube, "ollama", {"x": 1})
    assert cluster.record == {"teams": "[]", "ollama": '{"x":1}'}


def cli_lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    monkeypatch.setattr(infra, "run", cluster.run)


def test_apply_plans_and_stops_on_a_dry_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = dict(apply.wanted(LabConfig(), LOCAL))
    cli_lab(monkeypatch, tmp_path, cluster)
    up_to_date = CliRunner().invoke(app, ["apply"], terminal_width=200)
    assert up_to_date.exit_code == 0 and "up to date" in up_to_date.output
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "Applied the lab runs this lab config" in shown.output

    (tmp_path / "bonsai.toml").write_text(f"version = 1\n{TEAM}")
    planned = CliRunner().invoke(app, ["apply", "--dry-run"], terminal_width=200)
    assert planned.exit_code == 0, planned.output
    assert "• teams (the teams and members, their models and limits)" in planned.output
    assert not any("helm" in call for call in cluster.calls)
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "Not applied to teams yet: `llm-bonsai apply` runs what changed" in shown.output


def test_apply_runs_the_changed_steps_in_order_and_stops_at_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    cli_lab(monkeypatch, tmp_path, cluster)
    ran: list[str] = []

    def step(name: str, fails: bool = False) -> Callable[..., None]:
        def run(self: infra.Installer, *args: object) -> None:
            ran.append(name)
            if fails:
                raise LabError(f"{name} failed")

        return run

    for name in ("ollama", "langfuse", "ingress"):
        monkeypatch.setattr(infra.Installer, f"install_{name}", step(name))
    monkeypatch.setattr(infra.Installer, "install_litellm", step("litellm", fails=True))
    result = CliRunner().invoke(app, ["apply"], terminal_width=200)
    assert ran == ["ollama", "langfuse", "litellm"]  # in setup all's order, and nothing after the failure
    assert isinstance(result.exception, LabError) and "litellm failed" in str(result.exception)


def test_apply_needs_a_lab_to_bring_up_to_date(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cli_lab(monkeypatch, tmp_path, FakeCluster(gateway_running=False))
    result = CliRunner().invoke(app, ["apply"])
    assert result.exit_code == 1 and "`llm-bonsai setup all` installs it" in str(result.exception)
