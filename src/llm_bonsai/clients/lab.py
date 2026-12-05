"""The `Lab`: the clients one command talks to, built once per command and closed when it ends."""

from functools import cached_property
from types import TracebackType

from llm_bonsai.clients.credentials import Credentials
from llm_bonsai.clients.gateway import Gateway
from llm_bonsai.clients.kube import Kube
from llm_bonsai.clients.langfuse import Langfuse
from llm_bonsai.clients.ollama import Ollama
from llm_bonsai.clients.tunnels import Tunnels
from llm_bonsai.config import host_config as host_file
from llm_bonsai.config import lab_config
from llm_bonsai.config.access import Access
from llm_bonsai.config.location import LabLocation


class Lab:
    """Building one touches nothing: port-forwards open only when a client first needs them."""

    def __init__(self, location: LabLocation) -> None:
        self.location = location
        self.kube = Kube(location)
        self.credentials = Credentials(self.kube)
        self.tunnels = Tunnels(self.kube)
        self.gateway = Gateway(self.tunnels, self.kube, self.credentials)
        self.ollama = Ollama(self.tunnels)

    @cached_property
    def config(self) -> lab_config.LabConfig:
        """Read on first use, so a broken bonsai.toml doesn't stand in the way of `teardown` or `config init`."""
        return lab_config.load(self.location.home)

    @cached_property
    def host_config(self) -> host_file.HostConfig:
        """This machine's host.toml: only meaningful on the lab host (`host up`, `host check`)."""
        return host_file.load(self.location.home)

    @cached_property
    def host_facts(self) -> host_file.HostSettings | None:
        """What the lab host's cluster runs and publishes, as `host up` recorded it; None before that.
        A cluster read, cached for the command."""
        return host_file.read_facts(self.kube.configmap_data)

    @cached_property
    def access(self) -> Access:
        """How people reach the platform's pages: what the lab host publishes, or `ui`'s local ports."""
        facts = self.host_facts
        return Access(self.config.ports, facts.publish if facts else None)

    @cached_property
    def langfuse(self) -> Langfuse:
        return Langfuse(self.tunnels, self.credentials, self.access.langfuse_url)

    def close(self) -> None:
        try:
            if "langfuse" in self.__dict__:  # only if a command used it
                self.langfuse.close()  # flushes the SDK, so it must go before the port-forward it sends through
        finally:
            self.tunnels.close()

    def __enter__(self) -> "Lab":
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.close()
