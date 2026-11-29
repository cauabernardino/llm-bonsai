"""Where the lab is: its home (holding .env and bonsai.toml), the manifests it installs, and the cluster context.

What the lab is made of, as the user configured it, is `lab_config.LabConfig`."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from llm_bonsai.config.env import EnvFile
from llm_bonsai.core.errors import LabError

# A profile of its own, so the lab never touches another minikube cluster on the machine.
DEFAULT_CONTEXT = "llm-bonsai"
PACKAGE = Path(__file__).resolve().parents[1]
# Helm values and manifests ship inside the package. kubectl and helm need real files,
# which pip and uv always provide: they install wheels unzipped.
INFRA = PACKAGE / "infra"
# Only meaningful when running from a source checkout (src layout); in an installed
# wheel this is the environment's lib/ directory.
CHECKOUT = PACKAGE.parents[1]


def lab_home(environ: Mapping[str, str]) -> Path:
    """The directory holding .env: $LLM_BONSAI_HOME, else the checkout when running from
    one (`uv run llm-bonsai`), else ~/.config/llm-bonsai for an installed package."""
    if explicit := environ.get("LLM_BONSAI_HOME"):
        return Path(explicit).expanduser()
    if (CHECKOUT / "pyproject.toml").is_file():
        return CHECKOUT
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


def infra_file(relative: str) -> Path:
    """A Helm values file or manifest shipped with the package, by its path under infra/."""
    path = INFRA / relative
    if not path.is_file():
        raise LabError(f"{relative} is missing from the installed package ({INFRA}); reinstall llm-bonsai")
    return path
