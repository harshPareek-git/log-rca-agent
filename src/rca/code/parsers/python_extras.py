"""Python facts a generic parser misses, read with the standard ast module:
- where a decorated function/class really starts (its first decorator line);
- FastAPI routes: @app.get("/x"), @router.post("/y") with APIRouter(prefix=...).
"""

import ast
from dataclasses import dataclass

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
APP_FACTORIES = {"FastAPI", "APIRouter"}


@dataclass(frozen=True, slots=True)
class Route:
    def_line: int  # line of the `def` (what most parsers report as the function's start)
    method: str  # "GET"
    path: str  # "/orders/{id}", with the router's prefix


@dataclass
class PythonFacts:
    decorated_start: dict[int, int]  # def/class line -> first decorator line
    routes: list[Route]
    router_names: list[str]  # module-level FastAPI()/APIRouter() variables, e.g. ["app", "router"]


def analyze(source: str) -> PythonFacts | None:
    """None if the source doesn't parse."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None

    prefixes = _router_prefixes(tree)
    decorated_start: dict[int, int] = {}
    routes: list[Route] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            continue
        if node.decorator_list:
            decorated_start[node.lineno] = min(d.lineno for d in node.decorator_list)
        if isinstance(node, ast.ClassDef):
            continue
        for decorator in node.decorator_list:
            route = _route(decorator, prefixes)
            if route is not None:
                method, path = route
                routes.append(Route(node.lineno, method, path))
    return PythonFacts(decorated_start, routes, sorted(prefixes))


def _router_prefixes(tree: ast.Module) -> dict[str, str]:
    """Module-level `name = FastAPI(...)` / `name = APIRouter(prefix="/x")`: name -> prefix."""
    prefixes: dict[str, str] = {}
    for stmt in tree.body:
        if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)):
            continue
        func = stmt.value.func
        factory = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if factory not in APP_FACTORIES:
            continue
        prefix = ""
        for kw in stmt.value.keywords:
            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                prefix = kw.value.value
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                prefixes[target.id] = prefix
    return prefixes


def _route(decorator: ast.expr, prefixes: dict[str, str]) -> tuple[str, str] | None:
    """("GET", "/x") for @<app or router>.get("/x", ...), else None."""
    if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)):
        return None
    owner, method = decorator.func.value, decorator.func.attr
    if not (isinstance(owner, ast.Name) and owner.id in prefixes and method in HTTP_METHODS):
        return None
    candidates = [*decorator.args[:1], *(kw.value for kw in decorator.keywords if kw.arg == "path")]
    path = next((c.value for c in candidates if isinstance(c, ast.Constant) and isinstance(c.value, str)), None)
    if path is None:
        return None
    return method.upper(), (prefixes[owner.id] + path) or "/"
