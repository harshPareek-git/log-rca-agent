"""Find logger calls in a parsed checkout and turn each message into a regex.

Python: `<something log-ish>.info/warning/error/...("...", args)` and `.log(level, "...")`, with the
message as a %-format string, `"...".format(...)`, an f-string, or `"..." % args`.
Java/Kotlin: SLF4J-style `log.info("... {} ...", x)`, `String.format("... %s", x)` as the message,
and `"a" + x + "b"` concatenation.

Every placeholder becomes `(.+)`, so "payment failed for %s", "payment failed for {}" and
f"payment failed for {order}" all give the regex `payment failed for (.+)`: the same message,
however it was written. The literal words around the placeholders are kept separately
(`static`), so a log line can be matched against thousands of templates cheaply: first by words,
then by regex (rca.correlate.log_matcher).
"""

import ast
import re
import string
from pathlib import Path

from rca.code.parsers.records import LogStatementRecord, NodeRecord, ParseResult, SymbolKind

HOLE = "(.+)"
PY_LEVELS = {"debug": "DEBUG", "info": "INFO", "warning": "WARNING", "warn": "WARNING", "error": "ERROR",
             "exception": "ERROR", "critical": "CRITICAL", "fatal": "CRITICAL"}
LEVEL_NUMBERS = {"DEBUG": "DEBUG", "INFO": "INFO", "WARNING": "WARNING", "WARN": "WARNING", "ERROR": "ERROR",
                 "CRITICAL": "CRITICAL", "FATAL": "CRITICAL"}
JAVA_LEVELS = {"trace": "TRACE", "debug": "DEBUG", "info": "INFO", "warn": "WARNING", "error": "ERROR"}
LOGGER_NAME = re.compile(r"log", re.IGNORECASE)  # receivers we treat as loggers: log, logger, LOG, payment_log
LOGGER_FACTORIES = {"getLogger", "get_logger"}
# printf-style conversion: %s, %d, %.2f, %-5s, %(name)s; %% is a literal percent sign.
PERCENT = re.compile(r"%(?:\([^)]*\))?[#0\- +]*(?:\*|\d+)?(?:\.(?:\*|\d+))?[hlL]?[diouxXeEfFgGcrsab%]")
META = re.compile(r"([.^$*+?{}\[\]\\|()])")  # escape only what regex treats specially: readable patterns
STATIC_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{2,}")
FUNCTION_KINDS = (SymbolKind.FUNCTION, SymbolKind.TEST)

Part = str | None  # a literal piece of the message, or None for a placeholder


