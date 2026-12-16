"""Isolated one-shot frontier-model benchmark on the existing 20-study sample."""

from __future__ import annotations

import csv
import os
import shutil
from datetime import datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path
from typing import Any

from sapgen.experiment.adapters import DirectLLMNativeAdapter
from sapgen.experiment.dataset import load_json, sha256, write_json
from sapgen.experiment.judge import SemanticJudge
from sapgen.experiment.llm import OpenAIChatClient
from sapgen.experiment.runner import ExperimentRunner, _env_value, _write_text

# The Qiniu gateway accepted these exact aliases and returned the canonical IDs below.
FRONTIER_MODELS = {
    "claude": "claude-opus-5.5",
    "gpt": "gpt-6.2-sol",
    "gemini": "gemini-4-carbon",
}
RETURNED_MODELS = {
    "claude": "anthropic/claude-opus-5.5",
    "gpt": "openai/gpt-6.2-sol",
    "gemini": "google/gemini-4-carbon",
}
JUDGE_MODEL = "deepseek/deepseek-v4.1-flash"


class FrontierBenchmark:
    def __init__(self, project_root: Path, *, batch_id: str | None = None) -> None:
        self.runner = ExperimentRunner(project_root)
        self.config = self.runner._config()
        self.questions = self.runner._sample()["questions"]
        self.models = dict(FRONTIER_MODELS)
        self.dsh_batch_id = load_json(
            self.runner.experiment_root / "dsh-only-state.json"
        )["run_id"]
        self.native_batch_id = load_json(
            self.runner.experiment_root / "native-current.json"
        )["batch_id"]
        self.batch_id = batch_id or (
            "frontier-"
            + datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
        )
        if not self.batch_id.startswith("frontier-") or any(
            character in self.batch_id for character in ("/", "\\", "..")
        ):
            raise ValueError("Batch ID must be a simple frontier-* directory name")
        self.batch_dir = self.runner.experiment_root / "batches" / self.batch_id
        manifest_path = self.batch_dir / "manifest.json"
        if manifest_path.exists():
            existing = load_json(manifest_path)
            self.dsh_batch_id = existing.get("dsh_batch_id", self.dsh_batch_id)
            self.native_batch_id = existing.get("native_batch_id", self.native_batch_id)
        if self.config["judge_model"] != JUDGE_MODEL:
            raise ValueError(f"Judge must be fixed to {JUDGE_MODEL}")

    def _key(self) -> str:
        key = (
            os.getenv("QNY_API_KEY")
            or _env_value(self.runner.project_root / ".env.local", "QNY_API_KEY")
        )
        if not key:
            raise RuntimeError("QNY_API_KEY is not configured")
        return key

    def preflight(self) -> dict[str, Any]:
        self._key()
        native_metadata = load_json(
            self.runner.experiment_root
            / "batches"
            / self.native_batch_id
            / "batch.json"
        )
        missing = [
            question["study_id"]
            for question in self.questions
            if not self._input_path(question).exists()
        ]
        if missing:
            raise FileNotFoundError(f"Missing prepared protocol inputs: {missing}")
        for question in self.questions:
            study_id = question["study_id"]
            if native_metadata["input_hashes"].get(study_id) != sha256(
                self._input_path(question)
            ):
                raise ValueError(f"DSH and native input hashes differ: {study_id}")
        return {
            "questions": len(self.questions),
            "models": self.models,
            "judge_model": JUDGE_MODEL,
            "dsh_batch_id": self.dsh_batch_id,
            "native_batch_id": self.native_batch_id,
            "missing_inputs": missing,
        }

    def initialize(self, *, resume: bool = False) -> None:
        self.preflight()
        manifest_path = self.batch_dir / "manifest.json"
        if manifest_path.exists():
            if not resume:
                raise FileExistsError(f"Batch already exists; use --resume: {self.batch_dir}")
            manifest = load_json(manifest_path)
            if manifest["judge_model"] != JUDGE_MODEL:
                raise ValueError("Batch judge configuration changed")
            if manifest["sample_sha256"] != sha256(self.runner.sample_path):
                raise ValueError("Benchmark sample changed after batch creation")
            self.models = dict(manifest["models"])
            for question in self.questions:
                study_id = question["study_id"]
                if manifest["input_sha256"][study_id] != sha256(self._input_path(question)):
                    raise ValueError(f"Prepared input changed for {study_id}")
            return
        if resume:
            raise FileNotFoundError(f"Cannot resume missing batch: {self.batch_dir}")
        self.batch_dir.mkdir(parents=True, exist_ok=False)
        for question in self.questions:
            source = self._reference_input_path(question)
            destination = self._snapshot_input_path(question)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        write_json(
            manifest_path,
            {
                "batch_id": self.batch_id,
                "experiment_id": self.runner._sample()["experiment_id"],
                "sample_sha256": sha256(self.runner.sample_path),
                "models": self.models,
                "judge_model": JUDGE_MODEL,
                "dsh_batch_id": self.dsh_batch_id,
                "native_batch_id": self.native_batch_id,
                "api_base_url": self.config["api_base_url"],
                "max_output_tokens": self.config["max_output_tokens"],
                "temperature_policy": "provider_default_omitted",
                "generation_method": "direct_llm_native",
                "input_sha256": {
                    question["study_id"]: sha256(self._input_path(question))
                    for question in self.questions
                },
            },
        )

    def _input_path(self, question: dict[str, Any]) -> Path:
        snapshot = self._snapshot_input_path(question)
        return (
            snapshot
            if snapshot.exists() or (self.batch_dir / "inputs").exists()
            else self._reference_input_path(question)
        )

    def _snapshot_input_path(self, question: dict[str, Any]) -> Path:
        return self.batch_dir / "inputs" / question["study_id"] / "protocol_input.txt"

    def _reference_input_path(self, question: dict[str, Any]) -> Path:
        return (
            self.runner.experiment_root
            / "batches"
            / self.dsh_batch_id
            / "runs"
            / question["study_id"]
            / "input"
            / "protocol_input.txt"
        )

    def _study_dir(self, model_name: str, study_id: str) -> Path:
        return self.batch_dir / model_name / study_id

    def generate(
        self,
        *,
        models: tuple[str, ...] = tuple(FRONTIER_MODELS),
        questions: list[dict[str, Any]] | None = None,
    ) -> None:
        self._validate_models(models)
        selected = self.questions if questions is None else questions
        for name in models:
            client = OpenAIChatClient(
                api_key=self._key(),
                model=self.models[name],
                base_url=self.config["api_base_url"],
                max_tokens=int(self.config["max_output_tokens"]),
                timeout_seconds=1200,
                max_attempts=3,
            )
            adapter = DirectLLMNativeAdapter(client)
            for index, question in enumerate(selected, start=1):
                study_id = question["study_id"]
                directory = self._study_dir(name, study_id)
                candidate_path = directory / "candidate.md"
                report_path = directory / "generation.json"
                if candidate_path.exists() and report_path.exists():
                    report = load_json(report_path)
                    if report.get("status") == "complete" and report.get("output_sha256") == sha256(candidate_path):
                        print(f"[{name} {index}/{len(selected)}] SKIP generated: {study_id}", flush=True)
                        continue
                print(f"[{name} {index}/{len(selected)}] GENERATE: {study_id}", flush=True)
                protocol_path = self._input_path(question)
                try:
                    outcome = adapter.generate(
                        protocol_path.read_text(encoding="utf-8"), protocol_path, Path()
                    )
                    expected_returned = RETURNED_MODELS.get(name)
                    if (
                        self.models == FRONTIER_MODELS
                        and expected_returned is not None
                        and outcome.model != expected_returned
                    ):
                        raise ValueError(
                            f"Gateway returned {outcome.model} for requested {self.models[name]}"
                        )
                    _write_text(candidate_path, outcome.text)
                    report = {
                        "status": "complete",
                        "study_id": study_id,
                        "model_name": name,
                        "requested_model": self.models[name],
                        "returned_model": outcome.model,
                        "output_sha256": sha256(candidate_path),
                        "finish_reason": outcome.metadata.get("finish_reason"),
                        "elapsed_ms": outcome.elapsed_ms,
                        "usage": outcome.usage,
                    }
                except Exception as exc:  # noqa: BLE001 - record each provider failure
                    report = {
                        "status": "failed",
                        "study_id": study_id,
                        "model_name": name,
                        "requested_model": self.models[name],
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    print(f"[{name} {index}/{len(selected)}] FAILED: {report['error']}", flush=True)
                write_json(report_path, report)
                if report["status"] == "complete":
                    print(f"[{name} {index}/{len(selected)}] GENERATED: {study_id}", flush=True)
                elif index == 1:
                    # Authentication, unavailable model, or transport failure should not
                    # trigger nineteen identical requests before the operator can inspect it.
                    print(f"[{name}] stopping this arm after its first failure", flush=True)
                    break

    def judge(
        self,
        *,
        models: tuple[str, ...] = tuple(FRONTIER_MODELS),
        questions: list[dict[str, Any]] | None = None,
    ) -> None:
        self._validate_models(models)
        selected = self.questions if questions is None else questions
        client = OpenAIChatClient(
            api_key=self._key(),
            model=JUDGE_MODEL,
            base_url=self.config["api_base_url"],
            max_tokens=int(self.config["max_output_tokens"]),
            max_attempts=5,
        )
        judge = SemanticJudge(benchmark_root=self.runner.benchmark_root, client=client)
        for name in models:
            for index, question in enumerate(selected, start=1):
                study_id = question["study_id"]
                directory = self._study_dir(name, study_id)
                candidate_path = directory / "candidate.md"
                evaluation_path = directory / "evaluation.json"
                if not candidate_path.exists():
                    print(f"[{name} {index}/{len(selected)}] SKIP no candidate: {study_id}", flush=True)
                    continue
                if evaluation_path.exists():
                    previous = load_json(evaluation_path)
                    if previous.get("status") == "complete" and previous.get("candidate_sha256") == sha256(candidate_path):
                        print(f"[{name} {index}/{len(selected)}] SKIP scored: {study_id}", flush=True)
                        continue
                print(f"[{name} {index}/{len(selected)}] JUDGE: {study_id}", flush=True)
                try:
                    result = judge.evaluate(
                        question=question,
                        protocol_text=self._input_path(question).read_text(encoding="utf-8"),
                        candidate_text=candidate_path.read_text(encoding="utf-8"),
                    )
                    result.update(
                        status="complete",
                        model_name=name,
                        candidate_sha256=sha256(candidate_path),
                    )
                    print(
                        f"[{name} {index}/{len(selected)}] SCORED: {study_id}; "
                        f"score={result['summary']['weighted_score']}",
                        flush=True,
                    )
                except Exception as exc:  # noqa: BLE001 - persist a retryable judge failure
                    result = {
                        "status": "failed",
                        "study_id": study_id,
                        "model_name": name,
                        "judge_model": JUDGE_MODEL,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                    print(f"[{name} {index}/{len(selected)}] JUDGE FAILED: {result['error']}", flush=True)
                write_json(evaluation_path, result)

    def summarize(self) -> dict[str, Any]:
        rows = []
        summaries = {}
        scores_by_model: dict[str, dict[str, float]] = {}
        for name, model_id in self.models.items():
            scores = []
            study_scores = {}
            generated = 0
            evaluated = 0
            for question in self.questions:
                study_id = question["study_id"]
                directory = self._study_dir(name, study_id)
                generation_path = directory / "generation.json"
                evaluation_path = directory / "evaluation.json"
                generation = load_json(generation_path) if generation_path.exists() else {}
                evaluation = load_json(evaluation_path) if evaluation_path.exists() else {}
                score = (
                    evaluation.get("summary", {}).get("weighted_score")
                    if evaluation.get("status") == "complete"
                    else None
                )
                generated += generation.get("status") == "complete"
                evaluated += score is not None
                if score is not None:
                    scores.append(float(score))
                    study_scores[study_id] = float(score)
                rows.append({
                    "study_id": study_id,
                    "model_name": name,
                    "requested_model": model_id,
                    "generation_status": generation.get("status", "missing"),
                    "evaluation_status": evaluation.get("status", "missing"),
                    "weighted_score": score,
                })
            summaries[name] = {
                "model": model_id,
                "generated": generated,
                "evaluated": evaluated,
                "total": len(self.questions),
                "mean_weighted_score": round(sum(scores) / len(scores), 2) if scores else None,
            }
            scores_by_model[name] = study_scores
        paired = []
        for left, right in combinations(self.models, 2):
            shared = scores_by_model[left].keys() & scores_by_model[right].keys()
            differences = [
                scores_by_model[left][study_id] - scores_by_model[right][study_id]
                for study_id in sorted(shared)
            ]
            paired.append({
                "left": left,
                "right": right,
                "n": len(differences),
                "mean_delta": round(sum(differences) / len(differences), 2)
                if differences
                else None,
                "left_wins": sum(value > 0 for value in differences),
                "ties": sum(value == 0 for value in differences),
                "right_wins": sum(value < 0 for value in differences),
            })
        payload = {
            "batch_id": self.batch_id,
            "judge_model": JUDGE_MODEL,
            "models": summaries,
            "paired_comparisons": paired,
            "scores_path": str(self.batch_dir / "scores.csv"),
        }
        write_json(self.batch_dir / "summary.json", payload)
        with (self.batch_dir / "scores.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return payload

    def _validate_models(self, models: tuple[str, ...]) -> None:
        invalid = set(models) - set(self.models)
        if invalid:
            raise ValueError(f"Unknown model names: {sorted(invalid)}")
