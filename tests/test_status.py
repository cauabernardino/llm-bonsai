"""What `status` makes of the pods, nodes and metrics kubectl returns."""

import json
from collections.abc import Sequence
from typing import Any, cast

import pytest
from rich.text import Text

from llm_bonsai import __version__
from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.gateway import Gateway
from llm_bonsai.clients.kube import Kube
from llm_bonsai.commands.status import applied_by_line, loaded_line, memory_cells, memory_total, show
from llm_bonsai.config.host_config import Cluster
from llm_bonsai.config.lab_config import LabConfig, ModelGroup
from llm_bonsai.config.location import LabLocation
from llm_bonsai.core.status import (
    GIB,
    ComponentStatus,
    ModelHealth,
    assess,
    capacity_note,
    check_models,
    document,
    pod_warnings,
    quantity,
    snapshot,
    unhealthy,
)
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Event, Node, Pod, PodMetrics
from llm_bonsai.models.ollama import LoadedModel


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

    def __init__(self, pods: list[Pod], context_exists: bool = True, events: Sequence[dict[str, Any]] = ()) -> None:
        super().__init__(LabLocation(home=LabLocation.from_environment().home, kube_context="lab-ctx"))
        self.pods = pods
        self.context_exists = context_exists
        self.events = list(events)

    def require_context(self) -> None:
        if not self.context_exists:
            raise LabError("no kube context 'lab-ctx': create the platform's cluster with `llm-bonsai host up`")

    def kubectl(self, *args: str, namespace: str | None = None, stdin: str | None = None) -> str:
        if "configmap" in args:
            return ""  # a cluster with no record of its lab host
        if "--raw" in args:
            raise LabError("metrics-server isn't there")
        if "events" in args:
            return json.dumps({"items": self.events})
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


def status_of(kube: Kube, models: list[ModelHealth] | None = None) -> bool:
    return show(kube, snapshot(kube), models)


def test_status_passes_when_everything_runs_even_without_metrics() -> None:
    assert status_of(FakeKube(everything_running()))


def test_status_fails_when_a_required_component_has_no_pods() -> None:
    without_valkey = [p for p in everything_running() if p.metadata.labels != VALKEY]
    assert not status_of(FakeKube(without_valkey))


def test_a_missing_context_keeps_its_own_advice() -> None:
    with pytest.raises(LabError, match="host up"):
        status_of(FakeKube([], context_exists=False))


def crashing_valkey() -> Pod:
    return pod(
        "valkey-1",
        "gateway",
        VALKEY,
        ready=False,
        containerStatuses=[
            {
                "name": "valkey",
                "restartCount": 4,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "lastState": {
                    "terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-12-05T10:00:00Z"}
                },
            }
        ],
    )


def event(name: str, reason: str, message: str, seen: str, type_: str = "Warning", **extra: Any) -> dict[str, Any]:
    return {
        "type": type_,
        "reason": reason,
        "message": message,
        "lastTimestamp": seen,
        "involvedObject": {"kind": "Pod", "name": name, "namespace": "gateway"},
        "metadata": {"name": f"{name}.{reason}"},
        **extra,
    }


EVENTS = [
    event("valkey-1", "BackOff", "Back-off restarting failed container [valkey]", "2026-12-05T10:05:00Z", count=12),
    event("valkey-1", "Unhealthy", "Readiness probe failed", "2026-12-05T10:01:00Z"),
    event("valkey-1", "BackOff", "Back-off restarting failed container [valkey]", "2026-12-05T09:00:00Z"),
    event("valkey-1", "Pulled", "Container image already present", "2026-12-05T10:06:00Z", type_="Normal"),
    event("postgres-0", "Unhealthy", "someone else's", "2026-12-05T10:07:00Z"),
]


def test_a_component_that_isnt_ready_shows_its_last_exit_and_latest_warnings(
    capsys: pytest.CaptureFixture[str],
) -> None:
    pods = [p for p in everything_running() if p.metadata.labels != VALKEY] + [crashing_valkey()]
    assert not status_of(FakeKube(pods, events=EVENTS))
    out = capsys.readouterr().out
    assert "Valkey: 0/1 ready, CrashLoopBackOff" in out
    assert "last exit: OOMKilled, exit code 137" in out
    # Its own warnings only, newest first, each once; brackets printed as they are.
    assert out.index("BackOff ×12") < out.index("Unhealthy") and out.count("Back-off restarting") == 1
    assert "[valkey]" in out and "someone else's" not in out and "already present" not in out
    assert "`llm-bonsai logs valkey --previous`" in out


def test_warnings_are_the_latest_few_about_the_components_own_pods() -> None:
    events = [Event.model_validate(e) for e in EVENTS]
    found = pod_warnings(events, [crashing_valkey()])
    assert [(e.reason, e.count) for e in found] == [("BackOff", 12), ("Unhealthy", None)]
    assert pod_warnings(events, []) == ()


