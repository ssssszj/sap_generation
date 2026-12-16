from __future__ import annotations

import json
from io import BytesIO

from docx import Document
from fastapi.testclient import TestClient

from sapgen.api import create_app
from sapgen.config import Settings
from sapgen.generation import CHAPTER_PLAN
from sapgen.harness.fake import FakeHarnessAdapter
from sapgen.pipeline import SAPGenerationPipeline
from sapgen.storage import ProjectStore


def test_end_to_end_pipeline_writes_traceable_artifacts(tmp_path, project_root, demo_ir) -> None:
    database = tmp_path / "sapgen.sqlite3"
    data_dir = tmp_path / "data"
    store = ProjectStore(database)
    project = store.create_project("demo")
    pipeline = SAPGenerationPipeline(data_dir=data_dir, store=store)

    result = pipeline.run(
        project_id=project["id"],
        input_paths=[project_root / "examples" / "demo_protocol.txt"],
        seed_ir=demo_ir,
    )

    for path in (
        result.ir_path,
        result.validation_path,
        result.draft_markdown_path,
        result.docx_path,
        result.tfl_docx_path,
    ):
        assert __import__("pathlib").Path(path).exists()
    run = store.get_run(result.run_id)
    assert run["status"] == "completed"
    assert [event["event_type"] for event in run["events"]][-1] == "artifacts.exported"
    ir_payload = json.loads(__import__("pathlib").Path(result.ir_path).read_text(encoding="utf-8"))
    assert len(ir_payload["tfl_specs"]) >= 1
    assert ir_payload["decision_support"]
    assert any(
        item["id"] == "confirm-analysis-EST-PRIMARY" for item in ir_payload["clarifications"]
    )


def test_dsh_run_returns_both_formats_with_the_reviewed_table(tmp_path, demo_ir) -> None:
    chapter = {"body_markdown": "Before\n[[TABLE:summary]]\nAfter"}
    draft = chapter | {
        "tables": {"summary": {"headers": ["Group", "Result"], "rows": [["A", "Draft"]]}}
    }
    invalid_review = chapter | {"tables": {}}
    review = chapter | {
        "tables": {
            "summary": {"headers": ["Group", "Result"], "rows": [["A | B", "Reviewed\nDay 7"]]}
        }
    }
    harness = FakeHarnessAdapter(
        [
            draft,
            *[{"body_markdown": "Other chapter"} for _ in CHAPTER_PLAN[1:]],
            invalid_review,
            review,
            *[{"body_markdown": ""} for _ in CHAPTER_PLAN[1:]],
        ]
    )
    client = TestClient(create_app(Settings.load(tmp_path), harness=harness))
    project = client.post("/api/projects", json={"name": "Table export"}).json()
    project_path = f"/api/projects/{project['id']}"
    files = {"files": ("protocol.txt", b"Study protocol", "text/plain")}
    assert client.post(f"{project_path}/inputs", files=files).status_code == 201
    assert client.put(f"{project_path}/ir", json=demo_ir.model_dump(mode="json")).status_code == 200
    run = client.post(f"{project_path}/runs", data={"use_working_ir": "true"})
    assert run.status_code == 201, run.text

    artifacts = f"/api/runs/{run.json()['run_id']}/artifacts"
    markdown = client.get(f"{artifacts}/sap-draft.md")
    word = client.get(f"{artifacts}/sap-draft.docx")
    assert markdown.status_code == word.status_code == 200
    assert markdown.headers["content-type"].startswith("text/markdown")
    assert "| A \\| B | Reviewed<br>Day 7 |" in markdown.text
    assert "[[TABLE:" not in markdown.text
    assert word.headers["content-type"].endswith("wordprocessingml.document")
    document = Document(BytesIO(word.content))
    assert [cell.text for cell in document.tables[0].rows[1].cells] == ["A | B", "Reviewed\nDay 7"]
    assert [paragraph.text for paragraph in document.paragraphs][4:6] == ["Before", "After"]
    for paragraph in document.tables[0].cell(1, 0).paragraphs:
        assert paragraph._p.xpath("w:pPr/w:ind/@*") == ["0", "0", "0"]
    assert harness.calls[0]["schema"]["properties"]["tables"]["type"] == "object"
    assert "| A | Draft |" in harness.calls[len(CHAPTER_PLAN)]["user_prompt"]
