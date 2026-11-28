import argparse
import json
import sqlite3
import sys
from pathlib import Path

import yaml

from .config import load_config
from .ingest import ingest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rp", description="Local-first research pipeline")
    commands = parser.add_subparsers(dest="command", required=True)
    descriptions = {
        "ingest": "Parse a corpus and checkpoint its shards",
        "plan": "Build bounded literature-review briefs",
        "run": "Execute or resume the research workflow",
        "verify": "Audit an existing run and check its report",
        "report": "Render the verified findings for an existing run",
    }
    for name, help_text in descriptions.items():
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--config", type=Path, required=name == "ingest", help="Workload YAML")
        if name != "ingest":
            command.add_argument("--resume", required=name in {"verify", "report"},
                                 help="Run directory or ID under the workload output directory")
        if name in {"plan", "run"}:
            command.add_argument("--dry-run", action="store_true", default=None,
                                 help="Use deterministic fixtures without model or Docker calls")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config) if args.config else None
        resume = getattr(args, "resume", None)
        if resume:
            directory = Path(resume)
            if directory.is_dir():
                run_dir = directory.resolve()
            elif directory.name == resume:
                output = config.output_dir if config else Path(".rp").resolve()
                run_dir = output / "runs" / resume
            else:
                raise ValueError(f"Run directory does not exist: {directory}")
        else:
            if config is None:
                parser.error("A new run requires --config")
            if getattr(args, "dry_run", False):
                config.run_mode = "dry-run"
            run_dir = ingest(config)
        if args.command == "ingest":
            print(run_dir / "artifacts" / "manifest.json")
            return 0
        from .workflow import execute

        print(f"Run directory: {run_dir}", file=sys.stderr, flush=True)
        path = execute(run_dir, args.command, getattr(args, "dry_run", None))
        print(path)
        if args.command == "verify":
            review = json.loads(path.read_text(encoding="utf-8"))
            return 0 if review["status"] == "done" else 2
    except (OSError, ValueError, yaml.YAMLError, sqlite3.Error) as exc:
        print(f"rp {args.command}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
