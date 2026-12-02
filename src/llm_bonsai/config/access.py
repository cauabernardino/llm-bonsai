"""How people reach the platform's pages: what the lab host publishes, or `ui`'s local ports.

The two come from different machines (docs/adr/0003): the lab host's `host.toml` says whether it publishes
the platform to the network, and on which name, recorded in the cluster by `setup cluster`; the workstation's
`bonsai.toml` holds the local ports `ui` forwards to otherwise. Every URL the platform prints or configures is
built here.
"""

from dataclasses import dataclass, field

from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import PageName, Ports
from llm_bonsai.errors import LabError


@dataclass(frozen=True)
class Access:
    ports: Ports = field(default_factory=Ports)
    publish: Publish | None = None  # None: local exposure, the pages forwarded to this machine by `ui`

    @property
    def network(self) -> bool:
        return self.publish is not None

    @property
    def ui_first(self) -> str:
        """What a link to a page needs before it opens: `ui` serves the pages with local exposure only."""
        return "" if self.network else " (`llm-bonsai ui` first)"

    @property
    def domain(self) -> str:
        return self.publish.domain if self.publish is not None else "localhost"

    def host(self, page: PageName) -> str:
        """The name the ingress serves a page on, with network exposure."""
        return f"{page}.{self.domain}"

    def url(self, page: PageName, path: str = "") -> str:
        """Where a person opens a page: every URL the platform prints or configures is built here."""
        if self.publish is not None:
            return f"https://{self.host(page)}:{self.publish.https}{path}"
        return f"http://localhost:{getattr(self.ports, page)}{path}"

    @property
    def langfuse_url(self) -> str:
        """Also Langfuse's NEXTAUTH_URL: it only accepts logins on this exact URL."""
        return self.url("langfuse")

    @property
    def kubernetes_url(self) -> str:
        """The Kubernetes API as other machines reach it; only meaningful with network exposure."""
        if self.publish is None:
            raise LabError("the lab host publishes nothing to the network: add [publish] to its host.toml")
        return f"https://{self.domain}:{self.publish.kubernetes}"
