"""Find cross-service links in a parsed checkout.

- HTTP routes a service serves: from the parser's endpoints (Spring @*Mapping, FastAPI routes).
- HTTP calls: Python httpx/requests-style `x.get("/path")`, `x.post(f"{BASE}/path")`;
  Java RestTemplate `getForObject("http://svc/path")`, `exchange("...", HttpMethod.X)` and
  WebClient `.get().uri("/path")`.
- Kafka: Python `producer.send("topic")`, `KafkaConsumer("topic")`; Java `kafkaTemplate.send("topic")`,
  `@KafkaListener(topics = "topic")`.
- Databases: Python `create_engine("postgresql://.../db")`; Spring Data repository interfaces,
  linked to the database named by `spring.datasource.url`.

All of this is pattern matching, so every detected link has provenance "inferred" (except routes
read from the parser's endpoints: "parsed"), a confidence below 1, and the evidence it came from.
Paths are normalized so both sides meet: "/orders/{order_id}/" and "/orders/{id}" -> "/orders/{}".
"""

import ast
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlparse

from rca.code.parsers import python_extras
from rca.code.parsers.records import (
    InterfaceKind,
    InterfaceRecord,
    LinkKind,
    LinkRecord,
    NodeRecord,
    ParseResult,
    Provenance,
    RelKind,
    SymbolKind,
)

HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "options"}
PRODUCER_METHODS = {"send", "send_and_wait", "produce"}
CONSUMER_CLASSES = {"KafkaConsumer", "AIOKafkaConsumer"}
ENGINE_FACTORIES = {"create_engine", "create_async_engine"}
CALL_CONFIDENCE = 0.8  # a literal path
TEMPLATE_CONFIDENCE = 0.6  # a path with placeholders, or a base URL we couldn't see
DB_CONFIDENCE = 0.6
FUNCTION_KINDS = (SymbolKind.FUNCTION, SymbolKind.TEST)


def normalize_path(path: str) -> str:
    path = path.split("?", 1)[0].split("#", 1)[0]
    path = re.sub(r"\{[^}]*\}", "{}", path)
    path = re.sub(r"/{2,}", "/", "/" + path.lstrip("/"))
    return path.rstrip("/") or "/"


def url_path(url: str) -> str | None:
    """"http://inventory:8000/stock/{}" -> "/stock/{}"; "{}/stock" -> "/stock" (a base URL we
    can't see); "/stock" -> "/stock"; anything else -> None."""
    if "://" in url:
        rest = url.split("://", 1)[1]
        return normalize_path("/" + rest.split("/", 1)[1]) if "/" in rest else "/"
    if url.startswith("{}/"):
        return normalize_path(url[2:])
    if url.startswith("/"):
        return normalize_path(url)
    return None


def http_route(method: str, path: str) -> InterfaceRecord:
    name = f"{method.upper()} {normalize_path(path)}"
    return InterfaceRecord(InterfaceKind.HTTP_ROUTE, f"http:{name}", name)


def topic(name: str) -> InterfaceRecord:
    return InterfaceRecord(InterfaceKind.TOPIC, f"topic:{name}", name)


def database(name: str) -> InterfaceRecord:
    return InterfaceRecord(InterfaceKind.DATABASE, f"db:{name}", name)


class _Links:
    def __init__(self, result: ParseResult) -> None:
        self.interfaces: dict[str, InterfaceRecord] = {}
        self.links: dict[tuple[LinkKind, str, str], LinkRecord] = {}
        self.functions: dict[str, list[NodeRecord]] = {}
        self.files: dict[str, NodeRecord] = {}
        for node in result.nodes:
            if node.kind in FUNCTION_KINDS:
                self.functions.setdefault(node.path, []).append(node)
            elif node.kind is SymbolKind.FILE:
                self.files[node.path] = node

    def add(self, kind: LinkKind, symbol: str, interface: InterfaceRecord, confidence: float,
            provenance: Provenance, evidence: str) -> None:
        self.interfaces[interface.uid] = interface
        key = (kind, symbol, interface.uid)
        old = self.links.get(key)
        if old is None or confidence > old.confidence:
            self.links[key] = LinkRecord(kind, symbol, interface.uid, confidence, provenance, evidence)

    def enclosing(self, path: str, line: int, *, lookahead: int = 0) -> str | None:
        """The innermost function containing `line` (or, with lookahead, starting just below it,
        for an annotation above a method); else the file itself."""
        candidates = [f for f in self.functions.get(path, []) if f.start_line <= line <= f.end_line]
        if candidates:
            return min(candidates, key=lambda f: f.end_line - f.start_line).qualname
        below = [f for f in self.functions.get(path, []) if 0 < f.start_line - line <= lookahead]
        if below:
            return min(below, key=lambda f: f.start_line).qualname
        file = self.files.get(path)
        return file.qualname if file else None