def test_an_event_written_through_events_v1_counts_its_repeats_from_its_series() -> None:
    scheduled = Event.model_validate(
        {
            "type": "Warning",
            "reason": "FailedScheduling",
            "eventTime": "2026-12-05T09:00:00.000000Z",
            "series": {"count": 7, "lastObservedTime": "2026-12-05T10:00:00.000000Z"},
            "involvedObject": {"kind": "Pod", "name": "valkey-1", "namespace": "gateway"},
            "metadata": {"name": "e"},
        }
    )
    assert scheduled.times == 7
    assert scheduled.seen is not None and scheduled.seen.hour == 10  # the latest, not the first


def test_a_gateway_that_doesnt_answer_is_each_asked_groups_error_and_status_still_shows() -> None:
    class Down:
        def admin(self) -> Any:
            raise LabError("the gateway didn't answer within 10s (ConnectError)")

    config = LabConfig(
        models=(
            ModelGroup(name="cloud", provider="zai", model="glm-5.3-flash", key="ZAI_API_KEY", kind="chat"),
            *LabConfig().models,
        )
    )
    found = check_models(cast(Gateway, Down()), config)
    assert [(m.group, m.asked) for m in found] == [("cloud", False), ("chat-small", True), ("embed", True)]
    assert found[1].errors == ("the gateway didn't answer: the gateway didn't answer within 10s (ConnectError)",)
    assert not status_of(FakeKube(everything_running()), found)


def test_the_last_exit_is_the_most_recent_container_to_end() -> None:
    older = {"terminated": {"reason": "Error", "exitCode": 1, "finishedAt": "2026-12-05T09:00:00Z"}}
    newer = {"terminated": {"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-12-05T10:00:00Z"}}
    two = pod(
        "p",
        "gateway",
        VALKEY,
        containerStatuses=[{"name": "a", "lastState": older}, {"name": "b", "lastState": newer}],
    )
    ended = by_name([two])["Valkey"].last_exit
    assert ended is not None and (ended.reason, ended.exit_code) == ("OOMKilled", 137)
    assert by_name(everything_running())["Valkey"].last_exit is None


def test_a_model_group_that_doesnt_answer_fails_status_and_a_providers_isnt_asked(
    capsys: pytest.CaptureFixture[str],
) -> None:
    kube = FakeKube(everything_running())
    asked = [ModelHealth("chat-small", asked=True), ModelHealth("cloud", asked=False)]
    assert status_of(kube, asked)
    assert "not asked: a provider's group" in capsys.readouterr().out
    down = [ModelHealth("chat-small", asked=True), ModelHealth("embed", True, ("OllamaException - model not found",))]
    assert not status_of(kube, down)
    assert "model group embed (OllamaException - model not found)" in capsys.readouterr().out


def test_the_json_document_holds_the_same_facts_and_whether_it_is_ready() -> None:
    pods = [p for p in everything_running() if p.metadata.labels != VALKEY] + [crashing_valkey()]
    kube = FakeKube(pods, events=EVENTS)
    doc = document(snapshot(kube), [ModelHealth("embed", True, ("down",)), ModelHealth("cloud", asked=False)])
    json.dumps(doc)  # serialisable as it is
    assert doc["ready"] is False
    assert doc["problems"] == ["Valkey (0/1 ready: CrashLoopBackOff)", "model group embed (down)"]
    components = {c["name"]: c for c in cast(list[dict[str, Any]], doc["components"])}
    valkey = components["Valkey"]
    assert valkey["logs_name"] == "valkey" and components["SeaweedFS (S3)"]["logs_name"] == "seaweedfs-s3"
    assert valkey["last_exit"] == {"reason": "OOMKilled", "exit_code": 137, "finished_at": "2026-12-05T10:00:00+00:00"}
    assert [w["reason"] for w in valkey["warnings"]] == ["BackOff", "Unhealthy"]
    assert components["Postgres"]["warnings"] == []  # only fetched for what isn't ready
    assert doc["models"] == [
        {"group": "embed", "asked": True, "errors": ["down"]},
        {"group": "cloud", "asked": False, "errors": []},
    ]
    assert document(snapshot(FakeKube(everything_running())), None)["models"] is None


def test_a_loaded_model_says_how_much_of_it_is_on_the_gpu() -> None:
    cpu = LoadedModel(name="nomic-embed-text:latest", size=2**29, context_length=2048)
    gpu = LoadedModel(name="qwen2.5:1.5b", size=2**30, size_vram=2**30 * 86 // 100, context_length=4096)
    assert loaded_line([gpu, cpu]) == (
        "Ollama has loaded qwen2.5:1.5b (1.0 GiB, 86% on the GPU, 4,096-token context), "
        "nomic-embed-text:latest (0.5 GiB, 0% on the GPU, 2,048-token context)."
    )


def test_status_says_which_llm_bonsai_applied_the_platform() -> None:
    assert applied_by_line(__version__) == f"llm-bonsai {__version__}"
    assert applied_by_line("0.0.1") == f"llm-bonsai 0.0.1 (this one is {__version__})"
    assert "newer than this one" in applied_by_line("99.0.0") and "uv tool upgrade" in applied_by_line("99.0.0")
    assert "not applied yet" in applied_by_line(None)
