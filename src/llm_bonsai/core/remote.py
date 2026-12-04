"""Where the platform runs, and the lab host over SSH from a workstation.

A workstation's lab home holds a kubeconfig that `join` wrote; every kubectl and helm call goes through it,
port-forwards included. It also holds the lab host's SSH target, for what only the lab host can do (minikube,
Docker, host.toml): the CLI runs there, as `ssh <target> sh -lc '…'`, through the user's own SSH config and agent
(docs/adr/0005-the-lab-host-over-ssh.md). A login shell, because uv puts tools in ~/.local/bin, which a login
shell's profile adds to PATH.
"""

import ipaddress
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from llm_bonsai import __version__
from llm_bonsai.clients import shell
from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.location import LAB_HOST, LabLocation
from llm_bonsai.core.install.applied import newer_than_this
from llm_bonsai.core.install.preflight import TOOLS, parse_version, reported_version
from llm_bonsai.errors import LabError


def lab_host(location: LabLocation, api_server: str) -> str:
    """Where the platform runs, as people should read it: this machine, or the lab host and how it's reached."""
    if location.on_lab_host:
        return "this machine"
    host = urlsplit(api_server).hostname or api_server
    return f"{host}, reached remotely through its Kubernetes API at {api_server} ({location.kubeconfig})"


def describe_lab_host(kube: Kube) -> str:
    return lab_host(kube.location, "" if kube.location.on_lab_host else kube.api_server())


PREPARE = "docs/install.md#1-prepare-the-lab-host"
NOT_FOUND = 127  # what sh exits with for a command it can't find
SSH_FAILED = 255  # what ssh exits with when it can't connect or log in


def checked_target(target: str) -> str:
    """An SSH destination, never an option: ssh would read `-oProxyCommand=…` as one."""
    if not target or target.startswith("-") or any(char.isspace() for char in target):
        raise LabError(f"{target!r} isn't an SSH target: use user@host, or a Host from your SSH config")
    return target


def remember(location: LabLocation, target: str) -> None:
    location.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    (location.home / LAB_HOST).write_text(checked_target(target) + "\n")


def argv(target: str, command: str, tty: bool = False) -> list[str]:
    return ["ssh", *(["-t"] if tty else []), checked_target(target), f"sh -lc {shlex.quote(command)}"]


def unreachable(target: str) -> LabError:
    return LabError(f"ssh couldn't reach {target}: check that `ssh {target} true` logs in without a password")


def cli(args: Sequence[str]) -> str:
    """An llm-bonsai command line for the lab host, echoing its calls there too when this one does."""
    return shlex.join(["llm-bonsai", *(["-v"] if shell.verbose else []), *args])


def call(target: str, command: str) -> str:
    """Run `command` on the lab host and return what it printed."""
    try:
        return shell.run(*argv(target, command))
    except LabError as error:
        if f"exited with {SSH_FAILED}" in str(error):
            raise unreachable(target) from None
        raise


def stream(target: str, command: str, tty: bool = False) -> int:
    """Run `command` on the lab host with its output on this terminal; its exit code. `tty` gives it this
    terminal, for an editor."""
    cmd = argv(target, command, tty)
    shell.trace(cmd)
    try:
        code = subprocess.run(cmd, check=False).returncode
    except FileNotFoundError:
        raise LabError("ssh not found on PATH") from None
    if code == SSH_FAILED:
        raise unreachable(target)
    return code


def installed_version(target: str) -> str | None:
    """llm-bonsai's version on the lab host; None when a login shell there can't find it."""
    try:
        said = call(target, "llm-bonsai --version")
    except LabError as error:
        if f"exited with {NOT_FOUND}" in str(error):
            return None
        raise
    lines = [line.strip() for line in said.splitlines() if line.strip()]
    return lines[-1] if lines else None  # a login shell's profile may print lines of its own first


def require_same_version(target: str) -> None:
    """The two CLIs never differ: each step's inputs, and so what `apply` would change, depend on the version."""
    theirs = installed_version(target)
    if theirs is None:
        raise LabError(f"llm-bonsai isn't on the PATH of a login shell on {target}: `llm-bonsai host add {target}`")
    if theirs != __version__:
        raise LabError(version_mismatch(target, theirs))


def version_mismatch(target: str, theirs: str) -> str:
    if newer_than_this(theirs):
        return f"{target} runs llm-bonsai {theirs}, newer than this one ({__version__}): `uv tool upgrade llm-bonsai`"
    return f"{target} runs llm-bonsai {theirs}, and this one is {__version__}: `llm-bonsai host upgrade`"


