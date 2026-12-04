import base64
import json
from pathlib import Path

import httpx
import httpx2  # openai's own HTTP client
import openai
import pytest
import typer
from typer.core import TyperGroup
from typer.testing import CliRunner

from llm_bonsai.cli import app, describe, refused, unreachable
from llm_bonsai.clients import shell
from llm_bonsai.commands import setup as setup_command
from llm_bonsai.commands.probe import concurrency_levels
from llm_bonsai.config import host_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import HostSettings, Publish
from llm_bonsai.config.lab_config import Ports
from llm_bonsai.core import ollama, pages
from llm_bonsai.errors import LabError


def subcommands(*path: str) -> set[str]:
    group = typer.main.get_command(app)
    for name in path:
        assert isinstance(group, TyperGroup)
        group = group.commands[name]
    assert isinstance(group, TyperGroup)
    return set(group.commands)


def test_command_tree() -> None:
    assert subcommands() == {
        "setup",
        "apply",
        "status",
        "usage",
        "probe",
        "eval",
        "ui",
        "chat",
        "connect",
        "config",
        "credentials",
        "join",
        "workstations",
        "teardown",
    }
    assert subcommands("credentials") == {"show", "set", "import", "backup"}
    assert subcommands("workstations") == {"add", "list", "remove"}
    assert subcommands("eval") == {"init", "list", "scorers", "run"}
    assert subcommands("config") == {"init", "show", "pull"}
    assert subcommands("setup") == {
        "preflight", "cluster", "namespaces", "secrets", "ollama", "postgres", "valkey",
        "cert-manager", "clickhouse-operator", "langfuse", "litellm", "ingress", "all", "teams", "prometheus",
    }  # fmt: skip
    assert subcommands("probe") == {"smoke", "fallback", "limits", "cache", "replicas", "chaos", "load", "app", "eval"}


def test_teardown_asks_before_deleting() -> None:
    result = CliRunner().invoke(app, ["teardown"], input="n\n")
    assert result.exit_code == 1
    assert "Delete the platform's releases and all their data?" in result.output


def test_teardown_from_another_machine_names_the_lab_host_it_would_wipe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "kubeconfig").write_text("{}")
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")

    def run(*cmd: str, **kwargs: object) -> str:
        return "lab-ctx\n" if "get-contexts" in cmd else "https://bonsai.lan:16443"

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    result = CliRunner().invoke(app, ["teardown"], input="n\n")
    assert "Delete the platform's releases and all their data on the lab host bonsai.lan?" in result.output


def test_setup_refuses_to_guess_local_for_a_network_lab_with_no_record_of_its_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")

    def run(*cmd: str, **kwargs: object) -> str:
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        return "ingress.networking.k8s.io/langfuse\n" if "ingress" in cmd else ""  # Ingresses, but no ConfigMap

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    result = CliRunner().invoke(app, ["setup", "langfuse"])
    assert isinstance(result.exception, LabError) and "setup cluster` on the lab host first" in str(result.exception)


def test_config_show_puts_host_toml_next_to_what_the_cluster_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")
    (tmp_path / "host.toml").write_text('version = 1\n[publish]\ndomain = "bonsai.lan"\nhttps = 9443\n')
    recorded = host_config.facts_configmap(HostSettings(publish=Publish(domain="bonsai.lan")))  # created on 8443

    def run(*cmd: str, **kwargs: object) -> str:
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        return json.dumps(recorded) if "configmap" in cmd else ""

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)

    def resolves(name: str) -> bool:
        return True

    monkeypatch.setattr(pages, "resolves", resolves)
    result = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert result.exit_code == 0, result.output
    rows = {line.split()[0]: line.split()[1:] for line in result.output.splitlines() if line.startswith(" publish.")}
    assert rows["publish.https"] == ["9443", "file", "8443"] and rows["publish.kubernetes"][1:] == ["default", "16443"]
    assert "In yellow, what the cluster runs differs from host.toml" in result.output
    assert result.output.index("Host config") < result.output.index("Lab config")


