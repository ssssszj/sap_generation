"""Run an isolated, input-matched native DeepSeek benchmark batch."""

from __future__ import annotations

import argparse
import csv
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

from sapgen.experiment.adapters import DirectLLMNativeAdapter
from sapgen.experiment.dataset import sha256, write_json
from sapgen.experiment.judge import SemanticJudge
from sapgen.experiment.runner import ExperimentRunner


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _batch_root(root: Path, mode: str) -> Path:
    experiment = root / "benchmark" / "experiment"
    pointer = experiment / "native-current.json"
    if mode == "Resume":
        if not pointer.exists():
            raise FileNotFoundError("No native batch to resume")
        batch = experiment / "batches" / _read_json(pointer)["batch_id"]
        if not (batch / "batch.json").exists():
            raise FileNotFoundError(batch / "batch.json")
        return batch
    batch_id = "native-" + datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    batch = experiment / "batches" / batch_id
    batch.mkdir(parents=True, exist_ok=False)
    state_path = experiment / "dsh-only-state.json"
    dsh_batch = None
    if state_path.exists():
        dsh_batch = experiment / "batches" / _read_json(state_path)["run_id"]
    sample = _read_json(experiment / "sample.json")
    input_hashes = {}
    for question in sample["questions"]:
        study_id = question["study_id"]
        source = (
            dsh_batch / "runs" / study_id / "input" / "protocol_input.txt"
            if dsh_batch is not None
            else experiment / "runs" / study_id / "input" / "protocol_input.txt"
        )
        if not source.exists():
            raise FileNotFoundError(source)
        destination = batch / "runs" / study_id / "input" / "protocol_input.txt"
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        input_hashes[study_id] = sha256(destination)
    config = _read_json(experiment / "config.json")
    write_json(batch / "batch.json", {
        "batch_id": batch_id,
        "method": "direct_llm_native",
        "model": config["model"],
        "judge_model": config["judge_model"],
        "input_hashes": input_hashes,
        "created_at": datetime.now(UTC).isoformat(),
    })
    write_json(pointer, {"batch_id": batch_id})
    return batch


def _summarize(batch: Path, questions: list[dict]) -> dict:
    rows = []
    for question in questions:
        study_id = question["study_id"]
        method_dir = batch / "runs" / study_id / "direct_llm_native"
        run_path = method_dir / "run.json"
        evaluation_path = method_dir / "evaluation.json"
        evaluation_error_path = method_dir / "evaluation-error.json"
        run = _read_json(run_path) if run_path.exists() else {}
        evaluation = _read_json(evaluation_path) if evaluation_path.exists() else {}
        rows.append({
            "study_id": study_id,
            "generation_status": run.get("status", "missing"),
            "generation_error": run.get("error"),
            "evaluation_status": (
                "complete" if evaluation else "failed" if evaluation_error_path.exists() else "missing"
            ),
            "weighted_score": evaluation.get("summary", {}).get("weighted_score"),
        })
    completed = [row["weighted_score"] for row in rows if row["weighted_score"] is not None]
    report = {
        "batch_id": batch.name,
        "method": "direct_llm_native",
        "generation_complete": sum(row["generation_status"] == "complete" for row in rows),
        "evaluation_complete": len(completed),
        "evaluation_failed": sum(row["evaluation_status"] == "failed" for row in rows),
        "mean_weighted_score": round(sum(completed) / len(completed), 2) if completed else None,
        "rows": rows,
    }
    write_json(batch / "report.json", report)
    with (batch / "scores.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("study_id", "weighted_score"))
        writer.writeheader()
        writer.writerows(
            {"study_id": row["study_id"], "weighted_score": row["weighted_score"]}
            for row in rows if row["weighted_score"] is not None
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--mode", choices=("New", "Resume"), default="Resume")
    parser.add_argument("--phase", choices=("all", "generate", "judge", "summarize"), default="all")
    parser.add_argument("--start-at", type=int, default=1)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    root = args.root.resolve()
    runner = ExperimentRunner(root)
    questions = _read_json(root / "benchmark" / "experiment" / "sample.json")["questions"]
    if not 1 <= args.start_at <= len(questions) or args.limit < 0:
        parser.error("Invalid study range")
    selected = questions[args.start_at - 1 :]
    if args.limit:
        selected = selected[: args.limit]
    batch = _batch_root(root, args.mode)
    config = runner._config()
    state = _read_json(batch / "batch.json")
    if (state["model"], state["judge_model"]) != (config["model"], config["judge_model"]):
        raise ValueError("Native batch model configuration changed; create a new batch")
    adapter = DirectLLMNativeAdapter(runner._client()) if args.phase in {"all", "generate"} else None
    judge = (
        SemanticJudge(benchmark_root=root / "benchmark", client=runner._client(judge=True))
        if args.phase in {"all", "judge"}
        else None
    )
    for number, question in enumerate(selected, start=1):
        study_id = question["study_id"]
        input_path = batch / "runs" / study_id / "input" / "protocol_input.txt"
        if sha256(input_path) != state["input_hashes"][study_id]:
            raise ValueError(f"Native batch input changed: {study_id}")
        protocol = input_path.read_text(encoding="utf-8")
        method_dir = batch / "runs" / study_id / "direct_llm_native"
        method_dir.mkdir(parents=True, exist_ok=True)
        candidate_path = method_dir / "candidate.md"
        run_path = method_dir / "run.json"
        if adapter is not None and not candidate_path.exists():
            print(f"[{number}/{len(selected)}] GENERATE: {study_id}", flush=True)
            try:
                outcome = adapter.generate(protocol, input_path, input_path)
                candidate_path.write_text(outcome.text.rstrip() + "\n", encoding="utf-8")
                write_json(run_path, {
                    "study_id": study_id, "status": "complete", "model": outcome.model,
                    "input_sha256": state["input_hashes"][study_id],
                    "output_sha256": sha256(candidate_path), "usage": outcome.usage,
                })
            except Exception as exc:  # noqa: BLE001 - retain failures for resume
                write_json(run_path, {
                    "study_id": study_id, "status": "failed", "error": f"{type(exc).__name__}: {exc}"
                })
                print(f"[{number}/{len(selected)}] GENERATION FAILED: {study_id}: {exc}", flush=True)
        if judge is not None and candidate_path.exists():
            evaluation_path = method_dir / "evaluation.json"
            if evaluation_path.exists():
                continue
            print(f"[{number}/{len(selected)}] JUDGE: {study_id}", flush=True)
            try:
                result = judge.evaluate(
                    question=question, protocol_text=protocol,
                    candidate_text=candidate_path.read_text(encoding="utf-8"),
                )
                write_json(evaluation_path, result)
                print(
                    f"[{number}/{len(selected)}] SCORED: {study_id}; "
                    f"score={result['summary']['weighted_score']}", flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - retain candidate for judge-only resume
                write_json(method_dir / "evaluation-error.json", {
                    "study_id": study_id, "error": f"{type(exc).__name__}: {exc}"
                })
                print(f"[{number}/{len(selected)}] JUDGE FAILED: {study_id}: {exc}", flush=True)
    report = _summarize(batch, questions)
    print(json.dumps({key: value for key, value in report.items() if key != "rows"}, indent=2))
    print(f"Batch directory: {batch}")


if __name__ == "__main__":
    main()