def detect_links(checkout: Path, result: ParseResult) -> None:
    """Fill result.interfaces and result.links (replacing what was there)."""
    found = _Links(result)
    _routes_from_endpoints(found, result)
    for path in sorted(found.files):
        text = _read(checkout / path)
        if text is None:
            continue
        if path.endswith(".py"):
            _python(found, path, text)
        elif path.endswith((".java", ".kt")):
            _jvm(found, path, text)
    _spring_datasources(found, checkout, result)
    result.interfaces = list(found.interfaces.values())
    result.links = list(found.links.values())
    result.sort()


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _routes_from_endpoints(found: _Links, result: ParseResult) -> None:
    endpoints = {n.qualname: n for n in result.nodes if n.kind is SymbolKind.ENDPOINT}
    for e in result.edges:
        endpoint = endpoints.get(e.dst)
        if e.kind is RelKind.HANDLES and endpoint is not None:
            method, route = str(endpoint.attrs.get("method", "")), str(endpoint.attrs.get("route", ""))
            if method and route and method != "ANY":
                found.add(LinkKind.HANDLED_BY, e.src, http_route(method, route), 1.0, Provenance.PARSED,
                          f"{endpoint.attrs.get('framework', 'route')} {method} {route} at {endpoint.path}:"
                          f"{endpoint.start_line}")


# --- Python ------------------------------------------------------------------------------------

