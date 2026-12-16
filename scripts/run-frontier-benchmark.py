"""Run Claude, GPT, and Gemini on the existing SAP bench with one fixed judge.

Examples:
  .venv/Scripts/python.exe scripts/run-frontier-benchmark.py --phase preflight
  .venv/Scripts/python.exe scripts/run-frontier-benchmark.py --phase all
  .venv/Scripts/python.exe scripts/run-frontier-benchmark.py --phase all --batch frontier-YYYYMMDD-HHMMSS --resume
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sapgen.experiment.frontier import FRONTIER_MODELS, FrontierBenchmark


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", choices=("all", "generate", "judge", "summarize", "preflight"), default="all")
    parser.add_argument("--batch", help="Batch directory name; required when resuming")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--model", action="append", choices=tuple(FRONTIER_MODELS))
    parser.add_argument("--start-at", type=int, default=1)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    if args.resume and not args.batch:
        parser.error("--resume requires --batch")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    benchmark = FrontierBenchmark(Path(__file__).resolve().parents[1], batch_id=args.batch)
    if not 1 <= args.start_at <= len(benchmark.questions) or args.limit < 0:
        parser.error("Invalid study range")
    selected = benchmark.questions[args.start_at - 1 :]
    if args.limit:
        selected = selected[: args.limit]
    if args.phase == "preflight":
        result = benchmark.preflight()
    else:
        benchmark.initialize(resume=args.resume)
        models = tuple(args.model or FRONTIER_MODELS)
        if args.phase in ("all", "generate"):
            benchmark.generate(models=models, questions=selected)
        if args.phase in ("all", "judge"):
            benchmark.judge(models=models, questions=selected)
        result = benchmark.summarize()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    print(f"Batch directory: {benchmark.batch_dir}")


if __name__ == "__main__":
    main()