def install_cli(target: str) -> None:
    """This llm-bonsai's version on the lab host, from PyPI, in place of whatever it had. uv keeps it pinned
    there: `host upgrade` moves it."""
    if stream(target, shlex.join(["uv", "tool", "install", f"llm-bonsai=={__version__}"])) != 0:
        raise LabError(f"`uv tool install llm-bonsai=={__version__}` failed on {target}; its output is above")
    if (found := installed_version(target)) != __version__:
        raise LabError(
            f"uv installed llm-bonsai {__version__} on {target}, but a login shell there runs "
            f"{found or 'none'}: put ~/.local/bin first on its PATH, in ~/.profile"
        )


# What a lab host needs before `host add`: the steps that take a person or sudo (docs/install.md).

DOCKER = ["docker", "info", "--format", "{{.ServerVersion}}"]
UV = ["uv", "--version"]
FAILED = "@@ failed"
# The lab home there, as config/location.py's lab_home finds it, before llm-bonsai is installed to ask.
HOST_CONFIG = '"${LLM_BONSAI_HOME:-${XDG_CONFIG_HOME:-$HOME/.config}/llm-bonsai}/host.toml"'


@dataclass(frozen=True)
class Survey:
    """What the lab host answered: each check's output, the ones that failed, the address SSH reached it on,
    and whether it has a host.toml."""

    outputs: dict[str, str]
    failed: frozenset[str] = frozenset()
    address: str | None = None
    has_host_config: bool = False


def survey_script() -> str:
    checks = [("docker", DOCKER), *((tool.name, tool.command) for tool in TOOLS), ("uv", UV)]
    # The marker goes on a line of its own even after output without a final newline; blank lines don't count.
    lines = [f"echo '@@ {name}'; {shlex.join(command)} 2>&1 || printf '\\n{FAILED}\\n'" for name, command in checks]
    return "; ".join(
        [
            *lines,
            # SSH_CONNECTION is "client port server port": the server's address is the one the workstation reached.
            "echo '@@ address'",
            'echo "${SSH_CONNECTION:-}"',
            "echo '@@ host.toml'",
            f"if test -e {HOST_CONFIG}; then echo exists; fi",
        ]
    )


def parse_survey(said: str) -> Survey:
    outputs: dict[str, list[str]] = {}
    failed: set[str] = set()
    current: str | None = None
    for line in said.splitlines():
        if line == FAILED and current is not None:
            failed.add(current)
        elif line.startswith("@@ "):
            current = line.removeprefix("@@ ")
            outputs[current] = []
        elif current is not None:  # lines a login shell's profile printed before the first check don't count
            outputs[current].append(line)
    joined = {name: "\n".join(line for line in lines if line.strip()).strip() for name, lines in outputs.items()}
    address = joined.pop("address", "").split()
    has_host_config = joined.pop("host.toml", "") == "exists"
    return Survey(joined, frozenset(failed), address[2] if len(address) == 4 else None, has_host_config)


def survey(target: str) -> Survey:
    return parse_survey(call(target, survey_script()))


def missing_steps(found: Survey) -> list[str]:
    """The preparation the lab host still lacks, each with what was found."""
    missing: list[str] = []
    if "docker" in found.failed or "docker" not in found.outputs:
        said = found.outputs.get("docker", "")
        if "permission denied" in said.lower():
            missing.append("Docker without sudo: add yourself to the docker group, then log in again")
        elif "not found" in said:
            missing.append("Docker Engine: not installed")
        else:
            missing.append("Docker Engine: not running")
    for tool in TOOLS:
        said = found.outputs.get(tool.name, "")
        raw = None if tool.name in found.failed else reported_version(tool, said)
        version = parse_version(raw) if raw else None
        needed = f"{tool.minimum[0]}.{tool.minimum[1]}"
        if version is None:
            missing.append(f"{tool.name} ≥ {needed}: not installed")
        elif version < tool.minimum:
            missing.append(f"{tool.name} ≥ {needed}: found {version[0]}.{version[1]}")
    if "uv" in found.failed or "uv" not in found.outputs:
        missing.append("uv: not installed")
    return missing


def default_domain(address: str | None) -> str:
    """sslip.io's name for the address the workstation reached the lab host on: 192.168.1.20 → 192-168-1-20.sslip.io."""
    try:
        ip = ipaddress.ip_address(address or "")
    except ValueError:
        ip = None
    if not isinstance(ip, ipaddress.IPv4Address) or ip.is_loopback or ip.is_link_local:
        raise LabError(f"no network address to name the lab host by ({address or 'none'}): pass `--domain`")
    return f"{str(ip).replace('.', '-')}.sslip.io"
