"""Regressions for cross-file Chinese studies, with entirely synthetic sources."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.annotations import FreeText

from sapgen.api import create_app
from sapgen.config import Settings
from sapgen.generation import CHAPTER_PLAN
from sapgen.harness.fake import FakeHarnessAdapter
from sapgen.ingest.documents import DocumentIngestor, EvidenceChunk, EvidenceCorpus
from sapgen.ingest.selection import (
    Budget,
    complete_with_sources,
    expand,
    select,
    source_coverage,
    tokens,
)


def _corpus(reverse: bool = False) -> EvidenceCorpus:
    records = [
        EvidenceChunk("a", "01.方案.docx", "p1", "背景。" * 42000 +
                      "随机双盲，样本量为八十例。"),
        EvidenceChunk("b", "02.eCRF.pdf", "page 19", "访视日期(VISDAT)"),
    ]
    return EvidenceCorpus(list(reversed(records)) if reverse else records)


def _request(corpus, adapter, compact=False):
    return complete_with_sources(
        adapter, corpus=corpus, task="design", terms=["random", "sample size", "visit"],
        prefix="SOURCE MATERIALS\n", suffix="\nEND OF SOURCES",
        system_prompt="Design", schema={"type": "object"}, session_id="test-design",
        compact=compact,
    )


@pytest.mark.parametrize("reverse", [False, True])
def test_long_chinese_source_never_starves_second_file(reverse):
    corpus = _corpus(reverse)
    packet, selected = select(corpus.chunks, ["blind", "visit", "sample size"], 1600)
    assert "八十例" in packet and "VISDAT" in packet
    assert tokens(packet) <= 1600
    assert {c.document_name for c in selected} == {"01.方案.docx", "02.eCRF.pdf"}
    assert len(corpus.to_prompt(max_chars=750)) <= 750


def test_two_character_queries_and_normalization():
    assert {"双盲", "盲法", "访视"} <= expand(["blind", "visit"])
    chunks = [
        EvidenceChunk("x", "a.txt", "p1", "套话" * 3000),
        EvidenceChunk("x", "a.txt", "p2", "随机双盲。"),
    ]
    result, _ = select(chunks, ["双盲"], 350, focused=True, include_first=0)
    assert "随机双盲" in result


def test_context_reserve_and_full_then_smaller_inference(monkeypatch):
    monkeypatch.setenv("SAPGEN_EVIDENCE_MODE", "auto")
    monkeypatch.setenv("SAPGEN_CONTEXT_TOKENS", "700000")
    harness = FakeHarnessAdapter([{}, {}])
    harness.config = SimpleNamespace(max_tokens=3000, model="example")
    corpus = _corpus()
    _request(corpus, harness)
    assert corpus.requests[0]["selection"] == "full"
    assert corpus.chunks[0].text in harness.calls[0]["user_prompt"]
    monkeypatch.setenv("SAPGEN_CONTEXT_TOKENS", "12500")
    _request(corpus, harness)
    request = corpus.requests[1]
    assert request["selection"] == "ranked"
    assert request["evidence_tokens_estimate"] <= request["evidence_budget_tokens"]
    assert request["reserved_output_tokens"] == 3000
    assert "VISDAT" in harness.calls[1]["user_prompt"]
    assert "八十例" in harness.calls[1]["user_prompt"]
    assert Budget.for_call(harness, "", "", {}).available > Budget.for_call(
        harness, "instruction", "大量背景" * 100, {}
    ).available


def test_too_small_context_fails_before_any_request(monkeypatch):
    monkeypatch.setenv("SAPGEN_CONTEXT_TOKENS", "1024")
    harness = FakeHarnessAdapter([{}])
    with pytest.raises(ValueError, match="source budget"):
        _request(_corpus(), harness)
    assert not harness.calls


def test_annotation_only_page_and_visits_are_preserved(tmp_path):
    writer = PdfWriter()
    for page, visit in enumerate(("Baseline", "Day 15")):
        writer.add_blank_page(500, 800)
        parent = writer.add_outline_item(visit, page)
        writer.add_outline_item("Blood test (LB)", page, parent=parent)
        writer.add_annotation(
            page, FreeText(text="LBPERF $4. (1=Yes 2=No)", rect=(30, 70, 150, 90))
        )
    path = tmp_path / "eCRF.pdf"
    writer.write(path)
    corpus = DocumentIngestor().ingest([path])
    assert [c.section for c in corpus.chunks] == ["Baseline / Blood test (LB)",
                                                  "Day 15 / Blood test (LB)"]
    assert [c.fields[0].name for c in corpus.chunks] == ["LBPERF", "LBPERF"]
    assert "1=Yes 2=No" in corpus.chunks[1].text
    report = source_coverage(corpus)
    assert report["documents"][path.name]["field_annotations"] == 2
    assert report["documents"][path.name]["annotated_pages"] == 2
    assert report["documents"][path.name]["selected_blocks"] == 0


def test_failed_attempt_is_distinct_from_accepted_source():
    class Failing:
        def complete_json(self, **kwargs):
            raise RuntimeError("unavailable")

    corpus = _corpus()
    with pytest.raises(RuntimeError):
        _request(corpus, Failing())
    assert corpus.requests[0]["status"] == "failed"
    assert source_coverage(corpus)["documents"]["02.eCRF.pdf"]["selected_blocks"] == 0


def test_app_returns_real_coverage_and_no_fabricated_citations(tmp_path, demo_ir):
    harness = FakeHarnessAdapter(
        [{"body_markdown": "Synthetic draft"} for _ in CHAPTER_PLAN]
        + [{"body_markdown": ""} for _ in CHAPTER_PLAN]
    )
    client = TestClient(create_app(Settings.load(tmp_path), harness=harness))
    pid = client.post("/api/projects", json={"name": "Balanced sources"}).json()["id"]
    path = f"/api/projects/{pid}"
    files = [
        ("files", ("protocol.txt", "随机分配。样本量为八十例。".encode())),
        ("files", ("eCRF.txt", b"Patient assessment. VISDAT")),
    ]
    assert client.post(path + "/inputs", files=files).status_code == 201
    assert client.put(path + "/ir", json=demo_ir.model_dump(mode="json")).status_code == 200
    result = client.post(path + "/runs", data={"use_working_ir": "true"}).json()
    report = client.get(f"/api/runs/{result['run_id']}/artifacts/evidence-coverage.json")
    assert report.status_code == 200
    data = report.json()
    assert len(data["requests"]) == 2 * len(CHAPTER_PLAN)
    assert data["documents"] == result["metadata"]["source_coverage"]
    assert data["documents"]["eCRF.txt"]["requests_with_source"] == 2 * len(CHAPTER_PLAN)
    assert data["documents"]["eCRF.txt"]["ir_citations"] == 0
    assert any("eCRF.txt" in warning for warning in data["warnings"])
    assert all("VISDAT" in entry["user_prompt"] for entry in harness.calls)
    assert "VISDAT" not in report.text


def test_empty_input_is_reported_before_generation(tmp_path):
    harness = FakeHarnessAdapter([{}])
    client = TestClient(create_app(Settings.load(tmp_path), harness=harness))
    pid = client.post("/api/projects", json={"name": "Check inputs"}).json()["id"]
    path = f"/api/projects/{pid}"
    files = [("files", ("protocol.txt", b"Study")), ("files", ("eCRF.txt", b" "))]
    assert client.post(path + "/inputs", files=files).status_code == 201
    result = client.post(path + "/runs", data={"allow_harness_fallback": "false"})
    assert result.status_code == 500
    assert "eCRF.txt" in result.json()["detail"]
    assert not harness.calls
