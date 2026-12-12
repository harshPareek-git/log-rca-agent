"""uv run python -m rca.evals [--model M] [--case NAME ...] [--json PATH] [--check | --write-baseline]
uv run python -m rca.evals record INCIDENT_ID --name NAME --expect-commit SHA --expect-function PATH::NAME

The first runs every case in evals/cases/ and prints a score table. The default model is the
heuristic baseline: free, deterministic, no credentials. A Claude model id
(`--model claude-opus-5-5`) runs the real agent on the replayed tools, which costs money and needs
`ant auth login` or ANTHROPIC_API_KEY.

--check compares the scores with evals/baseline.json and exits 1 on a regression (rca.evals.gate);
the delta table also goes to $GITHUB_STEP_SUMMARY when set (GitHub Actions). --write-baseline
saves this run's scores as the new baseline.
"""

import argparse
import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

from rca.config import Settings
from rca.evals.case import CASES_DIR, Expected, load_cases, save_case
from rca.evals.gate import BASELINE, compare, load_baseline, markdown, write_baseline
from rca.evals.heuristic import MODEL as HEURISTIC
from rca.evals.runner import Score, eval_database_url, record, recreate_database, run_cases
from rca.logging_setup import configure_logging
from rca.telemetry import setup_tracing


def settings() -> Settings:
    # The evals never call OpenRouter, Loki, Prometheus or Kubernetes; only the database and the model.
    return Settings(openrouter_api_key="not-used-by-evals", embeddings="off")


def mark(hit: bool | None) -> str:
    return "–" if hit is None else ("yes" if hit else "NO")


def table(scores: list[Score]) -> str:
    head = ["case", "model", "status", "root cause", "commit", "function", "citations", "tools", "misses",
            "cost $", "seconds"]
    rows = [[s.case, s.model, s.status, f"{s.root_cause:.2f}", mark(s.commit_hit), mark(s.function_hit),
             "valid" if s.citations_valid else "INVALID", str(s.tool_calls), str(s.replay_misses),
             f"{s.cost_usd:.4f}", f"{s.seconds:.1f}"] for s in scores]
    if len(scores) > 1:
        n = len(scores)
        rows.append(["MEAN", "", "", f"{sum(s.root_cause for s in scores) / n:.2f}", "", "",
                     f"{sum(s.citations_valid for s in scores)}/{n}", f"{sum(s.tool_calls for s in scores) / n:.1f}",
                     str(sum(s.replay_misses for s in scores)), f"{sum(s.cost_usd for s in scores):.4f}",
                     f"{sum(s.seconds for s in scores):.1f}"])
    widths = [max(len(r[i]) for r in [head, *rows]) for i in range(len(head))]
    fmt = "  ".join(f"{{:{'<' if i < 3 else '>'}{w}}}" for i, w in enumerate(widths))
    lines = [fmt.format(*head), "  ".join("-" * w for w in widths)] + [fmt.format(*r) for r in rows]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m rca.evals", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    parser.add_argument("--model", default=HEURISTIC, help=f"default: {HEURISTIC} (the baseline, free)")
    parser.add_argument("--case", action="append", dest="cases", help="run only this case (repeatable)")
    parser.add_argument("--cases-dir", type=Path, default=CASES_DIR)
    parser.add_argument("--json", type=Path, help="also write the scores here")
    gate = parser.add_mutually_exclusive_group()
    gate.add_argument("--check", nargs="?", const=BASELINE, type=Path, metavar="BASELINE",
                      help="fail on a regression against the baseline (default evals/baseline.json)")
    gate.add_argument("--write-baseline", nargs="?", const=BASELINE, type=Path, metavar="BASELINE")
    parser.add_argument("--tolerance", type=float, default=0.0, help="root-cause drop allowed per case")
    rec = sub.add_parser("record", help="record a case from a live incident")
    rec.add_argument("incident_id", type=uuid.UUID)
    rec.add_argument("--name", required=True)
    rec.add_argument("--expect-commit")
    rec.add_argument("--expect-function")
    rec.add_argument("--notes", default="")
    rec.add_argument("--description", default="")
    rec.add_argument("--investigation", type=uuid.UUID, help="export this run's calls instead of a new heuristic run")
    args = parser.parse_args(argv)
    configure_logging("WARNING")
    setup_tracing("rca-evals", os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))  # traces only when asked for

    if args.command == "record":
        if not (args.expect_commit or args.expect_function):
            parser.error("give --expect-commit and/or --expect-function: the case needs the right answer")
        from rca.config import get_settings

        expected = Expected(commit=args.expect_commit, function=args.expect_function, notes=args.notes)
        case = asyncio.run(record(args.incident_id, args.name, expected, get_settings(),
                                  investigation_id=args.investigation, description=args.description))
        path = save_case(case, args.cases_dir)
        print(f"recorded {len(case.responses)} tool responses ({case.recorded_with}) -> {path}")
        return 0

    cases = load_cases(args.cases_dir, args.cases)
    if not cases:
        print(f"no cases in {args.cases_dir}", file=sys.stderr)
        return 1
    url = eval_database_url()
    recreate_database(url)
    scores = asyncio.run(run_cases(cases, args.model, settings(), url))
    print(table(scores))
    if args.json:
        args.json.write_text(json.dumps([s.model_dump() for s in scores], indent=1) + "\n")
    if args.write_baseline:
        write_baseline(scores, args.model, args.write_baseline)
        print(f"baseline written: {args.write_baseline}")
    if args.check:
        baseline = load_baseline(args.check)
        deltas = compare(scores, baseline, tolerance=args.tolerance, only=set(args.cases) if args.cases else None)
        report = markdown(deltas, args.model, baseline.model)
        print("\n" + report)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as f:
                f.write(report)
        return 1 if any(d.regressions for d in deltas) else 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
