"""Node and edge kinds of the code graph. Stored as text + CHECK constraint (see db.models)."""

from enum import StrEnum


class NodeKind(StrEnum):
    MODULE = "module"
    CLASS = "class"
    FUNCTION = "function"  # methods too; attrs["method"] is true for those


class EdgeKind(StrEnum):
    CONTAINS = "contains"
    IMPORTS = "imports"
    CALLS = "calls"
