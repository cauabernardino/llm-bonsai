import contextlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest
import typer
from fakes import credentials as held
from typer.testing import CliRunner

from llm_bonsai import __version__
from llm_bonsai.cli import app
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.lab import Lab
from llm_bonsai.clients.ollama import Ollama
from llm_bonsai.commands.apply import warm_up
from llm_bonsai.config import host_config, lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Gpus, HostSettings, Publish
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


def wanted(config: LabConfig, publish: Publish | None, gpus: Gpus = "none") -> dict[str, str | None]:
    return apply.wanted(config, publish, gpus, held())


def as_recorded(found: dict[str, str | None]) -> dict[str, str]:
    """What the cluster records after every step ran: a step that's off has no record."""
    return {step: value for step, value in found.items() if value is not None}


def test_only_the_steps_whose_inputs_changed_are_planned(tmp_path: Path) -> None:
    before = wanted(LabConfig(), LOCAL)
    assert apply.plan(before, as_recorded(before)) == []
    memory = config_from(tmp_path, '[ollama]\nmemory_limit = "3Gi"\n')
    assert steps(apply.plan(wanted(memory, LOCAL), as_recorded(before))) == ["ollama"]
    new_default_chat = config_from(
        tmp_path,
        '[[models]]\nname = "chat"\nollama = "llama3.2:1b"\nkind = "chat"\n'
        '[[models]]\nname = "embed"\nollama = "nomic-embed-text"\nkind = "embed"\n',
    )
    # The probe teams follow the default chat group, so their models change too.
    assert steps(apply.plan(wanted(new_default_chat, LOCAL), as_recorded(before))) == ["ollama", "litellm", "teams"]
    assert steps(apply.plan(wanted(config_from(tmp_path, TEAM), LOCAL), as_recorded(before))) == ["teams"]
    port = LabConfig(ports=Ports(langfuse=3100))
    assert steps(apply.plan(wanted(port, LOCAL), as_recorded(before))) == ["langfuse"]  # its login URL
    assert (
        steps(apply.plan(wanted(LabConfig(ports=Ports(gateway=4100)), LOCAL), as_recorded(before))) == []
    )  # `ui` only


def test_a_new_domain_on_the_lab_host_reruns_langfuse_and_the_ingress() -> None:
    before = wanted(LabConfig(), LAN)
    moved = wanted(LabConfig(), Publish(domain="other.lan"))
    assert steps(apply.plan(moved, as_recorded(before))) == ["langfuse", "ingress"]
    # Once the platform is published, Langfuse's URL is the ingress's: the local port no longer matters.
    assert apply.plan(wanted(LabConfig(ports=Ports(langfuse=3100)), LAN), as_recorded(before)) == []


def test_a_cluster_with_the_gpu_reruns_ollama_alone() -> None:
    before = wanted(LabConfig(), LAN)
    found = apply.plan(wanted(LabConfig(), LAN, "nvidia"), as_recorded(before))
    assert steps(found) == ["ollama"]
    assert found[0].differences == ('overlay.ollama.gpu: (none) → {"enabled": true, "number": 1, "type": "nvidia"}',)


def test_a_new_chart_version_counts_as_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    before = wanted(LabConfig(), LAN)
    monkeypatch.setattr(apply, "OLLAMA", infra.OLLAMA.model_copy(update={"version": "99.0.0"}))
    assert steps(apply.plan(wanted(LabConfig(), LAN), as_recorded(before))) == ["ollama"]
    traefik = ingress.TRAEFIK.model_copy(update={"version": "99.0.0"})
    monkeypatch.setattr(ingress, "TRAEFIK", traefik)
    assert steps(apply.plan(wanted(LabConfig(), LAN), as_recorded(before))) == ["ollama", "ingress"]


def test_a_step_without_a_record_says_so() -> None:
    now = wanted(LabConfig(), LOCAL)
    recorded = {step: value for step, value in as_recorded(now).items() if step != "teams"}
    (change,) = apply.plan(now, recorded)
    assert change == apply.Change("teams", recorded=False)
    assert change.describe() == "teams (the teams and members, their models and limits; not applied yet)"