def test_config_show_without_a_cluster_still_shows_both_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    (tmp_path / "host.toml").write_text('version = 1\n[publish]\ndomain = "bonsai.lan"\n')

    def no_cluster(*cmd: str, **kwargs: object) -> str:
        raise LabError("kubectl not found on PATH")

    monkeypatch.setattr("llm_bonsai.clients.kube.run", no_cluster)
    result = CliRunner().invoke(app, ["config", "show"], terminal_width=200)
    assert result.exit_code == 0, result.output
    assert "Couldn't read what the lab host runs" in result.output
    domain = next(line for line in result.output.splitlines() if "publish.domain" in line)
    assert domain.split()[1:] == ["bonsai.lan", "file", "unknown"]
    assert "ports.langfuse" in result.output


def test_concurrency_levels_are_sorted_and_deduplicated() -> None:
    assert concurrency_levels("8,1,2,2") == [1, 2, 8]


@pytest.mark.parametrize("value", ["1,two", "0,2", ""])
def test_concurrency_levels_rejects_bad_input(value: str) -> None:
    with pytest.raises(typer.BadParameter):
        concurrency_levels(value)


def failure(status: int, **body: object) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://127.0.0.1:4000/user/info?key=sk-secret")
    response = httpx.Response(status, json=body, request=request)
    return httpx.HTTPStatusError("failed", request=request, response=response)


def test_describe_shows_the_gateways_message_and_never_the_query() -> None:
    line = describe(failure(401, error={"message": "Authentication Error, invalid key", "type": "auth_error"}))
    assert line == "GET 127.0.0.1/user/info answered HTTP 401: Authentication Error, invalid key"


def test_describe_falls_back_to_detail_or_text() -> None:
    assert describe(failure(422, detail="Malformed request")).endswith("HTTP 422: Malformed request")
    assert describe(failure(400, detail={"error": "Team not found"})).endswith("HTTP 400: Team not found")
    request = httpx.Request("POST", "http://gateway/key/generate")
    error = httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(502, text="bad\ngateway", request=request)
    )
    assert describe(error).endswith("HTTP 502: bad gateway")


def test_an_unreachable_lab_is_a_message_naming_the_next_step() -> None:
    timeout = httpx.ReadTimeout("")
    assert unreachable(timeout).startswith("no answer from the platform (ReadTimeout);")
    assert "`llm-bonsai status`" in unreachable(httpx.ConnectError("connection refused"))


def test_a_refused_gateway_call_is_one_line_with_the_gateways_message() -> None:
    def budget_exceeded(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": {"message": "Budget has been\nexceeded", "code": "400"}})

    client = openai.OpenAI(
        base_url="http://127.0.0.1:52000/v1",
        api_key="k",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(budget_exceeded)),
    )
    with pytest.raises(openai.APIStatusError) as raised:
        client.chat.completions.create(model="chat-small", messages=[{"role": "user", "content": "hi"}])
    assert refused(raised.value) == "POST /v1/chat/completions answered HTTP 400: Budget has been exceeded"


def test_verbose_echoes_each_command_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shell, "verbose", True)
    shell.run("true")
    assert capsys.readouterr().err == "$ true\n"


def test_ui_serves_each_page_on_the_lab_configs_ports() -> None:
    access = Access(Ports(langfuse=3100, gateway=4100, prometheus=9100))
    assert [(page.port, page.url) for page in pages.pages(access, prometheus=True)] == [
        (3100, "http://localhost:3100"),
        (4100, "http://localhost:4100/ui"),
        (9100, "http://localhost:9100"),
    ]
    assert [page.name for page in pages.pages(Access(), prometheus=False)] == ["Langfuse", "LiteLLM UI"]


def test_with_network_exposure_ui_lists_the_ingress_urls_and_prometheus_login() -> None:
    network = pages.pages(Access(publish=Publish(domain="bonsai.lan")), prometheus=True)
    assert [page.url for page in network] == [
        "https://langfuse.bonsai.lan:8443",
        "https://gateway.bonsai.lan:8443/ui",
        "https://prometheus.bonsai.lan:8443",
    ]
    assert "PROMETHEUS_PASSWORD" in network[2].login


def test_ui_warns_when_langfuse_was_installed_for_another_url() -> None:
    assert pages.login_mismatch("http://localhost:3000", "http://localhost:3000") is None
    assert pages.login_mismatch(None, "http://localhost:3000") is None
    warning = pages.login_mismatch("http://localhost:3000", "http://bonsai.test:3000")
    assert warning is not None and "setup langfuse" in warning


