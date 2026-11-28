"""Manually exercise the configured Astra route and require verified evidence."""

import json
import os
import sys
from pathlib import Path

from pipeline.config import load_config
from pipeline.ingest import ingest
from pipeline.workflow import execute


def main() -> int:
    if os.environ.get("RP_LIVE") != "1" or not os.environ.get("OPENAI_API_KEY"):
        sys.exit("Set RP_LIVE=1 and OPENAI_API_KEY to run the premium smoke test")
    config = load_config(Path(sys.argv[1]))
    if not config.providers.astra.monthly_token_budget or config.run_mode != "live":
        sys.exit("The premium smoke workload requires live mode and a positive budget")
    run = ingest(config)
    report = execute(run, "run")
    print(report)
    review = json.loads((run / "run-report.json").read_bytes())
    used = review["budget"]["run_astra_tokens"]
    if not used or review["status"] != "done" or not review["evidence"]:
        sys.exit(f"Live smoke failed: status={review['status']}, Astra tokens={used}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
