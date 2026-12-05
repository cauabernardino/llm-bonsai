"""What `logs` reads: a component's pods, as `status` lists them, and the containers in them that restarted."""

from collections.abc import Sequence

from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.core.status import installed_by
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import ContainerStatus, Pod
from llm_bonsai.models.lab import Component


def find(name: str) -> Component:
    for component in COMPONENTS:
        if component.slug == name.lower():
            return component
    raise LabError(f"no component {name!r}; one of {', '.join(component.slug for component in COMPONENTS)}")


def pods_of(kube: Kube, component: Component) -> list[Pod]:
    listed = kube.kubectl_json("get", "pods", "-l", component.selector, namespace=component.namespace)["items"]
    pods = sorted((Pod.model_validate(pod) for pod in listed), key=lambda pod: pod.name)
    if not pods:
        raise LabError(f"{component.name} has no pods; {installed_by(component.step)} installs it")
    return pods


def current_args(component: Component, pods: Sequence[Pod], follow: bool, tail: int) -> list[str]:
    """`kubectl logs` for what every container of the component's pods prints, each line prefixed with its pod and
    container when there's more than one. By selector, as one stream, so --follow sees them all. A pod with nothing
    to read, an evicted one or one still pulling its image, gets an error line instead of ending the rest."""
    containers = sum(len(pod.spec.init_containers) + len(pod.spec.containers) for pod in pods)  # what kubectl reads
    args = ["logs", "-l", component.selector, "--all-containers", "--ignore-errors", f"--tail={tail}"]
    args.append(f"--max-log-requests={max(containers, 5)}")  # kubectl's limit on streams it follows at once
    if containers > 1:
        args.append("--prefix")
    if follow:
        args.append("--follow")
    return args


def restarted(pods: Sequence[Pod]) -> list[tuple[Pod, ContainerStatus]]:
    """The containers that ran before and ended, whose earlier output `kubectl logs --previous` still has."""
    return [
        (pod, container)
        for pod in pods
        for container in pod.status.containers
        if container.restart_count and container.last_state.terminated is not None
    ]