def test_ui_reads_the_url_langfuse_was_installed_for() -> None:
    assert pages.nextauth_url('{"langfuse": {"nextauth": {"url": "http://localhost:3000"}}}') == "http://localhost:3000"
    assert pages.nextauth_url("null") is None  # helm's answer for a release without values
    assert pages.nextauth_url('{"langfuse": {"salt": {}}}') is None
    assert pages.nextauth_url('{"langfuse": {"nextauth": {"url": 3000}}}') is None


def test_config_init_creates_the_lab_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "config" / "llm-bonsai"  # not there yet, like ~/.config/llm-bonsai on a new machine
    monkeypatch.setenv("LLM_BONSAI_HOME", str(home))
    assert CliRunner().invoke(app, ["config", "init"]).exit_code == 0
    assert (home / "bonsai.toml").is_file() and home.stat().st_mode & 0o777 == 0o700


def test_config_init_writes_the_starter_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setattr("getpass.getuser", lambda: "Jane.Doe")
    assert CliRunner().invoke(app, ["config", "init"]).exit_code == 0
    written = (tmp_path / "bonsai.toml").read_text()
    assert written.startswith("# The lab config") and 'alias = "lab"' in written and 'name = "jane-doe"' in written
    again = CliRunner().invoke(app, ["config", "init"])  # the second time
    assert again.exit_code == 1 and isinstance(again.exception, LabError) and "already exists" in str(again.exception)


def test_config_show_prints_the_effective_config_as_a_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    (tmp_path / "bonsai.toml").write_text("version = 1\n[ports]\nlangfuse = 3100\n")
    assert CliRunner().invoke(app, ["config", "show"]).exit_code == 0
    toml = CliRunner().invoke(app, ["config", "show", "--format", "toml"])
    assert toml.output.startswith("version = 1\n") and "langfuse = 3100" in toml.output


def test_a_broken_config_doesnt_block_commands_that_dont_need_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    (tmp_path / "bonsai.toml").write_text("not = [valid\n")
    again = CliRunner().invoke(app, ["config", "init"])
    assert isinstance(again.exception, LabError) and "already exists" in str(again.exception)
    assert CliRunner().invoke(app, ["teardown"], input="n\n").output.startswith("Delete the platform")


def test_config_show_finds_downloads_no_model_group_uses() -> None:
    listed = """NAME                       ID              SIZE      MODIFIED
qwen2.5:1.5b               65ec06548149    986 MB    2 days ago
nomic-embed-text:latest    0a109f422b47    274 MB    2 days ago
qwen2.5:0.5b               a8b0c5157701    397 MB    3 days ago
"""
    assert ollama.ollama_tags(listed) == {"qwen2.5:1.5b", "nomic-embed-text:latest", "qwen2.5:0.5b"}
    assert ollama.same_model("nomic-embed-text") == ollama.same_model("nomic-embed-text:latest")


