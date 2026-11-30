"""A lab home for another machine, so the CLI there drives a lab that runs on this one (`config export`).

It holds the lab's credentials and a kubeconfig whose admin certificate reaches the Kubernetes API the lab
host publishes with network exposure. The other machine's commands then run kubectl and helm through it,
port-forwards included.
"""

import json
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.lab import Lab
from llm_bonsai.config.access import Access
from llm_bonsai.config.lab_config import FILE_NAME
from llm_bonsai.config.location import KUBECONFIG, LabLocation
from llm_bonsai.core.evals import suite
from llm_bonsai.core.install.ingress import CA_FILE
from llm_bonsai.errors import LabError

# A name in the certificate minikube gives its API server, whatever name other machines reach it by: a
# domain changed after the cluster was created needs no new certificate.
TLS_SERVER_NAME = "control-plane.minikube.internal"


def lab_host(location: LabLocation, api_server: str) -> str:
    """Where the lab runs, as people should read it: this machine, or the lab host and how it's reached."""
    if location.on_lab_host:
        return "this machine"
    host = urlsplit(api_server).hostname or api_server
    return f"{host}, reached remotely through its Kubernetes API at {api_server} ({location.kubeconfig})"


def describe_lab_host(kube: Kube) -> str:
    return lab_host(kube.location, "" if kube.location.on_lab_host else kube.api_server())


def remote_env_note(location: LabLocation, changed: list[str], env_path: Path) -> str | None:
    """From another machine, which .env values this command wrote where: the lab host's own .env never sees them."""
    if location.on_lab_host or not changed:
        return None
    return (
        f"{', '.join(changed)} changed in this machine's lab home ({env_path}) only; "
        "the lab host's .env doesn't have them."
    )


def remote_kubeconfig(view: dict[str, Any], access: Access) -> dict[str, Any]:
    """The lab's context, from `kubectl config view --minify --flatten`, pointed at the published API port."""
    reached = {"server": access.kubernetes_url, "tls-server-name": TLS_SERVER_NAME}
    clusters = [{**cluster, "cluster": {**cluster["cluster"], **reached}} for cluster in view["clusters"]]
    return {**view, "clusters": clusters}


def export_home(lab: Lab, target: Path) -> list[str]:
    """Write a lab home for another machine into `target`, which must be new or empty; the names written."""
    if not lab.access.network:
        raise LabError(
            "config export writes a lab home for another machine, which reaches the lab over the network: "
            "add [publish] to the lab host's host.toml first (docs/install.md#a-lab-host-and-a-workstation)"
        )
    home = lab.location.home
    lab.location.require_lab_host("config export")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise LabError(f"{target} exists and isn't an empty directory; pick a new one")
    if not (home / CA_FILE).is_file():
        raise LabError(f"no {CA_FILE} in {home} yet; run `llm-bonsai setup ingress` first")
    view = lab.kube.kubectl_json("config", "view", "--minify", "--flatten")
    target.mkdir(parents=True, exist_ok=True)
    target.chmod(0o700)  # mkdir's mode doesn't apply to a directory that was already there
    kubeconfig = target / KUBECONFIG
    kubeconfig.touch(mode=0o600)  # it holds the cluster's admin key
    kubeconfig.write_text(json.dumps(remote_kubeconfig(view, lab.access), indent=2))
    written = [KUBECONFIG]
    for name in (lab.env.path.name, FILE_NAME, CA_FILE):
        if (home / name).is_file():
            shutil.copy2(home / name, target / name)  # keeps .env's 0600
            written.append(name)
    if (home / suite.FOLDER).is_dir():
        shutil.copytree(home / suite.FOLDER, target / suite.FOLDER)
        written.append(f"{suite.FOLDER}/")
    return written