def detect_log_statements(checkout: Path, result: ParseResult) -> None:
    """Fill result.log_statements (replacing what was there)."""
    scope = _Scope(result)
    found: dict[str, LogStatementRecord] = {}
    for path in sorted(scope.files):
        try:
            text = (checkout / path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if path.endswith(".py"):
            statements = _python(scope, path, text)
        elif path.endswith((".java", ".kt")):
            statements = _jvm(scope, path, text)
        else:
            continue
        for statement in statements:
            found.setdefault(statement.key, statement)  # the same message twice in one function: one template
    result.log_statements = list(found.values())
    result.sort()


# --- templates -> regex --------------------------------------------------------------------


def percent_parts(fmt: str) -> list[Part]:
    """"payment failed for %s (%d%%)" -> ["payment failed for ", None, " (", None, "%)"]."""
    parts: list[Part] = []
    last = 0
    for m in PERCENT.finditer(fmt):
        parts.append(fmt[last:m.start()])
        parts.append("%" if m.group().endswith("%") else None)
        last = m.end()
    parts.append(fmt[last:])
    return parts


def brace_parts(fmt: str) -> list[Part]:
    """str.format: "for {} at {0:.2f}" -> ["for ", None, " at ", None]; "{{" is a literal brace."""
    parts: list[Part] = []
    try:
        for literal, field_name, _spec, _conv in string.Formatter().parse(fmt):
            parts.append(literal)
            if field_name is not None:
                parts.append(None)
    except ValueError:  # unbalanced braces: not a format string after all
        return [fmt]
    return parts


def slf4j_parts(fmt: str) -> list[Part]:
    """SLF4J: "payment failed for {}" -> ["payment failed for ", None]."""
    parts: list[Part] = []
    for i, piece in enumerate(fmt.split("{}")):
        if i:
            parts.append(None)
        parts.append(piece)
    return parts


def to_regex(parts: list[Part]) -> str:
    """Literal pieces escaped, each run of placeholders one `(.+)`."""
    out: list[str] = []
    for part in parts:
        if part is None:
            if not out or out[-1] != HOLE:
                out.append(HOLE)
        elif part:
            out.append(META.sub(r"\\\1", part))
    return "".join(out)


def static_words(parts: list[Part]) -> tuple[str, ...]:
    words: list[str] = []
    for part in parts:
        for word in STATIC_WORD.findall(part or ""):
            if word not in words:
                words.append(word)
    return tuple(words)


def display(parts: list[Part], hole: str = "{}") -> str:
    return "".join(hole if p is None else p for p in parts)


# --- where a call is -----------------------------------------------------------------------


class _Scope:
    def __init__(self, result: ParseResult) -> None:
        self.functions: dict[str, list[NodeRecord]] = {}
        self.files: dict[str, NodeRecord] = {}
        for node in result.nodes:
            if node.kind in FUNCTION_KINDS:
                self.functions.setdefault(node.path, []).append(node)
            elif node.kind is SymbolKind.FILE:
                self.files[node.path] = node

    def enclosing(self, path: str, line: int) -> str | None:
        candidates = [f for f in self.functions.get(path, []) if f.start_line <= line <= f.end_line]
        if candidates:
            return min(candidates, key=lambda f: f.end_line - f.start_line).qualname
        file = self.files.get(path)
        return file.qualname if file else None


def _record(scope: _Scope, path: str, line: int, level: str, template: str, parts: list[Part],
            logger: str | None, language: str) -> LogStatementRecord | None:
    symbol = scope.enclosing(path, line)
    regex = to_regex(parts)
    if symbol is None or not regex or regex == HOLE:  # no static text: it would match every line
        return None
    return LogStatementRecord(symbol=symbol, path=path, line=line, level=level, template=template, regex=regex,
                              static=static_words(parts), logger=logger, language=language)


# --- Python --------------------------------------------------------------------------------


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _module_name(path: str) -> str:
    return path.removesuffix(".py").removesuffix("/__init__").replace("/", ".")


def _logger_names(tree: ast.Module, path: str) -> dict[str, str]:
    """Module-level `x = logging.getLogger("name")` (or `(__name__)`): variable -> logger name."""
    names: dict[str, str] = {}
    for stmt in tree.body:
        if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)):
            continue
        func = stmt.value.func
        factory = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
        if factory not in LOGGER_FACTORIES:
            continue
        args = stmt.value.args
        if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
            name = args[0].value
        elif args and isinstance(args[0], ast.Name) and args[0].id == "__name__":
            name = _module_name(path)
        elif not args:
            name = "root"
        else:
            continue
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                names[target.id] = name
    return names


