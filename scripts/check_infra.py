"""Check what `apply` installs against Kubernetes' schemas, without a cluster (`make infra`, and CI).

Each pinned chart goes through `helm template` with its values file and the overlay the CLI generates for the
default lab config, with network exposure so Traefik and the ingress objects are in. The objects the CLI builds
itself (the CA, the pages' certificate, the Ingresses) and the plain manifests under infra/ join them, and
kubeconform validates the lot, strictly, against the pinned Kubernetes version and the CRD catalog. Needs helm,
kubeconform and the network: the charts and schemas are downloaded.
"""

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from llm_bonsai.clients.shell import run
from llm_bonsai.config.access import Access
from llm_bonsai.config.host_config import Publish
from llm_bonsai.config.lab_config import LabConfig
from llm_bonsai.config.location import infra_file
from llm_bonsai.core.install import infra, ingress
from llm_bonsai.models.lab import Chart

ACCESS = Access(publish=Publish(domain="192-0-2-1.sslip.io"))  # a documentation address (RFC 5737)
# The Langfuse chart refuses to render unless the cluster serves the ClickHouse operator's CRDs.
CLICKHOUSE_CRDS = ("clickhouse.com/v1alpha1/ClickHouseCluster", "clickhouse.com/v1alpha1/KeeperCluster")
# Its main branch: a pinned commit would lack the schemas of the CRD versions the next chart bump brings.
CRD_CATALOG = "https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json"
MANIFESTS = (*infra.NAMESPACES, infra.POSTGRES, infra.VALKEY, infra.PROMETHEUS)


def template(chart: Chart, overlay: dict[str, Any], api_versions: tuple[str, ...] = ()) -> str:
    """The chart as `Kube.helm_upgrade` installs it: its values file, then the overlay on stdin."""
    args = ["template", chart.release, chart.chart, "--version", chart.version, "-n", chart.namespace]
    if chart.repo:
        args += ["--repo", chart.repo]
    if chart.values:
        args += ["-f", str(infra_file(chart.values))]
    for api_version in api_versions:
        args += ["--api-versions", api_version]
    return run("helm", *args, "-f", "-", stdin=json.dumps(overlay))


def render(out: Path) -> None:
    config = LabConfig()
    releases: list[tuple[str, Chart, dict[str, Any], tuple[str, ...]]] = [
        ("ollama", infra.OLLAMA, infra.ollama_values(config, "none"), ()),
        ("ollama-gpu", infra.OLLAMA, infra.ollama_values(config, "nvidia"), ()),  # a lab host with gpus = "nvidia"
        ("litellm", infra.LITELLM, infra.litellm_values(config), ()),
        ("cert-manager", infra.CERT_MANAGER, {}, ()),
        ("clickhouse-operator", infra.CLICKHOUSE_OPERATOR, {}, ()),
        ("langfuse", infra.LANGFUSE, infra.langfuse_values(ACCESS), CLICKHOUSE_CRDS),
        ("traefik", ingress.TRAEFIK, ingress.traefik_values(), ()),
    ]
    for name, chart, overlay, api_versions in releases:
        (out / f"{name}.yaml").write_text(template(chart, overlay, api_versions))
        print(f"rendered {name}: {chart.chart} {chart.version}")
    built = [
        *ingress.ca_objects(ACCESS),
        ingress.pages_certificate(ACCESS),
        *ingress.ingress_objects(ACCESS, prometheus_password="unused"),  # noqa: S106 (rendered, never applied)
    ]
    (out / "ingress.yaml").write_text("".join(f"---\n{json.dumps(item)}\n" for item in built))


def main() -> int:
    for tool in ("helm", "kubeconform"):
        if shutil.which(tool) is None:
            sys.exit(f"{tool} not found on PATH")
    with tempfile.TemporaryDirectory() as rendered:
        render(Path(rendered))
        kubeconform = [
            "kubeconform", "-strict", "-summary",
            "-kubernetes-version", infra.KUBERNETES_VERSION.removeprefix("v"),
            "-schema-location", "default", "-schema-location", CRD_CATALOG,
            # The strict schemas have none for a CRD, and these are the charts' own; what they define is checked.
            "-skip", "CustomResourceDefinition",
            rendered, *(str(infra_file(manifest)) for manifest in MANIFESTS),
        ]  # fmt: skip
        return subprocess.run(kubeconform, check=False).returncode  # its report goes straight to the terminal


if __name__ == "__main__":
    sys.exit(main())
