"""The `Lab`: everything a command talks to, built once per command and closed when it ends."""

from functools import cached_property
from types import TracebackType

import typer

from llm_bonsai.clients.gateway import Gateway
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.langfuse import Langfuse
from llm_bonsai.clients.tunnels import Tunnels
from llm_bonsai.commands.setup.infra import Installer
from llm_bonsai.config import lab_config
from llm_bonsai.config.location import LabLocation


class Lab:
    """Building one touches nothing: port-forwards open only when a client first needs them."""

    def __init__(self, location: LabLocation) -> None:
        self.location = location
        self.env = location.env
        self.kube = Kube(location)
        self.tunnels = Tunnels(self.kube)
        self.gateway = Gateway(self.tunnels, self.kube, self.env)
        self.installer = Installer(self.kube, self.env)

    @cached_property
    def config(self) -> lab_config.LabConfig:
        """Read on first use, so a broken bonsai.toml doesn't stand in the way of `teardown` or `config init`."""
        return lab_config.load(self.location.home)

    @cached_property
    def langfuse(self) -> Langfuse:
        return Langfuse(self.tunnels, self.env, self.config.access.langfuse_url)

    @classmethod
    def of(cls, ctx: typer.Context) -> "Lab":
        """The Lab the root command put on the context."""
        lab = ctx.find_object(cls)
        if lab is None:
            raise RuntimeError("no Lab on the context; commands must run under the root `llm-bonsai` app")
        return lab

    def close(self) -> None:
        if "langfuse" in self.__dict__:  # only if a command used it
            self.langfuse.close()  # flushes the SDK, so it must go before the port-forward it sends through
        self.tunnels.close()

    def __enter__(self) -> "Lab":
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.close()