def _python_message(node: ast.expr) -> tuple[str, list[Part]] | None:
    """The message argument -> (template as written, parts)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, percent_parts(node.value)  # logging formats it with %
    if isinstance(node, ast.JoinedStr):  # f"..."
        parts: list[Part] = []
        shown: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
                shown.append(value.value.replace("{", "{{").replace("}", "}}"))
            elif isinstance(value, ast.FormattedValue):
                parts.append(None)
                shown.append("{" + ast.unparse(value.value) + "}")
        return "".join(shown), parts
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format"
            and isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str)):
        return node.func.value.value, brace_parts(node.func.value.value)
    if (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)):
        return node.left.value, percent_parts(node.left.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):  # "a" + x + "b"
        left = _python_message(node.left)
        right = _python_message(node.right)
        lparts: list[Part] = left[1] if left else [None]
        rparts: list[Part] = right[1] if right else [None]
        return display(lparts + rparts), lparts + rparts
    return None


def _python_level(call: ast.Call, method: str) -> tuple[str, int] | None:
    """(level, index of the message argument)."""
    if method in PY_LEVELS:
        return PY_LEVELS[method], 0
    if method == "log" and call.args:  # logger.log(logging.WARNING, "...")
        level = call.args[0]
        name = level.attr if isinstance(level, ast.Attribute) else level.id if isinstance(level, ast.Name) else ""
        if name.upper() in LEVEL_NUMBERS:
            return LEVEL_NUMBERS[name.upper()], 1
    return None


def _python(scope: _Scope, path: str, text: str) -> list[LogStatementRecord]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    loggers = _logger_names(tree, path)
    out: list[LogStatementRecord] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        receiver = _dotted(node.func.value)
        if receiver not in loggers and not LOGGER_NAME.search(receiver.rsplit(".", 1)[-1]):
            continue
        level = _python_level(node, node.func.attr)
        if level is None or len(node.args) <= level[1]:
            continue
        message = _python_message(node.args[level[1]])
        if message is None:
            continue
        logger = loggers.get(receiver)
        if logger is None and receiver == "logging":
            logger = "root"
        record = _record(scope, path, node.lineno, level[0], message[0], message[1], logger, "python")
        if record:
            out.append(record)
    return out


# --- Java / Kotlin -------------------------------------------------------------------------

JVM_CALL = re.compile(r"\b(\w*(?:log|LOG|Log)\w*)\s*\.\s*(trace|debug|info|warn|error)\s*\(")
JVM_STRING = re.compile(r'"((?:[^"\\\n]|\\.)*)"')
JVM_ESCAPES = {"n": "\n", "t": "\t", '"': '"', "\\": "\\", "'": "'", "r": "\r"}


def _jvm_unescape(s: str) -> str:
    return re.sub(r"\\(.)", lambda m: JVM_ESCAPES.get(m.group(1), m.group(1)), s)


def _first_argument(text: str, start: int) -> str:
    """The text of the first argument of a call whose '(' is just before `start`."""
    depth = 0
    i = start
    while i < len(text):
        c = text[i]
        if c == '"':
            m = JVM_STRING.match(text, i)
            i = m.end() if m else i + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            if depth == 0:
                return text[start:i]
            depth -= 1
        elif c == "," and depth == 0:
            return text[start:i]
        i += 1
    return text[start:]


def _jvm_message(arg: str) -> tuple[str, list[Part]] | None:
    arg = arg.strip()
    fmt = re.match(r"String\s*\.\s*format\s*\(", arg)
    if fmt:
        inner = _first_argument(arg, fmt.end()).strip()
        m = JVM_STRING.fullmatch(inner)
        if not m:
            return None
        template = _jvm_unescape(m.group(1))
        return template, percent_parts(template)
    # "a" + x + "b" (or one literal): literals are SLF4J templates, anything else a placeholder
    parts: list[Part] = []
    shown: list[str] = []
    pieces = [p.strip() for p in _split_plus(arg)]
    if not any(JVM_STRING.fullmatch(p) for p in pieces):
        return None
    for piece in pieces:
        m = JVM_STRING.fullmatch(piece)
        if m:
            literal = _jvm_unescape(m.group(1))
            parts.extend(slf4j_parts(literal))
            shown.append(literal)
        else:
            parts.append(None)
            shown.append("{}")
    return "".join(shown), parts


def _split_plus(arg: str) -> list[str]:
    out: list[str] = []
    depth = 0
    start = i = 0
    while i < len(arg):
        c = arg[i]
        if c == '"':
            m = JVM_STRING.match(arg, i)
            i = m.end() if m else i + 1
            continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "+" and depth == 0:
            out.append(arg[start:i])
            start = i + 1
        i += 1
    out.append(arg[start:])
    return out


def _jvm(scope: _Scope, path: str, text: str) -> list[LogStatementRecord]:
    language = "kotlin" if path.endswith(".kt") else "java"
    out: list[LogStatementRecord] = []
    for m in JVM_CALL.finditer(text):
        message = _jvm_message(_first_argument(text, m.end()))
        if message is None:
            continue
        line = text.count("\n", 0, m.start()) + 1
        record = _record(scope, path, line, JAVA_LEVELS[m.group(2)], message[0], message[1], None, language)
        if record:
            out.append(record)
    return out
