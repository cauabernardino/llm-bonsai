"""What `status` makes of the pods, nodes and metrics kubectl returns."""

from typing import Any

import pytest

from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.models import Node, Pod, PodMetrics
from llm_bonsai.status import GIB, assess, capacity_note, memory_cells, memory_total, quantity, unhealthy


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


def by_name(pods: list[Pod], metrics: list[PodMetrics] | None = None) -> dict[str, Any]:
    return {status.component.name: status for status in assess(pods, metrics)}


@pytest.mark.parametrize(
    ("text", "value"),
    [("1536Mi", 1536 * 2**20), ("2Gi", 2 * GIB), ("250m", 0.25), ("6", 6.0), ("123456789n", 0.123456789), ("1k", 1e3)],
)
def test_quantities(text: str, value: float) -> None:
    assert quantity(text) == pytest.approx(value)


def test_a_component_is_its_namespaces_pods_with_its_labels() -> None:
    statuses = by_name(
        [
            pod("valkey-1", "gateway", VALKEY),
            pod("valkey-elsewhere", "default", VALKEY),  # same labels, not the lab's namespace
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
    assert memory_cells(statuses["Valkey"]) == ("192 / 768 MiB", "25%")


def test_memory_without_metrics_or_limits() -> None:
    no_metrics = by_name([pod("valkey-1", "gateway", VALKEY, memory_limit="2Gi")])["Valkey"]
    assert memory_cells(no_metrics) == ("? / 2.0 GiB", "")
    no_limit = by_name([pod("valkey-1", "gateway", VALKEY, memory_limit=None)], [usage("valkey-1", "gateway", "1Gi")])
    assert memory_cells(no_limit["Valkey"]) == ("1.0 GiB, no limit", "")


def test_restarts_add_up_and_an_oom_kill_is_flagged() -> None:
    statuses = by_name(
        [
            pod(
                "valkey-1",
                "gateway",
                VALKEY,
                containerStatuses=[{"restartCount": 3, "lastState": {"terminated": {"reason": "OOMKilled"}}}],
            ),
            pod("valkey-2", "gateway", VALKEY, containerStatuses=[{"restartCount": 1, "lastState": {}}]),
        ]
    )
    assert statuses["Valkey"].restarts == 4 and statuses["Valkey"].oom_killed


def test_the_docker_vms_capacity_is_called_out() -> None:
    def node(cpu: str, memory: str) -> Node:
        return Node.model_validate(
            {"metadata": {"name": "n"}, "status": {"allocatable": {"cpu": cpu, "memory": memory}}}
        )

    assert "the Docker VM's 14 CPUs and 16.6 GiB" in (capacity_note(node("14", "17395116Ki")) or "")
    assert capacity_note(node("6", "14Gi")) is None


def test_the_total_names_the_pods_it_couldnt_count() -> None:
    statuses = assess(
        [pod("valkey-1", "gateway", VALKEY), pod("prometheus-1", "observability", PROMETHEUS)],
        [usage("valkey-1", "gateway", "1Gi")],
    )
    assert (
        memory_total(statuses)
        == "The lab's pods use 1.0 GiB, not counting Prometheus: metrics-server hasn't measured them yet."
    )