def _template(node: ast.expr) -> str | None:
    """A string literal, f-string or "BASE + '/x'" as text with "{}" for the parts we can't see."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
                       for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _template(node.left), _template(node.right)
        return (left if left is not None else "{}") + (right if right is not None else "{}")
    return None


def _owner_name(func: ast.Attribute) -> str:
    owner = func.value
    if isinstance(owner, ast.Name):
        return owner.id
    if isinstance(owner, ast.Attribute):
        return owner.attr
    return ""


def _python(found: _Links, path: str, text: str) -> None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return
    facts = python_extras.analyze(text)
    route_owners = set(facts.router_names) if facts else set()
    decorators = {id(d) for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
                  for d in node.decorator_list}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in decorators:
            continue
        func = node.func
        where = f"{path}:{node.lineno}"
        if isinstance(func, ast.Attribute):
            owner = _owner_name(func)
            if func.attr in HTTP_VERBS | {"request"} and owner not in route_owners:
                _python_http_call(found, path, node, func.attr, owner, where)
            elif func.attr in PRODUCER_METHODS and "producer" in owner.lower() and node.args:
                name = _template(node.args[0])
                symbol = found.enclosing(path, node.lineno)
                if name and "{}" not in name and symbol:
                    found.add(LinkKind.PRODUCES, symbol, topic(name), CALL_CONFIDENCE, Provenance.INFERRED,
                              f"{owner}.{func.attr}({name!r}) at {where}")
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if name in CONSUMER_CLASSES:
            symbol = found.enclosing(path, node.lineno)
            for arg in node.args:
                topic_name = _template(arg)
                if topic_name and "{}" not in topic_name and symbol:
                    found.add(LinkKind.CONSUMED_BY, symbol, topic(topic_name), CALL_CONFIDENCE, Provenance.INFERRED,
                              f"{name}({topic_name!r}) at {where}")
        elif name in ENGINE_FACTORIES and node.args:
            url = _template(node.args[0])
            db = _db_name_from_url(url) if url else None
            symbol = found.enclosing(path, node.lineno)
            if db and symbol:
                for kind in (LinkKind.READS, LinkKind.WRITES):
                    found.add(kind, symbol, database(db), DB_CONFIDENCE, Provenance.INFERRED,
                              f"{name}(...{db}) at {where}")


def _python_http_call(found: _Links, path: str, node: ast.Call, verb: str, owner: str, where: str) -> None:
    args = list(node.args)
    if verb == "request":
        if len(args) < 2 or not (isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)):
            return
        verb, args = args[0].value.lower(), args[1:]
    if verb not in HTTP_VERBS:
        return
    url_arg = args[0] if args else next((k.value for k in node.keywords if k.arg == "url"), None)
    template = _template(url_arg) if url_arg is not None else None
    route_path = url_path(template) if template else None
    symbol = found.enclosing(path, node.lineno)
    if route_path is None or symbol is None:
        return
    confidence = CALL_CONFIDENCE if template and "{}" not in template else TEMPLATE_CONFIDENCE
    found.add(LinkKind.CALLS_HTTP, symbol, http_route(verb, route_path), confidence, Provenance.INFERRED,
              f"{owner}.{verb}({template!r}) at {where}")


def _db_name_from_url(url: str) -> str | None:
    """"postgresql+asyncpg://u:p@host/shop" -> "shop"; "jdbc:mysql://localhost/petclinic" -> "petclinic"."""
    url = url.removeprefix("jdbc:")
    if "://" not in url:
        return None
    name = urlparse(url).path.lstrip("/").split("/")[0].split("?")[0]
    return name if re.fullmatch(r"[A-Za-z0-9_.-]+", name or "") else None


# --- Java / Kotlin (regex) ---------------------------------------------------------------------

REST_TEMPLATE = re.compile(r"\.(get|post|put|delete|patch)For(?:Object|Entity)\(\s*\"([^\"]+)\"")
REST_EXCHANGE = re.compile(r"\.exchange\(\s*\"([^\"]+)\"\s*,\s*HttpMethod\.([A-Z]+)")
REST_SIMPLE = re.compile(r"\b\w*[tT]emplate\.(put|delete)\(\s*\"([^\"]+)\"")
WEBCLIENT = re.compile(r"\.(get|post|put|delete|patch)\(\)\s*\.uri\(\s*\"([^\"]+)\"")
KAFKA_SEND = re.compile(r"\b\w*[kK]afka\w*\.send\(\s*\"([^\"]+)\"")
KAFKA_LISTENER = re.compile(r"@KafkaListener\s*\(([^)]*)\)")
QUOTED = re.compile(r"\"([^\"]+)\"")
SPRING_REPOSITORY = re.compile(
    r"\binterface\s+(\w+)\s+extends\s+[^{]*?\b(?:Jpa|Crud|ListCrud|PagingAndSorting|Reactive\w*|)Repository\s*<")


def _jvm(found: _Links, path: str, text: str) -> None:
    def line_of(offset: int) -> int:
        return text.count("\n", 0, offset) + 1

    def calls(matches: Iterable[tuple[int, str, str]]) -> None:
        for offset, verb, url in matches:
            route_path = url_path(url)
            symbol = found.enclosing(path, line_of(offset))
            if route_path and symbol:
                confidence = TEMPLATE_CONFIDENCE if "{" in url else CALL_CONFIDENCE
                found.add(LinkKind.CALLS_HTTP, symbol, http_route(verb, route_path), confidence, Provenance.INFERRED,
                          f"{verb.upper()} {url!r} at {path}:{line_of(offset)}")

    calls((m.start(), m.group(1), m.group(2)) for m in REST_TEMPLATE.finditer(text))
    calls((m.start(), m.group(2), m.group(1)) for m in REST_EXCHANGE.finditer(text))
    calls((m.start(), m.group(1), m.group(2)) for m in REST_SIMPLE.finditer(text))
    calls((m.start(), m.group(1), m.group(2)) for m in WEBCLIENT.finditer(text))

    for m in KAFKA_SEND.finditer(text):
        symbol = found.enclosing(path, line_of(m.start()))
        if symbol:
            found.add(LinkKind.PRODUCES, symbol, topic(m.group(1)), CALL_CONFIDENCE, Provenance.INFERRED,
                      f"kafka send {m.group(1)!r} at {path}:{line_of(m.start())}")
    for m in KAFKA_LISTENER.finditer(text):
        line = line_of(m.start())
        symbol = found.enclosing(path, line, lookahead=3)
        args = m.group(1)
        topics_part = args.split("topics", 1)[1] if "topics" in args else args
        for name in QUOTED.findall(topics_part.split("groupId", 1)[0]):
            if symbol:
                found.add(LinkKind.CONSUMED_BY, symbol, topic(name), CALL_CONFIDENCE, Provenance.INFERRED,
                          f"@KafkaListener {name!r} at {path}:{line}")


def _spring_datasources(found: _Links, checkout: Path, result: ParseResult) -> None:
    """Spring Data repositories read and write the database(s) in spring.datasource.url."""
    databases: set[str] = set()
    for node in result.nodes:
        if node.kind is SymbolKind.CONFIG and node.qualname.endswith("::spring.datasource.url"):
            lines = (_read(checkout / node.path) or "").splitlines()
            line = lines[node.start_line - 1] if 0 < node.start_line <= len(lines) else ""
            value = re.split(r"[=:]", line, maxsplit=1)[-1].strip().strip("\"'") if "datasource" in line else ""
            placeholder = re.fullmatch(r"\$\{[A-Za-z0-9_.-]+:(.+)\}", value)  # ${MYSQL_URL:jdbc:mysql://...}
            name = _db_name_from_url(placeholder.group(1) if placeholder else value)
            if name:
                databases.add(name)
    if not databases:
        return
    classes = {n.qualname: n for n in result.nodes if n.kind is SymbolKind.CLASS}
    for path in sorted(found.files):
        if not path.endswith((".java", ".kt")):
            continue
        for m in SPRING_REPOSITORY.finditer(_read(checkout / path) or ""):
            qualname = f"{path}::{m.group(1)}"
            if qualname not in classes:
                continue
            for db in sorted(databases):
                for kind in (LinkKind.READS, LinkKind.WRITES):
                    found.add(kind, qualname, database(db), DB_CONFIDENCE, Provenance.INFERRED,
                              f"Spring Data repository {m.group(1)}; spring.datasource.url names {db!r}")
