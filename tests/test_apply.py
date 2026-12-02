import contextlib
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
    # Once the platform is published, Langfuse's URL is the ingress's: the local port no longer matters.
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
    """Keeps the platform's own ConfigMaps as the API server would, and answers the rest of what the steps ask."""

    OWN = (applied.CONFIGMAP, applied.CONFIG_CONFIGMAP)

    def __init__(self, gateway_running: bool = True) -> None:
        self.maps: dict[str, dict[str, str]] = {}
        self.gateway_running = gateway_running
        self.calls: list[tuple[str, ...]] = []

    @property
    def record(self) -> dict[str, str] | None:
        return self.maps.get(applied.CONFIGMAP)

    @record.setter
    def record(self, data: dict[str, str]) -> None:
        self.maps[applied.CONFIGMAP] = data

    def run(self, *cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        self.calls.append(cmd)
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "create" in cmd and stdin:
            created = json.loads(stdin)
            name = created["metadata"]["name"]
            if name in self.maps:
                raise LabError(f'Error from server (AlreadyExists): configmaps "{name}" already exists')
            self.maps[name] = dict(created["data"])
            return ""
        own = next((name for name in self.OWN if name in cmd), None)
        if own is not None:
            return self.configmap_call(own, cmd, stdin)
        if host_config.FACTS_CONFIGMAP in cmd:  # the lab host's record: local exposure
            return json.dumps(host_config.facts_configmap(HostSettings()))
        if "configmap" in cmd or "ingress" in cmd:
            return ""
        if "secret" in cmd:  # the gateway's step checks its UI login's Secret exists
            return "secret/litellm-ui\n"
        if "pods" in cmd:
            return "pod/litellm-0\n" if self.gateway_running else ""
        if "get" in cmd:
            return '{"items": []}'
        return ""

    def configmap_call(self, name: str, cmd: tuple[str, ...], stdin: str | None) -> str:
        found = self.maps.get(name)
        if "patch" in cmd:
            if found is None:
                raise LabError(f'Error from server (NotFound): configmaps "{name}" not found')
            for key, value in json.loads(stdin or "{}")["data"].items():
                if value is None:
                    found.pop(key, None)
                else:
                    found[key] = value
        elif "delete" in cmd:
            self.maps.pop(name, None)
        elif found is not None:
            return json.dumps({"data": found})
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
            cluster.maps[applied.CONFIGMAP] = {"teams": "[]"}  # another machine created it between our two calls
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
    assert "Applied the platform runs this lab config" in shown.output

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


MAC_CONFIG = f"version = 1\n# the search team, for the RAG experiments\n{TEAM}"


def shared_by_the_mac(cluster: FakeCluster, text: str = MAC_CONFIG) -> None:
    cluster.maps[applied.CONFIG_CONFIGMAP] = {
        "bonsai.toml": text,
        "applied-by": "machine",
        "applied-at": "2026-12-01T00:20:00+00:00",
    }


def test_comments_and_layout_dont_make_a_lab_config_differ(tmp_path: Path) -> None:
    shared = applied.SharedConfig(MAC_CONFIG, "machine", "2026-12-01T00:20:00+00:00")
    assert apply.same_config(config_from(tmp_path, f"\n\n{TEAM}"), shared)
    assert not apply.same_config(LabConfig(), shared)
    assert apply.same_config(LabConfig(), applied.SharedConfig("", "the lab host", "?"))  # the defaults


def test_a_step_asks_before_applying_a_lab_config_other_than_the_shared_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    shared_by_the_mac(cluster)
    cli_lab(monkeypatch, tmp_path, cluster)  # this machine has no bonsai.toml: the defaults
    declined = CliRunner().invoke(app, ["setup", "ollama"], input="n\n", terminal_width=200)
    assert declined.exit_code == 1
    assert "differs from the one machine applied on 2026-12-01 (`llm-bonsai config pull` takes theirs;" in (
        declined.output
    )
    assert not any("helm" in call for call in cluster.calls)

    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "this file differs from the one machine applied on 2026-12-01: `llm-bonsai config pull`" in shown.output


def test_applying_shares_this_lab_config_and_says_who(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = dict(apply.wanted(lab_config.parse(MAC_CONFIG, tmp_path), LOCAL))
    cli_lab(monkeypatch, tmp_path, cluster)
    (tmp_path / "bonsai.toml").write_text(MAC_CONFIG)
    result = CliRunner().invoke(app, ["apply"], terminal_width=200)
    assert result.exit_code == 0 and "up to date" in result.output
    shared = cluster.maps[applied.CONFIG_CONFIGMAP]
    assert shared["bonsai.toml"] == MAC_CONFIG and shared["applied-by"] == "the lab host"  # no kubeconfig here
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "Shared this file is the one the lab host applied on" in shown.output


def test_pull_takes_the_shared_lab_config_and_keeps_this_ones(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cli_lab(monkeypatch, tmp_path, cluster)
    nothing = CliRunner().invoke(app, ["config", "pull"])
    assert "no lab config is shared yet" in str(nothing.exception)

    shared_by_the_mac(cluster)
    (tmp_path / "bonsai.toml").write_text("version = 1\n")
    pulled = CliRunner().invoke(app, ["config", "pull", "--yes"], terminal_width=200)
    assert pulled.exit_code == 0, pulled.output
    assert (tmp_path / "bonsai.toml").read_text() == MAC_CONFIG  # comments and all
    assert (tmp_path / "bonsai.toml.before-pull").read_text() == "version = 1\n"
    again = CliRunner().invoke(app, ["config", "pull"], terminal_width=200)
    assert "is already the lab config machine applied" in again.output

    shared_by_the_mac(cluster, "version = 1\n[[models]]\n")  # one this llm-bonsai can't read: nothing changes
    broken = CliRunner().invoke(app, ["config", "pull", "--yes"])
    assert isinstance(broken.exception, LabError) and (tmp_path / "bonsai.toml").read_text() == MAC_CONFIG


def nothing(*args: object, **kwargs: object) -> None:
    return None


def matches(*args: object, **kwargs: object) -> bool:
    return True


def no_admin(self: object) -> contextlib.nullcontext[None]:
    return contextlib.nullcontext(None)


def admin_kubeconfig(*cmd: str, **kwargs: object) -> str:
    return "lab-ctx\n" if "get-contexts" in cmd else "lab-ctx"  # its user: minikube's admin, named after the context


def test_apply_yes_and_dry_run_never_ask(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    shared_by_the_mac(cluster)
    cli_lab(monkeypatch, tmp_path, cluster)  # the defaults here: teams differ from the Mac's, so a step would run
    dry = CliRunner().invoke(app, ["apply", "--dry-run"], terminal_width=200)
    assert dry.exit_code == 0 and "Apply this machine's" not in dry.output
    monkeypatch.setattr(infra.Installer, "install_ollama", nothing)
    monkeypatch.setattr(infra.Installer, "install_langfuse", nothing)
    monkeypatch.setattr(infra.Installer, "install_litellm", nothing)
    monkeypatch.setattr(infra.Installer, "install_ingress", nothing)
    monkeypatch.setattr("llm_bonsai.commands.apply.teams.ensure_teams", matches)
    monkeypatch.setattr("llm_bonsai.clients.gateway.Gateway.admin", no_admin)
    monkeypatch.setattr("llm_bonsai.clients.gateway.Gateway.after_redeploy", nothing)
    applied_anyway = CliRunner().invoke(app, ["apply", "--yes"], terminal_width=200)
    assert applied_anyway.exit_code == 0, applied_anyway.output
    assert cluster.maps[applied.CONFIG_CONFIGMAP]["applied-by"] == "the lab host"  # now this machine's is shared


def test_the_machine_that_applied_it_isnt_asked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    shared_by_the_mac(cluster)
    cluster.maps[applied.CONFIG_CONFIGMAP]["applied-by"] = "the lab host"  # this machine, editing its own file
    cli_lab(monkeypatch, tmp_path, cluster)
    monkeypatch.setattr(infra.Installer, "install_ollama", nothing)
    assert CliRunner().invoke(app, ["setup", "ollama"]).exit_code == 0


def test_a_machine_on_an_exported_admin_kubeconfig_is_named_by_its_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "kubeconfig").write_text("{}")  # minikube's admin user, not a workstation's
    monkeypatch.setattr("llm_bonsai.core.apply.socket.gethostname", lambda: "old-laptop")
    monkeypatch.setattr("llm_bonsai.clients.kube.run", admin_kubeconfig)
    kube = Kube(LabLocation(home=tmp_path, kube_context="lab-ctx"))
    assert apply.this_machine(kube) == "old-laptop (admin kubeconfig)"


def test_a_shared_config_from_a_newer_llm_bonsai_differs_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    newer = applied.SharedConfig(f"version = {lab_config.VERSION + 1}\n", "machine", "2026-12-01T00:20:00+00:00")
    assert not apply.same_config(LabConfig(), newer) and apply.shared_config(newer.text) is None
    cluster = FakeCluster()
    shared_by_the_mac(cluster, newer.text)
    cli_lab(monkeypatch, tmp_path, cluster)
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert shown.exit_code == 0 and "written by a newer llm-bonsai: upgrade to read it" in shown.output
    asked = CliRunner().invoke(app, ["setup", "ollama"], input="n\n", terminal_width=200)
    assert "applied on 2026-12-01, with a newer llm-bonsai" in asked.output


def test_what_is_shared_is_the_text_read_before_the_steps_ran(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    kube = kube_on(monkeypatch, tmp_path, cluster)
    (tmp_path / "bonsai.toml").write_text(MAC_CONFIG)
    config = lab_config.load(tmp_path)
    (tmp_path / "bonsai.toml").write_text("version = 1\n# edited while setup all ran\n")
    apply.share(kube, config)
    assert cluster.maps[applied.CONFIG_CONFIGMAP]["bonsai.toml"] == MAC_CONFIG
