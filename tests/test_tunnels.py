from pathlib import Path

import httpx
import pytest

from llm_bonsai.catalog import GATEWAY, LANGFUSE
from llm_bonsai.clients import tunnels
from llm_bonsai.clients.lab import Lab
from llm_bonsai.config.location import LabLocation
from llm_bonsai.models.lab import Service


class FakeForward:
    def __init__(self, kube: object, service: Service, local_port: int | None = None) -> None:
        self.service, self.local_port, self.closed = service, local_port or 1, False

    def open(self) -> None: ...

    def close(self) -> None:
        self.closed = True
        if self.service == GATEWAY:
            raise KeyboardInterrupt  # a second Ctrl-C while it waits for kubectl to exit


def fake_forwards(monkeypatch: pytest.MonkeyPatch) -> list[FakeForward]:
    made: list[FakeForward] = []

    def forward(kube: object, service: Service, local_port: int | None = None) -> FakeForward:
        made.append(FakeForward(kube, service, local_port))
        return made[-1]

    monkeypatch.setattr(tunnels, "PortForward", forward)
    return made


def test_every_port_forward_closes_even_when_closing_one_is_interrupted(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = fake_forwards(monkeypatch)
    lab = Lab(LabLocation(home=Path("/nonexistent"), kube_context="lab-ctx"))
    lab.tunnels.forward(LANGFUSE)
    lab.tunnels.forward(GATEWAY)  # the last opened is the first closed
    with pytest.raises(KeyboardInterrupt):
        lab.close()
    assert len(opened) == 2 and all(forward.closed for forward in opened)


def test_the_port_forwards_close_even_when_flushing_langfuse_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = fake_forwards(monkeypatch)
    lab = Lab(LabLocation(home=Path("/nonexistent"), kube_context="lab-ctx"))
    lab.tunnels.forward(LANGFUSE)

    class Failing:
        def close(self) -> None:
            raise httpx.ConnectError("refused")

    lab.__dict__["langfuse"] = Failing()  # as if a command had used it
    with pytest.raises(httpx.ConnectError):
        lab.close()
    assert opened[0].closed
