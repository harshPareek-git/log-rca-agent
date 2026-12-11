"""Parse a checkout and print a summary (or the records as JSON lines).

    uv run python -m rca.code.parsers .cache/repos/shop --subdir samples/shop
    uv run python -m rca.code.parsers .cache/repos/spring-petclinic --json > records.jsonl
"""

import argparse
import dataclasses
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

from rca.code.parsers.base import ParserError
from rca.code.parsers.crg import CrgParser


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m rca.code.parsers")
    ap.add_argument("checkout", type=Path)
    ap.add_argument("--subdir")
    ap.add_argument("--data-dir", type=Path, help="where crg keeps graph.db (default: a temp folder)")
    ap.add_argument("--json", action="store_true", help="print every node and edge as JSON lines")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        try:
            result = CrgParser(args.data_dir or Path(tmp)).parse(args.checkout, args.subdir)
        except ParserError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    if args.json:
        for node in result.nodes:
            print(json.dumps({"type": "node", **dataclasses.asdict(node)}))
        for edge in result.edges:
            print(json.dumps({"type": "edge", **dataclasses.asdict(edge)}))
        return 0
    print(f"{result.parser}: {len(result.nodes)} nodes, {len(result.edges)} edges")
    for kind, n in sorted(Counter(n.kind.value for n in result.nodes).items()):
        print(f"  node {kind:<10} {n}")
    for kind, n in sorted(Counter(e.kind.value for e in result.edges).items()):
        print(f"  edge {kind:<18} {n}")
    for reason, n in result.dropped.items():
        print(f"  dropped {reason:<24} {n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
