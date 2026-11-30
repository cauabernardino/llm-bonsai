"""Where the lab is: its home (holding .env and bonsai.toml), the manifests it installs, and the cluster context.

What the lab is made of, as the user configured it, is `lab_config.LabConfig`."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from llm_bonsai.config.env import EnvFile
from llm_bonsai.errors import LabError

# A profile of its own, so the lab never touches another minikube cluster on the machine.
DEFAULT_CONTEXT = "llm-bonsai"
# In a lab home made by `config export`: how this machine reaches a lab running on another one.
KUBECONFIG = "kubeconfig"
PACKAGE = Path(__file__).resolve().parents[1]
# Helm values and manifests ship inside the package. kubectl and helm need real files,
# which pip and uv always provide: they install wheels unzipped.
INFRA = PACKAGE / "infra"


def lab_home(environ: Mapping[str, str]) -> Path:
    """The directory holding the lab's files: $LLM_BONSAI_HOME, else llm-bonsai in $XDG_CONFIG_HOME
    (~/.config). The same from a checkout: development points LLM_BONSAI_HOME at one."""
    if explicit := environ.get("LLM_BONSAI_HOME"):
        return Path(explicit).expanduser()
    config_root = environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config_root) / "llm-bonsai"


@dataclass(frozen=True)
class LabLocation:
    home: Path
    # Every kubectl/helm call is pinned to this context, so a command can never act on
    # whatever other cluster happens to be current. It is also the lab's minikube profile:
    # minikube names a profile's context after the profile.
    kube_context: str

    @classmethod
    def from_environment(cls) -> "LabLocation":
        return cls(home=lab_home(os.environ), kube_context=os.environ.get("LLM_BONSAI_CONTEXT", DEFAULT_CONTEXT))

    @property
    def minikube_profile(self) -> str:
        return self.kube_context

    @property
    def env(self) -> EnvFile:
        return EnvFile(self.home / ".env")

    @property
    def kubeconfig(self) -> Path | None:
        """The lab home's own kubeconfig, when the lab runs on another machine; None on the lab host,
        where kubectl's default kubeconfig holds the minikube profile's context."""
        path = self.home / KUBECONFIG
        return path if path.is_file() else None

    @property
    def on_lab_host(self) -> bool:
        """Whether the lab's cluster runs on this machine, where minikube and Docker can reach it."""
        return self.kubeconfig is None

    def require_lab_host(self, what: str) -> None:
        """Refuse `what` when this lab home drives a lab on another machine: minikube and Docker are there."""
        if not self.on_lab_host:
            raise LabError(
                f"{what} runs on the lab host: this lab home reaches a lab on another machine through {self.kubeconfig}"
            )


def infra_file(relative: str) -> Path:
    """A Helm values file or manifest shipped with the package, by its path under infra/."""
    path = INFRA / relative
    if not path.is_file():
        raise LabError(f"{relative} is missing from the installed package ({INFRA}); reinstall llm-bonsai")
    return path
