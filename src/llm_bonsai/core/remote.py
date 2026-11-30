"""A lab home for another machine, so the CLI there drives a lab that runs on this one (`config export`).

It holds the lab's credentials and a kubeconfig whose admin certificate reaches the Kubernetes API the lab
host publishes with network exposure. The other machine's commands then run kubectl and helm through it,
port-forwards included.
"""

import json
import shutil
from pathlib import Path
from typing import Any

from llm_bonsai.clients.lab import Lab
from llm_bonsai.config.lab_config import FILE_NAME, Access
from llm_bonsai.config.location import KUBECONFIG
from llm_bonsai.core.evals import suite
from llm_bonsai.core.install.ingress import CA_FILE
from llm_bonsai.errors import LabError

# A name in the certificate minikube gives its API server, whatever name other machines reach it by: a
# domain changed after the cluster was created needs no new certificate.
TLS_SERVER_NAME = "control-plane.minikube.internal"


def remote_kubeconfig(view: dict[str, Any], access: Access) -> dict[str, Any]:
    """The lab's context, from `kubectl config view --minify --flatten`, pointed at the published API port."""
    reached = {"server": access.kubernetes_url, "tls-server-name": TLS_SERVER_NAME}
    clusters = [{**cluster, "cluster": {**cluster["cluster"], **reached}} for cluster in view["clusters"]]
    return {**view, "clusters": clusters}


def export_home(lab: Lab, target: Path) -> list[str]:
    """Write a lab home for another machine into `target`, which must be new or empty; the names written."""
    if not lab.config.access.network:
        raise LabError(
            "config export writes a lab home for another machine, which reaches the lab over the network: "
            'set exposure = "network" in [access] first (docs/configuration.md#network-access)'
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
    kubeconfig.write_text(json.dumps(remote_kubeconfig(view, lab.config.access), indent=2))
    written = [KUBECONFIG]
    for name in (lab.env.path.name, FILE_NAME, CA_FILE):
        if (home / name).is_file():
            shutil.copy2(home / name, target / name)  # keeps .env's 0600
            written.append(name)
    if (home / suite.FOLDER).is_dir():
        shutil.copytree(home / suite.FOLDER, target / suite.FOLDER)
        written.append(f"{suite.FOLDER}/")
    return written
