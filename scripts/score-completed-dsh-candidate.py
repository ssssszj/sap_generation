"""Independently score a completed candidate while a DSH generation batch runs.

The early score is stored separately from the batch's official evaluation files.
It never changes generation state or supplies judge requirements to the generator.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from sapgen.experiment.dataset import sha256
from sapgen.experiment.judge import SemanticJudge
from sapgen.experiment.runner import ExperimentRunner


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch", required=True)
    parser.add_argument("--study-id", required=True)
    parser.add_argument("--frontier-batch", default="frontier-20261126-104438")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()

    root = args.root.resolve()
    runner = ExperimentRunner(root)
    questions = runner._sample()["questions"]
    question = next(
        (item for item in questions if item["study_id"] == args.study_id), None
    )
    if question is None:
        raise ValueError(f"Unknown study ID: {args.study_id}")

    batches = root / "benchmark" / "experiment" / "batches"
    batch = batches / args.batch
    frontier = batches / args.frontier_batch
    manifest = json.loads((frontier / "manifest.json").read_text(encoding="utf-8"))
    metadata = json.loads((batch / "batch.json").read_text(encoding="utf-8"))
    judge_model = manifest["judge_model"]
    if metadata["model"] != judge_model or metadata["judge_model"] != judge_model:
        raise ValueError("Batch model and judge differ from the frontier comparison")

    study_root = batch / "runs" / args.study_id
    protocol = study_root / "input" / "protocol_input.txt"
    candidate = study_root / "dsh_sap" / "candidate.md"
    run = json.loads((study_root / "dsh_sap" / "run.json").read_text(encoding="utf-8"))
    expected_input = manifest["input_sha256"][args.study_id]
    if sha256(protocol) != expected_input:
        raise ValueError("Model-visible protocol differs from the frontier batch")
    if run["status"] != "complete" or sha256(candidate) != run["output_sha256"]:
        raise ValueError("Candidate is incomplete or differs from the recorded output")

    output = batch / "early-evaluations" / f"{args.study_id}.json"
    if output.exists():
        evaluation = json.loads(output.read_text(encoding="utf-8"))
        if evaluation["candidate_sha256"] != sha256(candidate):
            raise ValueError("Candidate changed since its early evaluation")
    else:
        judge = SemanticJudge(
            benchmark_root=root / "benchmark", client=runner._client(judge=True)
        )
        evaluation = judge.evaluate(
            question=question,
            protocol_text=protocol.read_text(encoding="utf-8"),
            candidate_text=candidate.read_text(encoding="utf-8"),
        )
        evaluation["candidate_sha256"] = sha256(candidate)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(evaluation, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if evaluation["judge"]["model"] != judge_model:
        raise ValueError("Early evaluation used a different judge model")
    print(f"{args.study_id}: {evaluation['summary']['weighted_score']:.2f}")
    print(f"Early evaluation: {output}")


if __name__ == "__main__":
    main()