def test_a_new_cluster_gets_every_step_but_the_ones_turned_off() -> None:
    assert steps(apply.plan(wanted(LabConfig(), LOCAL), {})) == [step for step in apply.STEPS if step != "prometheus"]


def test_prometheus_follows_the_lab_config_but_one_installed_before_records_is_left_alone(tmp_path: Path) -> None:
    off, on = wanted(LabConfig(), LOCAL), wanted(config_from(tmp_path, "[prometheus]\nenabled = true\n"), LOCAL)
    assert steps(apply.plan(on, as_recorded(off))) == ["prometheus"]
    (removal,) = apply.plan(off, as_recorded(on))
    assert removal.removes and removal.describe() == "prometheus (turned off in the lab config: removes it)"
    assert apply.plan(off, as_recorded(off), force=True, only=["prometheus"]) == []  # off, and never applied


def test_only_and_force_pick_steps_by_hand() -> None:
    now = wanted(LabConfig(), LOCAL)
    assert apply.plan(now, as_recorded(now), only=["litellm"]) == []
    (forced,) = apply.plan(now, as_recorded(now), only=["litellm"], force=True)
    assert forced.describe() == "litellm (the model groups; rerun on request)"
    assert len(apply.plan(now, as_recorded(now), force=True)) == len(apply.STEPS) - 1  # all but prometheus, off
    with pytest.raises(LabError, match="no step lite; the steps are namespaces, secrets"):
        apply.plan(now, {}, only=["lite"])


def test_new_generated_or_provider_credentials_rerun_the_steps_that_use_them() -> None:
    lab = LabConfig.model_validate(
        {
            "models": [
                {"name": "chat-small", "ollama": "qwen2.5:1.5b", "kind": "chat"},
                {"name": "embed", "ollama": "nomic-embed-text", "kind": "embed"},
                {"name": "glm", "provider": "zai", "model": "glm-5", "key": "ZAI_API_KEY", "kind": "chat"},
            ]
        }
    )
    before = apply.wanted(lab, LOCAL, "none", held(ZAI_API_KEY="old", LITELLM_MASTER_KEY="sk-1"))
    after = apply.wanted(lab, LOCAL, "none", held(ZAI_API_KEY="new", LITELLM_MASTER_KEY="sk-1"))
    assert steps(apply.plan(after, as_recorded(before))) == ["litellm"]
    generated = apply.wanted(lab, LOCAL, "none", held(ZAI_API_KEY="old"))  # the master key went missing
    assert steps(apply.plan(generated, as_recorded(before))) == ["secrets"]
    assert "sk-1" not in str(before) and "old" not in str(before)  # recorded by checksum only


class FakeCluster:
    """Keeps the platform's own ConfigMaps as the API server would, and answers the rest of what the steps ask."""

    OWN = (applied.CONFIGMAP, applied.CONFIG_CONFIGMAP)

    def __init__(self, gateway_running: bool = True) -> None:
        self.maps: dict[str, dict[str, str]] = {}
        self.gateway_running = gateway_running
        self.gateway_replicas = "1"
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
        if "secret" in cmd and "json" in cmd:  # the platform's credentials: none yet
            return ""
        if "secret" in cmd:  # the gateway's step checks its UI login's Secret exists
            return "secret/litellm-ui\n"
        if "pods" in cmd:
            return "pod/litellm-0\n" if self.gateway_running else ""
        if "deployment" in cmd:  # the gateway's replicas
            return self.gateway_replicas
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
    installer.install_ollama(LabConfig(), "none")  # the first write creates the ConfigMap
    installer.install_litellm(LabConfig())
    installer.install_langfuse(Access())
    installer.install_ingress(Access())
    now = wanted(LabConfig(), LOCAL)
    assert applied.recorded(kube) == {step: now[step] for step in ("ollama", "litellm", "langfuse", "ingress")}
    assert applied.applied_by(kube) == __version__

    installer.install_postgres()
    installer.install_namespaces()
    recorded = applied.recorded(kube)
    assert recorded["postgres"] == now["postgres"] and recorded["namespaces"] == now["namespaces"]

    installer.install_litellm(LabConfig(), ["gateway.replicaCount=2"])  # a probe's one-off override
    assert cluster.record is not None and "litellm" not in cluster.record  # so `apply` puts it back
    apply.record_teams(kube, LabConfig(), matches=True)
    ran = ("ollama", "litellm", "langfuse", "ingress", "teams")
    assert steps(apply.plan(now, applied.recorded(kube), only=ran)) == ["litellm"]
    apply.record_teams(kube, LabConfig(), matches=False)  # the gateway kept a team the file dropped
    assert steps(apply.plan(now, applied.recorded(kube), only=ran)) == ["litellm", "teams"]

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
    assert cluster.record == {"teams": "[]", "ollama": '{"x":1}', applied.VERSION: __version__}


