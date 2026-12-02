"""Where the platform runs, as people read it: this machine, or a lab host reached over its Kubernetes API.

A workstation's lab home holds a kubeconfig that `join` wrote; every kubectl and helm call goes through it,
port-forwards included.
"""

from urllib.parse import urlsplit

from llm_bonsai.clients.kube import Kube
from llm_bonsai.config.location import LabLocation


def lab_host(location: LabLocation, api_server: str) -> str:
    """Where the platform runs, as people should read it: this machine, or the lab host and how it's reached."""
    if location.on_lab_host:
        return "this machine"
    host = urlsplit(api_server).hostname or api_server
    return f"{host}, reached remotely through its Kubernetes API at {api_server} ({location.kubeconfig})"


def describe_lab_host(kube: Kube) -> str:
    return lab_host(kube.location, "" if kube.location.on_lab_host else kube.api_server())
