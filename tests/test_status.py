"""What `status` makes of the pods, nodes and metrics kubectl returns."""

import json
from typing import Any

import pytest
from rich.text import Text

from llm_bonsai import __version__
from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.kube import Kube
from llm_bonsai.commands.status import applied_by_line, memory_cells, memory_total, show
from llm_bonsai.config.host_config import Cluster
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core.status import GIB, ComponentStatus, assess, capacity_note, quantity, unhealthy
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Node, Pod, PodMetrics


def pod(
    name: str,
    namespace: str,
    labels: dict[str, str],
    ready: bool = True,
    memory_limit: str | None = "512Mi",
    **status: Any,
) -> Pod:
    return Pod.model_validate(
        {
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {"containers": [{"resources": {"limits": {"memory": memory_limit} if memory_limit else {}}}]},
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                **status,
            },
        }
    )


def usage(name: str, namespace: str, memory: str) -> PodMetrics:
    return PodMetrics.model_validate(
        {"metadata": {"name": name, "namespace": namespace}, "containers": [{"usage": {"memory": memory}}]}
    )


VALKEY = {"app": "valkey"}
PROMETHEUS = {"app": "prometheus"}


def by_name(pods: list[Pod], metrics: list[PodMetrics] | None = None) -> dict[str, ComponentStatus]:
    return {status.component.name: status for status in assess(pods, metrics)}


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("1536Mi", 1536 * 2**20),
        ("2Gi", 2 * GIB),
        ("250m", 0.25),
        ("6", 6.0),
        ("123456789n", 0.123456789),
        ("1k", 1e3),
        ("1e9", 1e9),
        ("+1.5E3", 1500.0),
        ("1Pi", 2**50),
        ("1E", 1e18),
    ],
)
def test_quantities(text: str, value: float) -> None:
    assert quantity(text) == pytest.approx(value)


@pytest.mark.parametrize("text", [None, "", "lots", "1Qi", "-"])
def test_what_isnt_a_quantity_is_unknown_rather_than_an_error(text: str | None) -> None:
    assert quantity(text) is None


def test_a_component_is_its_namespaces_pods_with_its_labels() -> None:
    statuses = by_name(
        [
            pod("valkey-1", "gateway", VALKEY),
            pod("valkey-elsewhere", "default", VALKEY),  # same labels, not the platform's namespace
            pod("valkey-old", "gateway", VALKEY, ready=False, phase="Succeeded"),  # a finished Job pod
        ]
    )
    assert [p.name for p in statuses["Valkey"].pods] == ["valkey-1"]
    assert statuses["Valkey"].healthy


def test_missing_required_components_are_unhealthy_and_a_missing_optional_one_is_not() -> None:
    names = {s.component.name for s in unhealthy(assess([], None))}
    assert names == {c.name for c in COMPONENTS if c.required} and "Prometheus" not in names


def test_an_installed_optional_component_that_isnt_ready_is_unhealthy() -> None:
    statuses = assess([pod("prometheus-1", "observability", PROMETHEUS, ready=False)], None)
    assert [s.component.name for s in unhealthy(statuses) if s.pods] == ["Prometheus"]


def test_memory_against_the_limit_in_the_limits_unit() -> None:
    statuses = by_name(
        [pod("valkey-1", "gateway", VALKEY, memory_limit="256Mi"), pod("valkey-2", "gateway", VALKEY)],
        [usage("valkey-1", "gateway", "64Mi"), usage("valkey-2", "gateway", "128Mi")],
    )
    assert memory_cells(statuses["Valkey"]) == ("192 / 768 MiB", Text("25%"))


def test_memory_without_metrics_or_limits() -> None:
    no_metrics = by_name([pod("valkey-1", "gateway", VALKEY, memory_limit="2Gi")])["Valkey"]
    assert memory_cells(no_metrics) == ("? / 2.0 GiB", Text(""))
    no_limit = by_name([pod("valkey-1", "gateway", VALKEY, memory_limit=None)], [usage("valkey-1", "gateway", "20Mi")])
    assert memory_cells(no_limit["Valkey"]) == ("20 MiB, no limit", Text(""))
    near = by_name([pod("valkey-1", "gateway", VALKEY)], [usage("valkey-1", "gateway", "500Mi")])
    assert memory_cells(near["Valkey"])[1].style == "bold yellow"


def test_restarts_add_up_init_containers_included_and_an_oom_kill_is_flagged() -> None:
    statuses = by_name(
        [
            pod(
                "valkey-1",
                "gateway",
                VALKEY,
                containerStatuses=[{"restartCount": 3, "lastState": {"terminated": {"reason": "OOMKilled"}}}],
            ),
            pod(
                "valkey-2",
                "gateway",
                VALKEY,
                initContainerStatuses=[{"restartCount": 2}],
                containerStatuses=[{"restartCount": 1, "lastState": {}}],
            ),
        ]
    )
    assert statuses["Valkey"].restarts == 6 and statuses["Valkey"].last_oom_killed


