"""How people reach the lab's pages: the lab config's domain and ports, and what the lab host publishes.

The two come from different machines (docs/adr/0003): the workstation's `bonsai.toml` names the domain, and the
lab host's `host.toml` says whether it publishes the lab to the network, recorded in the cluster by `setup
cluster`. Every URL the lab prints or configures is built here, from both.
"""

from dataclasses import dataclass, field

from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import AccessSettings, PageName, Ports, is_ip_address
from llm_bonsai.errors import LabError


@dataclass(frozen=True)
class Access:
    domain: str = "localhost"
    ports: Ports = field(default_factory=Ports)
    publish: Publish | None = None  # None: local exposure, the pages forwarded to this machine by `ui`

    @classmethod
    def of(cls, settings: AccessSettings, publish: Publish | None) -> "Access":
        return cls(domain=settings.domain, ports=settings.ports, publish=publish)

    def __post_init__(self) -> None:
        if self.publish is None:
            return
        where = "the lab host publishes the lab to your network, so [access] domain in bonsai.toml"
        if self.domain == "localhost" or self.domain.endswith(".localhost"):
            raise LabError(
                f"{where} can't be {self.domain}: every machine resolves it to itself. Use a name that resolves "
                "to the lab host on your network."
            )
        if is_ip_address(self.domain):
            dashed = self.domain.replace(".", "-")
            raise LabError(
                f"{where} can't be an IP address: pages are served on langfuse.<domain> and its siblings. "
                f"Use a name, such as {dashed}.sslip.io."
            )

    @property
    def network(self) -> bool:
        return self.publish is not None

    def host(self, page: PageName) -> str:
        """The name the ingress serves a page on, with network exposure."""
        return f"{page}.{self.domain}"

    def url(self, page: PageName, path: str = "") -> str:
        """Where a person opens a page: every URL the lab prints or configures is built here."""
        if self.publish is not None:
            return f"https://{self.host(page)}:{self.publish.https}{path}"
        return f"http://{self.domain}:{getattr(self.ports, page)}{path}"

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
