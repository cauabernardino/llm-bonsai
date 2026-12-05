"""Where the platform is: its home (holding bonsai.toml and evals/), the manifests it installs, and the cluster context.

What the platform is made of, as the user configured it, is `lab_config.LabConfig`."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from llm_bonsai.errors import LabError

# A profile of its own, so the platform never touches another minikube cluster on the machine.
DEFAULT_CONTEXT = "llm-bonsai"
# In a workstation's lab home, written by `join`: how this machine reaches a platform running on another one.
KUBECONFIG = "kubeconfig"
# Also there, written by `join` or `host add`: the lab host's SSH target, which the `host` commands run through.
LAB_HOST = "lab-host"
PACKAGE = Path(__file__).resolve().parents[1]
# Helm values and manifests ship inside the package. kubectl and helm need real files,
# which pip and uv always provide: they install wheels unzipped.
INFRA = PACKAGE / "infra"


def lab_home(environ: Mapping[str, str]) -> Path:
    """The directory holding the platform's files: $LLM_BONSAI_HOME, else llm-bonsai in $XDG_CONFIG_HOME
    (~/.config). The same from a checkout: development points LLM_BONSAI_HOME at one."""
    if explicit := environ.get("LLM_BONSAI_HOME"):
        return Path(explicit).expanduser()
    config_root = environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config_root) / "llm-bonsai"


@dataclass(frozen=True)
class LabLocation:
    home: Path
    # Every kubectl/helm call is pinned to this context, so a command can never act on
    # whatever other cluster happens to be current. It is also the platform's minikube profile:
    # minikube names a profile's context after the profile.
    kube_context: str

    @classmethod
    def from_environment(cls) -> "LabLocation":
        return cls(home=lab_home(os.environ), kube_context=os.environ.get("LLM_BONSAI_CONTEXT", DEFAULT_CONTEXT))

    @property
    def minikube_profile(self) -> str:
        return self.kube_context

    @property
    def kubeconfig(self) -> Path | None:
        """The lab home's own kubeconfig, when the platform runs on another machine; None on the lab host,
        where kubectl's default kubeconfig holds the minikube profile's context."""
        path = self.home / KUBECONFIG
        return path if path.is_file() else None

    @property
    def on_lab_host(self) -> bool:
        """Whether the platform's cluster runs on this machine, where minikube and Docker can reach it."""
        return self.kubeconfig is None

    @property
    def ssh_target(self) -> str | None:
        """How to reach the lab host over SSH, such as you@192.168.1.20; None on the lab host, or before `join`
        or `host add` recorded it."""
        try:
            return (self.home / LAB_HOST).read_text().strip() or None
        except FileNotFoundError:
            return None

    def require_lab_host(self, what: str) -> None:
        """Refuse `what` when this lab home drives a platform on another machine: minikube and Docker are there."""
        if not self.on_lab_host:
            raise LabError(
                f"{what} runs on the lab host: this lab home reaches a platform on another machine "
                f"through {self.kubeconfig}, and has no SSH target for it; `llm-bonsai join you@<lab host>` "
                "records one"
            )


def infra_file(relative: str) -> Path:
    """A Helm values file or manifest shipped with the package, by its path under infra/."""
    path = INFRA / relative
    if not path.is_file():
        raise LabError(f"{relative} is missing from the installed package ({INFRA}); reinstall llm-bonsai")
    return path