def test_the_stamp_only_goes_up(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = {applied.VERSION: "99.0.0"}  # a newer llm-bonsai applied between our check and our record
    applied.record(kube_on(monkeypatch, tmp_path, cluster), "ollama", {"x": 1})
    assert cluster.maps[applied.CONFIGMAP][applied.VERSION] == "99.0.0"


def test_credentials_generate_refuses_a_platform_a_newer_llm_bonsai_applied(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    cluster.record = {applied.VERSION: "99.0.0"}
    cli_lab(monkeypatch, tmp_path, cluster)
    ran: list[str] = []
    no_installs(monkeypatch, ran)
    refused = CliRunner().invoke(app, ["credentials", "generate"])
    assert "llm-bonsai 99.0.0 applied this platform" in str(refused.exception) and ran == []


@pytest.mark.parametrize(
    ("stamp", "newer"),
    [("99.0.0", True), ("0.0.1", False), (__version__, False), ("0.3", False), ("unknown", False)],
)
def test_a_newer_stamp_is_one_with_a_higher_release(stamp: str, newer: bool) -> None:
    assert applied.newer_than_this(stamp) is newer


def test_apply_refuses_a_platform_a_newer_llm_bonsai_applied(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = {**as_recorded(wanted(LabConfig(), LOCAL)), applied.VERSION: "99.0.0"}
    cli_lab(monkeypatch, tmp_path, cluster)
    ran: list[str] = []
    no_installs(monkeypatch, ran)
    for args in (["apply"], ["apply", "--only", "ollama", "--force"], ["apply", "--dry-run"]):
        refused = CliRunner().invoke(app, args)
        assert isinstance(refused.exception, LabError), refused.output
        assert "llm-bonsai 99.0.0 applied this platform" in str(refused.exception)
        assert "uv tool upgrade llm-bonsai" in str(refused.exception)
    assert ran == []
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)  # reading it still works
    assert shown.exit_code == 0, shown.output

    cluster.maps[applied.CONFIGMAP][applied.VERSION] = "0.0.1"  # an older one: this one takes over
    assert CliRunner().invoke(app, ["apply", "--only", "ollama", "--force"]).exit_code == 0
    assert ran == ["ollama"]


def cli_lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cluster: FakeCluster) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")
    monkeypatch.setattr("llm_bonsai.clients.kube.run", cluster.run)
    monkeypatch.setattr(infra, "run", cluster.run)


def test_apply_plans_and_stops_on_a_dry_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = as_recorded(wanted(LabConfig(), LOCAL))
    cli_lab(monkeypatch, tmp_path, cluster)
    up_to_date = CliRunner().invoke(app, ["apply"], terminal_width=200)
    assert up_to_date.exit_code == 0 and "up to date" in up_to_date.output
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "Applied the platform runs this lab config" in shown.output

    (tmp_path / "bonsai.toml").write_text(f"version = 1\n{TEAM}")
    planned = CliRunner().invoke(app, ["apply", "--dry-run"], terminal_width=200)
    assert planned.exit_code == 2, planned.output  # something would change
    assert "• teams (the teams and members, their models and limits)" in planned.output
    assert not any("helm" in call for call in cluster.calls)
    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "Not applied to teams yet: `llm-bonsai apply` runs what changed" in shown.output


def no_installs(monkeypatch: pytest.MonkeyPatch, ran: list[str] | None = None, failing: str = "") -> None:
    """Every step's installer method records its step instead of touching the cluster; `failing`'s raises."""

    def step(name: str) -> Callable[..., None]:
        def run(self: infra.Installer, *args: object) -> None:
            if ran is not None:
                ran.append(name)
            if name == failing:
                raise LabError(f"{name} failed")

        return run

    def loaded(self: object, model: str) -> None:  # the warm-up after the ollama step
        pass

    monkeypatch.setattr("llm_bonsai.clients.ollama.Ollama.load", loaded)
    for name in [step for step in apply.STEPS if step not in ("teams", "prometheus")]:
        monkeypatch.setattr(infra.Installer, f"install_{name.replace('-', '_')}", step(name))


def test_apply_installs_a_new_platform_in_order_and_stops_at_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cli_lab(monkeypatch, tmp_path, FakeCluster(gateway_running=False))
    ran: list[str] = []
    no_installs(monkeypatch, ran, failing="litellm")
    result = CliRunner().invoke(app, ["apply"], terminal_width=200)
    assert ran == list(apply.STEPS)[: list(apply.STEPS).index("litellm") + 1]  # nothing after the failure
    assert isinstance(result.exception, LabError) and "litellm failed" in str(result.exception)


def test_set_overrides_only_the_gateway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cli_lab(monkeypatch, tmp_path, FakeCluster())
    result = CliRunner().invoke(app, ["apply", "--set", "gateway.replicaCount=2"])
    assert "use it with --only litellm" in str(result.exception)


def test_old_setup_commands_say_what_replaced_them_and_run_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = as_recorded(wanted(LabConfig(), LOCAL))
    cli_lab(monkeypatch, tmp_path, cluster)
    ran: list[str] = []
    no_installs(monkeypatch, ran)
    result = CliRunner().invoke(app, ["setup", "ollama"], terminal_width=200)
    assert result.exit_code == 0, result.output
    assert "`llm-bonsai setup ollama` is now `llm-bonsai apply --only ollama --force`" in result.output
    assert ran == ["ollama"]  # up to date, and run anyway, as `setup ollama` always did
    refused = CliRunner().invoke(app, ["setup", "prometheus"])
    assert "add `[prometheus]` with `enabled = true`" in str(refused.exception)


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
    declined = CliRunner().invoke(app, ["apply", "--only", "ollama", "--force"], input="n\n", terminal_width=200)
    assert declined.exit_code == 1
    assert "differs from the one machine applied on 2026-12-01 (`llm-bonsai config pull` takes theirs;" in (
        declined.output
    )
    assert not any("helm" in call for call in cluster.calls)

    shown = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert "this file differs from the one machine applied on 2026-12-01: `llm-bonsai config pull`" in shown.output


def test_applying_shares_this_lab_config_and_says_who(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cluster.record = as_recorded(wanted(lab_config.parse(MAC_CONFIG, tmp_path), LOCAL))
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
    assert dry.exit_code == 2 and "Apply this machine's" not in dry.output
    no_installs(monkeypatch)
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
    no_installs(monkeypatch)
    assert CliRunner().invoke(app, ["apply", "--only", "ollama", "--force"]).exit_code == 0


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
    asked = CliRunner().invoke(app, ["apply", "--only", "ollama", "--force"], input="n\n", terminal_width=200)
    assert "applied on 2026-12-01, with a newer llm-bonsai" in asked.output


def test_what_is_shared_is_the_text_read_before_the_steps_ran(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    kube = kube_on(monkeypatch, tmp_path, cluster)
    (tmp_path / "bonsai.toml").write_text(MAC_CONFIG)
    config = lab_config.load(tmp_path)
    (tmp_path / "bonsai.toml").write_text("version = 1\n# edited while apply ran\n")
    apply.share(kube, config)
    assert cluster.maps[applied.CONFIG_CONFIGMAP]["bonsai.toml"] == MAC_CONFIG


@pytest.mark.parametrize(
    ("args", "asked_with_yes"),
    [
        (["apply"], False),
        (["apply", "--yes"], True),
        (["apply", "--only", "teams", "--force", "--yes"], True),
        (["apply", "--prune", "--yes"], False),  # a stale lab config must never prune another machine's teams
        (["setup", "all", "--yes"], True),  # the old commands go through the same check
    ],
)
def test_applying_checks_the_lab_config_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str], asked_with_yes: bool
) -> None:
    cli_lab(monkeypatch, tmp_path, FakeCluster())  # no records: every step would run
    asked: list[bool] = []

    def confirm(lab: object, yes: bool) -> None:
        asked.append(yes)
        raise typer.Exit(3)  # before any step touches anything

    monkeypatch.setattr("llm_bonsai.commands.apply.confirm_lab_config", confirm)
    assert CliRunner().invoke(app, args).exit_code == 3
    assert asked == [asked_with_yes]


def test_a_reworded_comment_in_a_shipped_file_isnt_a_change(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "values.yaml").write_text("# made by setup ollama\nollama:\n  gpu: false  # none here\n")
    monkeypatch.setattr("llm_bonsai.config.location.INFRA", tmp_path)
    before = infra.content_hash("values.yaml")
    (tmp_path / "values.yaml").write_text("# made by apply\n\nollama:\n  gpu: false  # none here\n")
    assert infra.content_hash("values.yaml") == before
    (tmp_path / "values.yaml").write_text("# made by apply\nollama:\n  gpu: true  # none here\n")
    assert infra.content_hash("values.yaml") != before


def run_steps(monkeypatch: pytest.MonkeyPatch, events: list[str], teams_match: bool = True) -> None:
    """The steps that talk to the gateway, recording what they did and when the gateway was waited for."""
    no_installs(monkeypatch, events)

    def ensure_teams(admin: object, credentials: object, planned: object, prune: bool, confirm: object) -> bool:
        events.append(f"teams prune={prune}")
        return teams_match

    def after_redeploy(self: object) -> None:
        events.append("gateway ready")

    monkeypatch.setattr("llm_bonsai.commands.apply.teams.ensure_teams", ensure_teams)
    monkeypatch.setattr("llm_bonsai.clients.gateway.Gateway.admin", no_admin)
    monkeypatch.setattr("llm_bonsai.clients.gateway.Gateway.after_redeploy", after_redeploy)

    def remove_prometheus(self: object) -> None:
        events.append("prometheus removed")

    monkeypatch.setattr(infra.Installer, "remove_prometheus", remove_prometheus)


def test_teams_wait_for_a_gateway_the_same_run_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    cli_lab(monkeypatch, tmp_path, cluster)
    events: list[str] = []
    run_steps(monkeypatch, events)
    result = CliRunner().invoke(app, ["apply", "--only", "litellm", "--only", "teams", "--force"])
    assert result.exit_code == 0, result.output
    assert events == ["litellm", "gateway ready", "teams prune=False"]


def test_prune_looks_for_extra_teams_even_when_the_teams_record_matches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    cluster.record = as_recorded(wanted(LabConfig(), LOCAL))  # up to date: a team made in the UI leaves no trace here
    cli_lab(monkeypatch, tmp_path, cluster)
    events: list[str] = []
    run_steps(monkeypatch, events)
    assert CliRunner().invoke(app, ["apply", "--prune", "--yes"]).exit_code == 0
    assert events == ["teams prune=True"]
    refused = CliRunner().invoke(app, ["apply", "--prune", "--only", "litellm"])
    assert "use it without --only, or with --only teams" in str(refused.exception)


def test_teams_left_beyond_the_file_dont_keep_it_from_being_shared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    cli_lab(monkeypatch, tmp_path, cluster)
    run_steps(monkeypatch, [], teams_match=False)
    assert CliRunner().invoke(app, ["apply"]).exit_code == 0
    assert cluster.maps[applied.CONFIG_CONFIGMAP]["applied-by"] == "the lab host"
    assert "teams" not in (cluster.record or {})  # still pending, until `--prune`


def test_turning_prometheus_off_removes_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cluster = FakeCluster()
    on = wanted(config_from(tmp_path, "[prometheus]\nenabled = true\n"), LOCAL)
    cluster.record = as_recorded(on)
    (tmp_path / "bonsai.toml").write_text("version = 1\n[prometheus]\nenabled = false\n")
    cli_lab(monkeypatch, tmp_path, cluster)
    events: list[str] = []
    run_steps(monkeypatch, events)
    assert CliRunner().invoke(app, ["apply"]).exit_code == 0
    assert events == ["prometheus removed"]


def test_a_plan_says_what_changed_in_each_step_down_to_the_lab_configs_values() -> None:
    before = LabConfig()
    after = lab_config.parse(
        'version = 1\n[ollama]\nmemory_limit = "6Gi"\n'
        '[[models]]\nname = "chat-small"\nollama = "qwen2.5:3b"\nkind = "chat"\n'
        '[[models]]\nname = "embed"\nollama = "nomic-embed-text"\nkind = "embed"\n',
        Path("bonsai.toml"),
    )
    found = {c.step: c.differences for c in apply.plan(wanted(after, LOCAL), as_recorded(wanted(before, LOCAL)))}
    assert 'overlay.resources.limits.memory: "2560Mi" → "6Gi"' in found["ollama"]
    # List entries by their name, so one changed group is one line, not every index after it.
    gateway = found["litellm"]
    assert any(line.startswith("overlay.gateway.config.proxy_config.model_list[chat-small].") for line in gateway)
    assert any("model_info: " in line for line in gateway)  # the new model has no price: gone, shown as JSON


def test_differences_name_entries_and_never_show_a_checksum_or_hash() -> None:
    before = {"credentials": "a1", "values": "0123456789abcdef", "teams": [{"alias": "a", "rpm": 1}]}
    after = {"credentials": "b2", "values": "fedcba9876543210", "teams": [{"alias": "a", "rpm": 2}, {"alias": "b"}]}
    assert apply.differences(before, after) == [
        "credentials: changed",
        "values: changed in this llm-bonsai",
        "teams[a].rpm: 1 → 2",
        'teams[b]: (none) → {"alias": "b"}',
    ]
    unnamed = apply.differences({"pull": ["x"]}, {"pull": ["x", "y"]})
    assert unnamed == ['pull: ["x"] → ["x", "y"]']


def test_a_dry_run_lists_the_differences_and_warns_of_a_scaled_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cluster = FakeCluster()
    cluster.record = as_recorded(wanted(LabConfig(), LOCAL))
    cluster.gateway_replicas = "2"
    cli_lab(monkeypatch, tmp_path, cluster)
    up_to_date = CliRunner().invoke(app, ["apply", "--dry-run"], terminal_width=200)
    assert up_to_date.exit_code == 0  # nothing would run
    assert "the gateway runs 2 replicas" in up_to_date.output and "apply --only litellm --force" in up_to_date.output

    (tmp_path / "bonsai.toml").write_text('version = 1\n[ollama]\nmemory_limit = "3Gi"\n')
    planned = CliRunner().invoke(app, ["apply", "--dry-run"], terminal_width=200)
    assert planned.exit_code == 2
    assert 'overlay.resources.limits.memory: "2560Mi" → "3Gi"' in planned.output


def test_a_record_edited_by_hand_into_something_else_reruns_its_step_rather_than_stopping_apply() -> None:
    recorded = {**as_recorded(wanted(LabConfig(), LOCAL)), "ollama": "not json {"}
    [change] = apply.plan(wanted(LabConfig(), LOCAL), recorded)
    assert change.step == "ollama" and change.differences[0].startswith('the record: "not json {" → {')


def test_the_warm_up_loads_the_model_and_a_failure_is_only_a_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    loaded: list[str] = []

    def load(self: Ollama, model: str) -> None:
        if model == "broken:1b":
            raise LabError("Ollama couldn't load or unload broken:1b: model not found")
        loaded.append(model)

    monkeypatch.setattr(Ollama, "load", load)
    lab = Lab(LabLocation(home=tmp_path, kube_context="lab-ctx"))
    warm_up(lab, "qwen2.5:1.5b")
    assert loaded == ["qwen2.5:1.5b"] and "qwen2.5:1.5b loaded in" in capsys.readouterr().out
    warm_up(lab, "broken:1b")  # doesn't raise: the platform is installed, and the first request loads it anyway
    assert "warning: couldn't load broken:1b ahead of the first request" in capsys.readouterr().err
