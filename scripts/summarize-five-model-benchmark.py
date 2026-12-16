"""Compare three frontier models with input-matched DSH and native DeepSeek batches.

Only aggregate judge scores are exported. Source requirements and judge rationales
remain in their original evaluation files and never enter generator prompts.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean
from typing import Any

from sapgen.experiment.dataset import sha256

JUDGE_MODEL = "deepseek/deepseek-v4.1-flash"
FRONTIER_IDS = {
    "Claude Opus 5.5": ("claude", "claude-opus-5.5", "anthropic/claude-opus-5.5"),
    "GPT 6.2 Sol": ("gpt", "gpt-6.2-sol", "openai/gpt-6.2-sol"),
    "Gemini 4 Carbon": ("gemini", "gemini-4-carbon", "google/gemini-4-carbon"),
}
DISPLAY_ORDER = (
    "Claude Opus 5.5",
    "GPT 6.2 Sol",
    "Gemini 4 Carbon",
    "DSH SAP",
    "DeepSeek v4.1 direct",
)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def benchmark_paths(
    root: Path, frontier_id: str, dsh_batch: str | None = None
) -> tuple[Path, Path, Path]:
    base = root / "benchmark" / "experiment" / "batches"
    frontier = base / frontier_id
    manifest = read_json(frontier / "manifest.json")
    if manifest["judge_model"] != JUDGE_MODEL:
        raise ValueError("Frontier judge differs from the fixed benchmark judge")
    for label, (key, requested, _) in FRONTIER_IDS.items():
        if manifest["models"].get(key) != requested:
            raise ValueError(f"Unexpected model for {label}")
    dsh = base / (dsh_batch or manifest["dsh_batch_id"])
    native = base / manifest["native_batch_id"]
    dsh_metadata = read_json(dsh / "batch.json")
    native_metadata = read_json(native / "batch.json")
    if dsh_metadata["model"] != JUDGE_MODEL or dsh_metadata["judge_model"] != JUDGE_MODEL:
        raise ValueError("DSH judge model differs")
    if native_metadata["model"] != JUDGE_MODEL or native_metadata["judge_model"] != JUDGE_MODEL:
        raise ValueError("Native judge model differs")
    return frontier, dsh, native


def collect(
    root: Path, frontier_id: str, dsh_batch: str | None = None
) -> dict[str, Any]:
    frontier, dsh, native = benchmark_paths(root, frontier_id, dsh_batch)
    manifest = read_json(frontier / "manifest.json")
    native_metadata = read_json(native / "batch.json")
    questions = read_json(root / "benchmark" / "experiment" / "sample.json")["questions"]
    if sha256(root / "benchmark" / "experiment" / "sample.json") != manifest["sample_sha256"]:
        raise ValueError("Benchmark sample changed after the frontier batch began")
    scores: dict[str, dict[str, float]] = {label: {} for label in DISPLAY_ORDER}
    evaluations: dict[str, dict[str, dict[str, Any]]] = {
        label: {} for label in DISPLAY_ORDER
    }
    for question in questions:
        study_id = question["study_id"]
        expected = manifest["input_sha256"][study_id]
        input_paths = (
            frontier / "inputs" / study_id / "protocol_input.txt",
            dsh / "runs" / study_id / "input" / "protocol_input.txt",
            native / "runs" / study_id / "input" / "protocol_input.txt",
        )
        if any(not path.exists() or sha256(path) != expected for path in input_paths):
            raise ValueError(f"Model-visible inputs differ for {study_id}")
        if native_metadata["input_hashes"].get(study_id) != expected:
            raise ValueError(f"Native batch metadata differs for {study_id}")
        paths = {
            "DSH SAP": dsh / "runs" / study_id / "dsh_sap" / "evaluation.json",
            "DeepSeek v4.1 direct": (
                native / "runs" / study_id / "direct_llm_native" / "evaluation.json"
            ),
        }
        for label, (key, _, returned) in FRONTIER_IDS.items():
            directory = frontier / key / study_id
            generation = read_json(directory / "generation.json")
            if generation.get("status") != "complete" or generation.get("returned_model") != returned:
                raise ValueError(f"{label} did not complete with the requested model: {study_id}")
            candidate = directory / "candidate.md"
            if not candidate.exists() or generation.get("output_sha256") != sha256(candidate):
                raise ValueError(f"{label} candidate is missing or changed: {study_id}")
            paths[label] = directory / "evaluation.json"
        for label, path in paths.items():
            evaluation = read_json(path)
            if evaluation.get("status", "complete") != "complete":
                raise ValueError(f"{label} was not scored: {study_id}")
            if evaluation["judge"]["model"] != JUDGE_MODEL:
                raise ValueError(f"Judge model differs for {label}: {study_id}")
            score = evaluation["summary"].get("weighted_score")
            if score is None:
                raise ValueError(f"Missing weighted score for {label}: {study_id}")
            scores[label][study_id] = float(score)
            evaluations[label][study_id] = evaluation
    return {
        "frontier_batch": frontier_id,
        "dsh_batch": dsh.name,
        "native_batch": native.name,
        "judge_model": JUDGE_MODEL,
        "study_ids": [item["study_id"] for item in questions],
        "scores": scores,
        "evaluations": evaluations,
    }


def summarize(data: dict[str, Any], output_dir: Path) -> dict[str, Any]:
    scores = data["scores"]
    evaluations = data["evaluations"]
    study_ids = data["study_ids"]
    overall = []
    for label in DISPLAY_ORDER:
        values = [scores[label][study_id] for study_id in study_ids]
        overall.append(
            {
                "model": label,
                "scored": len(values),
                "sum_of_study_scores": round(sum(values), 2),
                "mean_score": round(mean(values), 2),
                "critical_pass_count": sum(
                    bool(evaluations[label][study_id]["summary"]["critical_pass"])
                    for study_id in study_ids
                ),
                "delta_vs_deepseek_direct": round(
                    mean(values)
                    - mean(scores["DeepSeek v4.1 direct"][study_id] for study_id in study_ids),
                    2,
                ),
                "delta_vs_dsh": round(
                    mean(values) - mean(scores["DSH SAP"][study_id] for study_id in study_ids),
                    2,
                ),
            }
        )
    overall.sort(key=lambda item: item["mean_score"], reverse=True)

    category_names = list(
        dict.fromkeys(
            category
            for label in DISPLAY_ORDER
            for study_id in study_ids
            for category in evaluations[label][study_id]["summary"]["sap7_category_scores"]
        )
    )
    sap7 = []
    for category in category_names:
        row: dict[str, Any] = {"category": category}
        for label in DISPLAY_ORDER:
            values = [
                float(evaluations[label][study_id]["summary"]["sap7_category_scores"][category])
                for study_id in study_ids
                if category in evaluations[label][study_id]["summary"]["sap7_category_scores"]
            ]
            row[label] = round(mean(values), 2) if values else None
            row[f"{label} n"] = len(values)
        sap7.append(row)

    rubric_scores: dict[str, dict[str, list[float]]] = {
        label: defaultdict(list) for label in DISPLAY_ORDER
    }
    rubric_categories: dict[str, str] = {}
    for label in DISPLAY_ORDER:
        for study_id in study_ids:
            by_rubric: dict[str, list[float]] = defaultdict(list)
            for item in evaluations[label][study_id]["evaluations"]:
                if item["result"] == "na":
                    continue
                rubric_id = item["rubric_id"]
                rubric_categories[rubric_id] = item["category"]
                by_rubric[rubric_id].append(100 * item["score"] / item["max_score"])
            for rubric_id, values in by_rubric.items():
                rubric_scores[label][rubric_id].append(mean(values))
    rubrics = []
    for rubric_id in sorted(rubric_categories):
        row = {"rubric_id": rubric_id, "category": rubric_categories[rubric_id]}
        for label in DISPLAY_ORDER:
            values = rubric_scores[label].get(rubric_id, [])
            row[label] = round(mean(values), 2) if values else None
            row[f"{label} n"] = len(values)
        rubrics.append(row)

    study_rows = []
    for study_id in study_ids:
        row = {"study_id": study_id}
        row.update({label: scores[label][study_id] for label in DISPLAY_ORDER})
        study_rows.append(row)
    payload = {
        "frontier_batch": data["frontier_batch"],
        "dsh_batch": data["dsh_batch"],
        "native_batch": data["native_batch"],
        "judge_model": JUDGE_MODEL,
        "score_scale": "weighted study score 0-100; sum of 20 study scores 0-2000",
        "overall": overall,
        "sap7_categories": sap7,
        "rubric_scores": rubrics,
        "study_scores": study_rows,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "five-model-summary.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    write_csv(output_dir / "five-model-overall.csv", overall)
    write_csv(output_dir / "five-model-sap7.csv", sap7)
    write_csv(output_dir / "five-model-rubrics.csv", rubrics)
    write_csv(output_dir / "five-model-study-scores.csv", study_rows)
    (output_dir / "five-model-summary.md").write_text(
        render_markdown(payload), encoding="utf-8"
    )
    return payload


def render_markdown(payload: dict[str, Any]) -> str:
    lines = [
        "# Five-model SAP benchmark",
        "",
        f"Judge: `{payload['judge_model']}`. All five methods use the same 20 input snapshots.",
        "Scores are judge scores; a 20-study sum has a maximum of 2000.",
        "",
        "## Overall",
        "",
        "| Model | Scored | Sum / 2000 | Mean / 100 | Critical pass | vs DeepSeek direct | vs DSH |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in payload["overall"]:
        lines.append(
            f"| {row['model']} | {row['scored']} | {row['sum_of_study_scores']:.2f} | "
            f"{row['mean_score']:.2f} | {row['critical_pass_count']} | "
            f"{row['delta_vs_deepseek_direct']:+.2f} | {row['delta_vs_dsh']:+.2f} |"
        )
    lines += ["", "## Seven SAP categories (mean score / 100)", ""]
    lines.append("| Category | " + " | ".join(DISPLAY_ORDER) + " |")
    lines.append("|---|" + "---:|" * len(DISPLAY_ORDER))
    for row in payload["sap7_categories"]:
        lines.append(
        "| " + str(row["category"]) + " | "
            + " | ".join(
                f"{row[label]:.2f} (n={row[f'{label} n']})"
                if row[label] is not None else "—"
                for label in DISPLAY_ORDER
            ) + " |"
        )
    lines += [
        "",
        "## Every rubric item (mean study-level score / 100)",
        "",
        "| Rubric | Category | " + " | ".join(DISPLAY_ORDER) + " |",
        "|---|---|" + "---:|" * len(DISPLAY_ORDER),
    ]
    for row in payload["rubric_scores"]:
        lines.append(
            f"| {row['rubric_id']} | {row['category']} | "
            + " | ".join(
                f"{row[label]:.2f}" if row[label] is not None else "—"
                for label in DISPLAY_ORDER
            )
            + " |"
        )
    lines += ["", "Rubric averages first combine repeated items within a study, then average studies.", ""]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--frontier-batch", required=True)
    parser.add_argument(
        "--dsh-batch",
        help="Compare a later complete DSH batch against the input-matched frontier run",
    )
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    root = args.root.resolve()
    frontier = root / "benchmark" / "experiment" / "batches" / args.frontier_batch
    output_dir = (
        root / "benchmark" / "experiment" / "batches" / args.dsh_batch
        if args.dsh_batch else frontier
    )
    payload = summarize(collect(root, args.frontier_batch, args.dsh_batch), output_dir)
    print(json.dumps(payload["overall"], ensure_ascii=False, indent=2))
    print(f"Summary: {output_dir / 'five-model-summary.md'}")


if __name__ == "__main__":
    main()
