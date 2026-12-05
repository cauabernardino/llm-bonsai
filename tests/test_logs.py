"""How `logs` finds a component's pods and what it asks kubectl for."""

from collections.abc import Mapping

import httpx
import pytest

from llm_bonsai.catalog import COMPONENTS
from llm_bonsai.clients.gateway import GatewayAdmin
from llm_bonsai.core.logs import current_args, find, restarted, slug
from llm_bonsai.errors import LabError
from llm_bonsai.models.kube import Pod


def test_every_component_has_its_own_name_for_logs() -> None:
    names = [slug(component) for component in COMPONENTS]
    assert len(set(names)) == len(names)
    assert {"litellm", "langfuse-web", "seaweedfs-s3", "clickhouse-keeper", "cert-manager"} <= set(names)
    assert find("LiteLLM").name == "LiteLLM"  # any case


def test_an_unknown_component_lists_the_names_there_are() -> None:
    with pytest.raises(LabError, match=r"no component 'gateway'; one of coredns, .*litellm"):
        find("gateway")


def a_pod(name: str, containers: list[dict[str, object]]) -> Pod:
    return Pod.model_validate({"metadata": {"name": name}, "status": {"containerStatuses": containers}})


def test_logs_read_every_container_by_selector_and_say_where_lines_come_from_when_there_are_several() -> None:
    litellm = find("litellm")
    one = [a_pod("litellm-1", [{"name": "litellm"}])]
    assert current_args(litellm, one, follow=False, tail=-1) == [
        "logs", "-l", litellm.selector, "--all-containers", "--tail=-1", "--max-log-requests=5",
    ]  # fmt: skip
    many = [a_pod(f"cm-{i}", [{"name": "c"}, {"name": "d"}]) for i in range(4)]
    args = current_args(find("cert-manager"), many, follow=True, tail=50)
    assert "--prefix" in args and "--follow" in args and "--tail=50" in args and "--max-log-requests=8" in args


def test_previous_logs_are_those_of_containers_that_restarted_after_ending() -> None:
    ended = {"terminated": {"reason": "Error", "exitCode": 1}}
    pods = [
        a_pod("a", [{"name": "init", "restartCount": 0}, {"name": "app", "restartCount": 2, "lastState": ended}]),
        a_pod("b", [{"name": "app", "restartCount": 0}]),
    ]
    assert [(pod.name, container.name) for pod, container in restarted(pods)] == [("a", "app")]


def health(status: int, body: Mapping[str, object]) -> list[str]:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health" and request.url.params["model"] == "embed"
        return httpx.Response(status, json=body)

    with httpx.Client(base_url="http://gateway", transport=httpx.MockTransport(answer)) as http:
        return GatewayAdmin(http).model_health("embed")


def test_a_model_group_answers_when_one_of_its_deployments_did() -> None:
    assert (
        health(
            200, {"healthy_count": 1, "unhealthy_count": 0, "healthy_endpoints": [{"model": "ollama/nomic-embed-text"}]}
        )
        == []
    )


def test_a_model_group_that_doesnt_answer_says_why_on_one_line() -> None:
    body = {"healthy_count": 0, "unhealthy_endpoints": [{"error": "litellm.BadRequestError:\n  does not support"}]}
    assert health(503, body) == ["litellm.BadRequestError: does not support"]
    assert health(200, {"healthy_count": 0, "unhealthy_endpoints": []}) == ["the gateway has no deployment for it"]
    with pytest.raises(httpx.HTTPStatusError):
        health(401, {"error": "no key"})
