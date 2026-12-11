"""overlay.yaml: links written by people, which win over detection.

    links:                      # add a link; replaces detected links of the same kind from that symbol
      - repo: checkout
        symbol: services/checkout/app.py::reserve_items
        kind: CALLS_HTTP
        to: "http:POST /stock/reserve"
        note: base URL comes from an env var, so the detector saw only "/reserve"
    suppress:                   # remove a detected link that is wrong
      - repo: checkout
        symbol: services/checkout/app.py::health_check
        kind: CALLS_HTTP
        to: "http:GET /health"

`to` is an interface id: "http:<METHOD> <path>", "topic:<name>" or "db:<name>".
Applied when a release is indexed, so after editing it, re-sync with ?reindex=true.
"""

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from rca.code.links.detect import database, http_route, topic
from rca.code.parsers.records import InterfaceRecord, LinkKind, LinkRecord, ParseResult, Provenance


class OverlayError(Exception):
    """overlay.yaml is not valid; the message says where."""


def interface_from_uid(uid: str) -> InterfaceRecord:
    kind, _, rest = uid.partition(":")
    if kind == "http":
        method, _, path = rest.partition(" ")
        if method.lower() not in {"get", "post", "put", "patch", "delete", "head", "options"} or not path:
            raise ValueError(f"expected 'http:<METHOD> <path>', got {uid!r}")
        return http_route(method, path)
    if kind == "topic" and rest:
        return topic(rest)
    if kind == "db" and rest:
        return database(rest)
    raise ValueError(f"expected 'http:<METHOD> <path>', 'topic:<name>' or 'db:<name>', got {uid!r}")


class OverlayLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    symbol: str
    kind: LinkKind
    to: str
    note: str = ""

    @field_validator("to")
    @classmethod
    def _valid_to(cls, value: str) -> str:
        return interface_from_uid(value).uid  # normalized, e.g. "/orders/{id}/" -> "/orders/{}"


class Overlay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    links: list[OverlayLink] = Field(default_factory=list)
    suppress: list[OverlayLink] = Field(default_factory=list)


def load_overlay(path: Path | None) -> Overlay:
    if path is None or not path.exists():
        return Overlay()
    try:
        data = yaml.safe_load(path.read_text()) or {}
        return Overlay.model_validate(data)
    except (yaml.YAMLError, ValidationError) as e:
        raise OverlayError(f"{path.name} is invalid: {e}") from None


def apply_overlay(repo_name: str, result: ParseResult, overlay: Overlay) -> list[str]:
    """Apply the rows for this repo to result.links / result.interfaces. Returns warnings (rows
    naming a symbol this release doesn't have)."""
    symbols = {n.qualname for n in result.nodes}
    links = {(link.kind, link.symbol, link.interface): link for link in result.links}
    interfaces = {i.uid: i for i in result.interfaces}
    warnings: list[str] = []

    for row in overlay.suppress:
        if row.repo == repo_name:
            links.pop((row.kind, row.symbol, row.to), None)
    for row in overlay.links:
        if row.repo != repo_name:
            continue
        if row.symbol not in symbols:
            warnings.append(f"overlay: {row.symbol} is not in this release of {repo_name}")
            continue
        for key in [k for k in links if k[0] is row.kind and k[1] == row.symbol]:
            del links[key]  # curated wins over whatever was detected for this symbol and kind
        interface = interface_from_uid(row.to)
        interfaces[interface.uid] = interface
        links[(row.kind, row.symbol, interface.uid)] = LinkRecord(
            row.kind, row.symbol, interface.uid, 1.0, Provenance.CURATED, f"overlay.yaml: {row.note}".rstrip(": "))

    used = {link.interface for link in links.values()}
    result.links = list(links.values())
    result.interfaces = [i for uid, i in interfaces.items() if uid in used]
    result.sort()
    return warnings