def test_the_docker_vms_capacity_is_called_out() -> None:
    def node(cpu: str, memory: str) -> Node:
        return Node.model_validate(
            {"metadata": {"name": "n"}, "status": {"allocatable": {"cpu": cpu, "memory": memory}}}
        )

    cluster = Cluster()
    assert "The node reports 14 CPUs and 16.6 GiB, the Docker host's" in (
        capacity_note(node("14", "17395116Ki"), cluster) or ""
    )
    assert capacity_note(node("6", "14Gi"), cluster) is None
    assert capacity_note(node("8", "15Gi"), Cluster(cpus=8, memory_gib=15)) is None  # what host.toml gave it


def test_the_total_names_the_pods_it_couldnt_count() -> None:
    statuses = assess(
        [pod("valkey-1", "gateway", VALKEY), pod("prometheus-1", "observability", PROMETHEUS)],
        [usage("valkey-1", "gateway", "1Gi")],
    )
    assert (
        memory_total(statuses)
        == "The platform's pods use 1.0 GiB, not counting Prometheus: metrics-server hasn't measured them yet."
    )


def test_a_failed_pod_is_kept_apart_from_the_running_ones() -> None:
    statuses = by_name(
        [
            pod("valkey-1", "gateway", VALKEY),
            pod("valkey-old", "gateway", VALKEY, ready=False, phase="Failed", reason="Evicted"),
        ]
    )
    valkey = statuses["Valkey"]
    assert valkey.healthy and [p.name for p in valkey.failed] == ["valkey-old"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ({"initContainerStatuses": [{"state": {"waiting": {"reason": "Init:Error"}}}]}, "Init:Error"),
        ({"containerStatuses": [{"state": {"waiting": {"reason": "CrashLoopBackOff"}}}]}, "CrashLoopBackOff"),
        (
            {
                "initContainerStatuses": [{"state": {"terminated": {"reason": "Completed", "exitCode": 0}}}],
                "containerStatuses": [{"state": {"waiting": {"reason": "CrashLoopBackOff"}}}],
            },
            "CrashLoopBackOff",  # not the init container that finished
        ),
        (
            {
                "phase": "Pending",
                "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable"}],
            },
            "Unschedulable",
        ),
        ({"phase": "Pending", "conditions": []}, "Pending"),
    ],
)
def test_a_pod_that_isnt_ready_says_why(status: dict[str, Any], reason: str) -> None:
    broken = pod("valkey-1", "gateway", VALKEY, ready=False)
    broken = Pod.model_validate({**broken.model_dump(by_alias=True), "status": status})
    assert by_name([broken])["Valkey"].why_not_ready() == reason


class FakeKube(Kube):
    """Canned kubectl answers: the platform is the given pods on one Ready node, metrics-server down."""

    def __init__(self, pods: list[Pod], context_exists: bool = True) -> None:
        super().__init__(LabLocation(home=LabLocation.from_environment().home, kube_context="lab-ctx"))
        self.pods = pods
        self.context_exists = context_exists

    def require_context(self) -> None:
        if not self.context_exists:
            raise LabError("no kube context 'lab-ctx': create the platform's cluster with `llm-bonsai host up`")

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        if "configmap" in args:
            return ""  # a cluster with no record of its lab host
        if "--raw" in args:
            raise LabError("metrics-server isn't there")
        if "nodes" in args:
            node = {"metadata": {"name": "n"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
            return json.dumps({"items": [node]})
        return json.dumps({"items": [p.model_dump(by_alias=True, mode="json") for p in self.pods]})


def everything_running() -> list[Pod]:
    found: list[Pod] = []
    for i, component in enumerate(COMPONENTS):
        labels = dict(pair.split("=", 1) for pair in component.selector.split(","))
        found.append(pod(f"pod-{i}", component.namespace, labels))
    return found


def test_status_passes_when_everything_runs_even_without_metrics() -> None:
    assert show(FakeKube(everything_running()))


def test_status_fails_when_a_required_component_has_no_pods() -> None:
    without_valkey = [p for p in everything_running() if p.metadata.labels != VALKEY]
    assert not show(FakeKube(without_valkey))


def test_a_missing_context_keeps_its_own_advice() -> None:
    with pytest.raises(LabError, match="host up"):
        show(FakeKube([], context_exists=False))


def test_status_says_which_llm_bonsai_applied_the_platform() -> None:
    assert applied_by_line(__version__) == f"llm-bonsai {__version__}"
    assert applied_by_line("0.0.1") == f"llm-bonsai 0.0.1 (this one is {__version__})"
    assert "newer than this one" in applied_by_line("99.0.0") and "uv tool upgrade" in applied_by_line("99.0.0")
    assert "not applied yet" in applied_by_line(None)
