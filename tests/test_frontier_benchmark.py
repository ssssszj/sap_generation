from __future__ import annotations

from sapgen.experiment.dataset import load_json, write_json
from sapgen.experiment.frontier import FRONTIER_MODELS, JUDGE_MODEL, FrontierBenchmark


def test_frontier_summary_keeps_models_and_missing_scores_separate(tmp_path) -> None:
    benchmark = FrontierBenchmark.__new__(FrontierBenchmark)
    benchmark.batch_id = "frontier-test"
    benchmark.batch_dir = tmp_path
    benchmark.models = dict(FRONTIER_MODELS)
    benchmark.questions = [{"study_id": "study-a"}, {"study_id": "study-b"}]

    for name, study_id, score in (
        ("claude", "study-a", 80.0),
        ("claude", "study-b", 60.0),
        ("gpt", "study-a", 70.0),
    ):
        directory = benchmark._study_dir(name, study_id)
        write_json(directory / "generation.json", {"status": "complete"})
        write_json(
            directory / "evaluation.json",
            {"status": "complete", "summary": {"weighted_score": score}},
        )

    result = benchmark.summarize()

    assert result["judge_model"] == JUDGE_MODEL
    assert result["models"]["claude"]["mean_weighted_score"] == 70.0
    assert result["models"]["claude"]["evaluated"] == 2
    assert result["models"]["gpt"]["mean_weighted_score"] == 70.0
    assert result["models"]["gpt"]["evaluated"] == 1
    assert result["models"]["gemini"]["mean_weighted_score"] is None
    assert result["models"]["gemini"]["model"] == FRONTIER_MODELS["gemini"]
    assert result["paired_comparisons"][0] == {
        "left": "claude",
        "right": "gpt",
        "n": 1,
        "mean_delta": 10.0,
        "left_wins": 1,
        "ties": 0,
        "right_wins": 0,
    }
    assert len(load_json(tmp_path / "summary.json")["models"]) == 3
    assert len((tmp_path / "scores.csv").read_text(encoding="utf-8-sig").splitlines()) == 7