def test_credentials_back_up_to_a_private_file_and_restore_into_a_new_cluster(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")
    stored: dict[str, str] = {"LITELLM_MASTER_KEY": "c2steA==", "LANGFUSE_SALT": "c2FsdA=="}  # base64, like the API

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        if "apply" in cmd and stdin is not None:  # a new cluster: the Secret is created
            stored.update(json.loads(stdin)["items"][0]["data"])
            return ""
        return json.dumps({"data": stored}) if "secret" in cmd and stored else ""

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    shown = CliRunner().invoke(app, ["credentials", "show", "LITELLM_MASTER_KEY"])
    assert shown.output == "sk-x\n"  # alone, for $(…)
    listed = CliRunner().invoke(app, ["credentials", "show"])
    assert listed.output.split() == ["LANGFUSE_SALT", "LITELLM_MASTER_KEY"] and "sk-x" not in listed.output
    typo = CliRunner().invoke(app, ["credentials", "show", "LITELLM_MASTER_KY"])
    assert str(typo.exception).endswith("run `llm-bonsai setup secrets`. Or did you mean LITELLM_MASTER_KEY?")

    backup = tmp_path / "lab.env"
    assert CliRunner().invoke(app, ["credentials", "backup", str(backup)]).exit_code == 0
    assert backup.stat().st_mode & 0o777 == 0o600 and "LITELLM_MASTER_KEY='sk-x'" in backup.read_text()
    assert CliRunner().invoke(app, ["credentials", "backup", str(backup)]).exit_code == 1  # never overwritten

    stored.clear()  # `teardown --cluster`, then a new cluster
    restored = CliRunner().invoke(app, ["credentials", "import", str(backup)], terminal_width=200)
    assert restored.exit_code == 0, restored.output
    assert "LANGFUSE_SALT, LITELLM_MASTER_KEY into kube-system/llm-bonsai-credentials" in restored.output
    assert base64.b64decode(stored["LITELLM_MASTER_KEY"]).decode() == "sk-x"
    again = CliRunner().invoke(app, ["credentials", "import", str(backup)], terminal_width=200)
    assert "nothing new to import into kube-system/llm-bonsai-credentials" in again.output


def test_credentials_set_reads_a_provider_key_from_stdin_and_sends_it_on_stdin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_BONSAI_CONTEXT", "lab-ctx")
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def run(*cmd: str, stdin: str | None = None, **kwargs: object) -> str:
        calls.append((cmd, stdin))
        if "get-contexts" in cmd:
            return "lab-ctx\n"
        return '{"data": {}}' if "secret" in cmd and "get" in cmd else ""

    monkeypatch.setattr("llm_bonsai.clients.kube.run", run)
    result = CliRunner().invoke(app, ["credentials", "set", "OPENAI_API_KEY"], input="sk-openai-123\n")
    assert result.exit_code == 0, result.output
    assert "No model group uses it yet" in result.output
    patch_cmd, patch = calls[-1]
    assert "patch" in patch_cmd and "sk-openai-123" not in " ".join(patch_cmd)
    assert json.loads(patch or "")["data"] == {"OPENAI_API_KEY": base64.b64encode(b"sk-openai-123").decode()}


def test_credentials_set_takes_only_a_providers_key() -> None:
    result = CliRunner().invoke(app, ["credentials", "set", "LITELLM_MASTER_KEY"], input="x\n")
    assert isinstance(result.exception, LabError) and "isn't a provider's key" in str(result.exception)


def test_credentials_show_never_prints_a_providers_key() -> None:
    result = CliRunner().invoke(app, ["credentials", "show", "OPENAI_API_KEY"])
    assert isinstance(result.exception, LabError)
    assert "never prints" in str(result.exception) and "credentials set OPENAI_API_KEY" in str(result.exception)


def test_config_init_names_the_member_me_when_the_system_cant_say_who(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_login() -> str:
        raise OSError("no passwd entry")

    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))
    monkeypatch.setattr("getpass.getuser", no_login)
    assert CliRunner().invoke(app, ["config", "init"]).exit_code == 0
    assert 'name = "me"' in (tmp_path / "bonsai.toml").read_text()


@pytest.mark.parametrize("command", [["setup", "all"], ["setup", "teams"], ["probe", "smoke"]])
def test_help_never_reaches_the_cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]) -> None:
    (tmp_path / "kubeconfig").write_text("{}")  # a workstation, whose lab host is on another machine
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path))

    def unreachable(*cmd: str, **kwargs: object) -> str:
        raise AssertionError(f"ran {cmd}")

    monkeypatch.setattr("llm_bonsai.clients.kube.run", unreachable)
    result = CliRunner().invoke(app, [*command, "--help"])
    assert result.exit_code == 0, result.output
    assert f"{' '.join(command)} [OPTIONS]" in " ".join(result.output.split())


@pytest.mark.parametrize(
    ("args", "asked_with_yes"),
    [
        *((["setup", step], False) for step in ("ollama", "langfuse", "litellm", "teams", "all")),
        *((["setup", step, "--yes"], True) for step in ("ollama", "langfuse", "litellm", "teams", "all")),
        (["setup", "teams", "--prune", "--yes"], False),  # a stale lab config must never prune
    ],
)
def test_each_step_that_applies_the_lab_config_checks_it_first(
    monkeypatch: pytest.MonkeyPatch, args: list[str], asked_with_yes: bool
) -> None:
    asked: list[bool] = []

    def confirm(lab: object, yes: bool) -> None:
        asked.append(yes)
        raise typer.Exit(3)  # before the step touches anything

    monkeypatch.setattr(setup_command, "confirm_lab_config", confirm)
    assert CliRunner().invoke(app, args).exit_code == 3
    assert asked == [asked_with_yes]
