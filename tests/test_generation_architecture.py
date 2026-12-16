from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sapgen.domain.models import (
    SAPIR,
    Endpoint,
    EndpointType,
    EvidenceRef,
    EvidenceStatus,
    Provenance,
    SAPSection,
)
from sapgen.generation import (
    CHAPTER_BODY_MAX_CHARS,
    CHAPTER_PLAN,
    HarnessChapterGenerator,
    HarnessDraftReviewer,
    build_study_contract,
    chapter_ir_json,
)
from sapgen.harness.base import HarnessResponseError
from sapgen.harness.fake import FakeHarnessAdapter
from sapgen.ingest.documents import EvidenceChunk, EvidenceCorpus
from sapgen.ingest.extractor import OutcomeExtraction, SAPIRExtractor
from sapgen.modules.analysis_design import AnalysisDesignModule
from sapgen.modules.complex_data import ComplexDataModule
from sapgen.modules.quality_support import TFLSpecificationModule


def _provenance() -> dict:
    return {"status": "missing", "evidence": [], "note": None}


def test_outcome_schema_bounds_exploratory_inventory() -> None:
    schema = OutcomeExtraction.model_json_schema()
    assert schema["properties"]["endpoints"]["maxItems"] == 32


def test_large_mixed_endpoint_source_uses_separate_scopes() -> None:
    source = (
        "Primary Efficacy Endpoint: response at Week 4. "
        "Secondary Endpoint: score at Week 4. "
        "Exploratory Endpoints: scale score at each visit. "
        + "Protocol context. " * 700
    )
    assert SAPIRExtractor._should_split_endpoints(source)

    core = {"endpoints": [
        {"id": "EP-1", "name": "Response", "endpoint_type": "binary",
         "definition": "Response at Week 4", "timepoint": "Week 4", "priority": "primary"},
        {"id": "EP-2", "name": "Score", "endpoint_type": "continuous",
         "definition": "Score at Week 4", "timepoint": "Week 4", "priority": "secondary"},
    ]}
    exploratory = {"endpoints": [
        {"id": "EP-1", "name": "Scale score family", "endpoint_type": "continuous",
         "definition": "Scale scores over follow-up", "timepoint": "Each visit",
         "priority": "exploratory"},
    ]}
    harness = FakeHarnessAdapter([core, exploratory])
    corpus = EvidenceCorpus([
        EvidenceChunk("p", "protocol.txt", "page 1", source[:6000]),
        EvidenceChunk("p", "protocol.txt", "page 2", source[6000:]),
    ])

    outcomes = SAPIRExtractor(harness)._extract_split_endpoints(
        corpus, instruction="Inventory outcomes.", prior="Design extracted.",
        session_id="study", results={},
    )

    assert [item.priority for item in outcomes.endpoints] == [
        "primary", "secondary", "exploratory"
    ]
    assert len({item.id for item in outcomes.endpoints}) == 3
    assert len(harness.calls) == 2
    assert "CORE endpoint pass" in harness.calls[0]["user_prompt"]
    assert "EXPLORATORY endpoint pass" in harness.calls[1]["user_prompt"]


def test_exploratory_source_packet_keeps_both_headings_and_continuation() -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk("p", "protocol.txt", "page 1", "Primary Endpoint: response"),
        EvidenceChunk("p", "protocol.txt", "page 2", "Exploratory Efficacy Endpoints: A"),
        EvidenceChunk("p", "protocol.txt", "page 3", "B continues the exploratory list"),
        EvidenceChunk("p", "protocol.txt", "page 4", "Other Exploratory Endpoints: C"),
    ])

    packet = SAPIRExtractor._endpoint_scope_source(corpus, exploratory=True)

    assert "Exploratory Efficacy Endpoints: A" in packet
    assert "B continues the exploratory list" in packet
    assert "Other Exploratory Endpoints: C" in packet


def test_staged_extraction_merges_four_domain_responses() -> None:
    responses = [
        {
            "study": {
                "study_id": "S-1",
                "title": "Test study",
                "phase": None,
                "design": "Randomized parallel-group study",
                "treatment_arms": ["A", "B"],
                "randomization": "1:1",
                "blinding": None,
                "provenance": _provenance(),
            },
            "sample_size": {
                "planned_total": "100",
                "planned_per_group": {"A": "50", "B": "50"},
                "statistical_basis": "Protocol calculation",
                "dropout_assumption": None,
                "operational_constraints": None,
                "provenance": _provenance(),
            },
            "clarifications": [],
        },
        {
            "endpoints": [
                {
                    "id": "EP-1",
                    "name": "Outcome",
                    "endpoint_type": "continuous",
                    "definition": "Outcome at Week 4",
                    "timepoint": "Week 4",
                    "derivation": None,
                    "priority": "primary",
                    "provenance": _provenance(),
                }
            ],
            "derivation_rules": [],
            "clarifications": [],
        },
        {
            "estimands": [
                {
                    "id": "EST-1",
                    "objective": "Estimate change",
                    "population": "FAS",
                    "variable": "Outcome at Week 4",
                    "treatment_condition": "Treatment",
                    "intercurrent_event_strategies": [],
                    "population_summary": "Mean change",
                    "endpoint_id": "EP-1",
                    "provenance": _provenance(),
                }
            ],
            "clarifications": [],
        },
        {
            "analysis_populations": [
                {
                    "id": "FAS",
                    "name": "Full Analysis Set",
                    "definition": "All enrolled participants",
                    "denominator_rule": "Number in FAS",
                    "provenance": _provenance(),
                }
            ],
            "safety": None,
            "clarifications": [],
        },
        {
            "analysis_methods": [
                {
                    "id": "AN-1",
                    "role": "secondary",
                    "endpoint_type": "continuous",
                    "model": "Repeated-measures model",
                    "effect_measure": "Mean change",
                    "test_method": "Model-based contrast",
                    "provenance": _provenance(),
                }
            ],
            "intercurrent_events": [],
            "missing_data": {
                "-001": [
                    {
                        "id": "MD-1",
                        "estimand_id": "EST-1",
                        "reason": "Missing follow-up measurement",
                        "mechanism": "unresolved",
                        "primary_method": "Not specified",
                        "provenance": _provenance(),
                    }
                ]
            },
            "multiplicity": None,
            "clarifications": [],
        },
    ]
    harness = FakeHarnessAdapter(responses)
    corpus = EvidenceCorpus(
        chunks=[
            EvidenceChunk(source_id="x", document_name="p.txt", locator="block 1", text="Protocol")
        ]
    )

    ir, used_harness = SAPIRExtractor(harness).extract(
        corpus, session_id="staged", allow_fallback=False
    )

    assert used_harness is True
    assert ir.study.study_id == "S-1"
    assert ir.sample_size is not None
    assert ir.sample_size.planned_total == "100"
    assert ir.analysis_methods[0].estimand_id == "EST-1"
    assert ir.analysis_methods[0].analysis_population_id == "FAS"
    assert ir.analysis_methods[0].role.value == "supportive"
    assert ir.analysis_methods[0].provenance.status.value == "inferred"
    assert ir.missing_data[0].id == "MD-1"
    assert len(harness.calls) == 5
    assert [call["session_id"] for call in harness.calls] == [
        "staged-design",
        "staged-endpoints",
        "staged-estimands",
        "staged-populations-safety",
        "staged-analysis",
    ]


def test_staged_extraction_recovers_with_compact_source_after_harness_failure() -> None:
    class RecoveringHarness(FakeHarnessAdapter):
        def __init__(self) -> None:
            super().__init__(
                [
                    {
                        "study": {
                            "study_id": "S-1",
                            "title": "Recovery study",
                            "phase": None,
                            "design": "Single-arm study",
                            "treatment_arms": ["A"],
                            "randomization": None,
                            "blinding": None,
                            "provenance": _provenance(),
                        },
                        "clarifications": [],
                    },
                    {"endpoints": [], "derivation_rules": [], "clarifications": []},
                    {"estimands": [], "clarifications": []},
                    {"analysis_populations": [], "safety": None, "clarifications": []},
                    {
                        "analysis_methods": [],
                        "intercurrent_events": [],
                        "missing_data": [],
                        "multiplicity": None,
                        "clarifications": [],
                    },
                ]
            )
            self.failed = False

        def complete_json(self, **kwargs) -> dict:
            if not self.failed:
                self.failed = True
                self.calls.append(kwargs)
                raise HarnessResponseError("ended with max-tokens")
            return super().complete_json(**kwargs)

    corpus = EvidenceCorpus(
        chunks=[
            EvidenceChunk(
                source_id="x",
                document_name="p.txt",
                locator=f"block {index}",
                text=("Study design and endpoint analysis. " * 80),
            )
            for index in range(30)
        ]
    )
    harness = RecoveringHarness()

    ir, used_harness = SAPIRExtractor(harness).extract(
        corpus, session_id="recovery", allow_fallback=False
    )

    assert used_harness is True
    assert ir.study.study_id == "S-1"
    assert [call["session_id"] for call in harness.calls[:2]] == [
        "recovery-design",
        "recovery-design-compact-retry",
    ]
    assert "RECOVERY MODE" in harness.calls[1]["user_prompt"]
    assert len(harness.calls[1]["user_prompt"]) < len(harness.calls[0]["user_prompt"])


def test_ambiguous_method_binding_is_not_guessed() -> None:
    prior = {
        "endpoints": SimpleNamespace(
            endpoints=[
                SimpleNamespace(id="EP-1", name="Primary score"),
                SimpleNamespace(id="EP-2", name="Secondary score"),
            ]
        ),
        "estimands": SimpleNamespace(
            estimands=[
                SimpleNamespace(id="EST-1", endpoint_id="EP-1"),
                SimpleNamespace(id="EST-2", endpoint_id="EP-2"),
            ]
        ),
        "populations-safety": SimpleNamespace(
            analysis_populations=[
                SimpleNamespace(id="FAS", name="Full Analysis Set"),
                SimpleNamespace(id="SAF", name="Safety Set"),
            ]
        ),
    }
    raw = {
        "analysis_methods": [
            {
                "id": "AN-1", "role": "primary", "endpoint_type": "continuous",
                "model": "Linear model", "effect_measure": "Mean difference",
                "test_method": "Wald test", "provenance": _provenance(),
            }
        ],
        "clarifications": [],
    }
    result = SAPIRExtractor._normalize_stage_payload("analysis", raw, prior)

    assert result["analysis_methods"] == []
    assert result["clarifications"][0]["id"] == "confirm-incomplete-analysis-methods"

    raw["analysis_methods"][0]["rationale"] = "Primary score in Full Analysis Set"
    resolved = SAPIRExtractor._normalize_stage_payload("analysis", raw, prior)
    assert resolved["analysis_methods"][0]["estimand_id"] == "EST-1"
    assert resolved["analysis_methods"][0]["analysis_population_id"] == "FAS"
    assert resolved["analysis_methods"][0]["provenance"]["status"] == "inferred"


def test_partial_source_method_keeps_its_model_for_proposal_completion() -> None:
    prior = {
        "endpoints": SimpleNamespace(endpoints=[SimpleNamespace(
            id="EP-1", name="Primary score", priority="primary",
            endpoint_type=EndpointType.CONTINUOUS,
        )]),
        "estimands": SimpleNamespace(estimands=[SimpleNamespace(id="EST-1", endpoint_id="EP-1")]),
        "populations-safety": SimpleNamespace(analysis_populations=[SimpleNamespace(
            id="FAS", name="Full Analysis Set",
        )]),
    }
    result = SAPIRExtractor._normalize_stage_payload("analysis", {
        "analysis_methods": [{"id": "AN-1", "model": "ANCOVA", "provenance": _provenance()}],
        "clarifications": [],
    }, prior)
    method = result["analysis_methods"][0]
    assert method["model"] == "ANCOVA"
    assert method["effect_measure"] == "Not specified"
    assert method["estimand_id"] == "EST-1"


def test_secondary_endpoint_omission_triggers_source_only_recovery() -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk(
            "source-1", "protocol.txt", "block 1",
            "Primary endpoint: score. Secondary endpoint: response at Week 4.",
        )
    ])
    results = {"endpoints": SimpleNamespace(endpoints=[SimpleNamespace(priority="primary")])}
    assert SAPIRExtractor._needs_endpoint_recovery(results, corpus)


def test_explicit_primary_endpoint_table_triggers_partial_inventory_recovery() -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk(
            "source-1", "protocol.txt", "page 2",
            "Primary Endpoints\n"
            "Symptom score SS Questionnaire Continuous\n"
            "Response RR Interview Binary\n"
            "Event count EC Diary Count\n"
            "Secondary Endpoints\nQuality of life QOL Questionnaire Continuous",
        )
    ])
    results = {"endpoints": SimpleNamespace(endpoints=[
        SimpleNamespace(priority="primary"), SimpleNamespace(priority="secondary")
    ])}

    assert SAPIRExtractor._needs_endpoint_recovery(results, corpus)


def test_endpoint_recovery_packet_keeps_explicit_table_after_long_preamble() -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk("source-1", "protocol.txt", f"block {index}", "Background text. " * 320)
        for index in range(1, 5)
    ] + [EvidenceChunk(
        "source-1", "protocol.txt", "block 5",
        "Primary Endpoints\nSymptom score SS Continuous\nResponse RR Binary\n"
        "Event count EC Count\nSecondary Endpoints\nQuality of life QOL Continuous",
    )])

    packet = SAPIRExtractor._compact_stage_source(corpus, "endpoints")

    assert "Primary Endpoints" in packet
    assert "Event count EC Count" in packet


def test_explicit_primary_table_reconciles_clear_endpoint_hierarchy() -> None:
    corpus = EvidenceCorpus([EvidenceChunk(
        "source-1", "protocol.txt", "page 2",
        "Primary Endpoints\n"
        "Depression symptom score DSS Questionnaire Continuous\n"
        "Daily event count DEC Diary Count\n"
        "Secondary Endpoints\nQuality of life QOL Questionnaire Continuous",
    )])
    outcomes = SimpleNamespace(endpoints=[
        Endpoint(
            id="EP-1", name="Depression symptom score", endpoint_type=EndpointType.CONTINUOUS,
            definition="Depression symptom score at follow-up", priority="exploratory",
        ),
        Endpoint(
            id="EP-2", name="Daily event count", endpoint_type=EndpointType.COUNT,
            definition="Daily event count over follow-up", priority="secondary",
        ),
        Endpoint(
            id="EP-3", name="Quality of life", endpoint_type=EndpointType.CONTINUOUS,
            definition="Quality of life", priority="secondary",
        ),
    ])

    SAPIRExtractor._align_explicit_primary_table(outcomes, corpus)

    assert [item.priority for item in outcomes.endpoints] == [
        "primary", "primary", "secondary"
    ]
    assert outcomes.endpoints[0].provenance.status == EvidenceStatus.INFERRED
    assert outcomes.endpoints[0].provenance.evidence[-1].quote.startswith(
        "Depression symptom score"
    )


def test_complex_data_references_are_normalized_or_withheld() -> None:
    prior = {
        "endpoints": SimpleNamespace(endpoints=[]),
        "estimands": SimpleNamespace(estimands=[
            SimpleNamespace(id="EST-001", endpoint_id="EP-1"),
            SimpleNamespace(id="EST-002", endpoint_id="EP-2"),
        ]),
        "populations-safety": SimpleNamespace(analysis_populations=[]),
    }
    result = SAPIRExtractor._normalize_stage_payload("analysis", {
        "analysis_methods": [],
        "intercurrent_events": [
            {"id": "ICE-1", "estimand_id": "ESTIMAND-001", "provenance": _provenance()},
            {"id": "ICE-2", "estimand_id": "unknown", "provenance": _provenance()},
        ],
        "missing_data": [
            {"id": "MD-1", "estimand_id": "est-002", "provenance": _provenance()},
        ],
        "clarifications": [],
    }, prior)

    assert [item["id"] for item in result["intercurrent_events"]] == ["ICE-1"]
    assert result["intercurrent_events"][0]["estimand_id"] == "EST-001"
    assert result["intercurrent_events"][0]["provenance"]["status"] == "inferred"
    assert result["missing_data"][0]["estimand_id"] == "EST-002"
    assert result["clarifications"][0]["id"] == "confirm-incomplete-complex-data-bindings"


def test_safety_only_population_does_not_receive_primary_efficacy_method(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.analysis_populations = [ir.analysis_populations[1]]
    AnalysisDesignModule().enrich(ir)

    assert any(item.id == "FAS-PROPOSED" for item in ir.analysis_populations)
    assert ir.analysis_methods[0].analysis_population_id == "FAS-PROPOSED"


def test_missing_source_method_triggers_targeted_recovery() -> None:
    responses = [
        {
            "study": {
                "study_id": "S-1", "title": "Test study", "design": "Randomized study",
                "treatment_arms": ["A", "B"], "provenance": _provenance(),
            },
            "clarifications": [],
        },
        {
            "endpoints": [{
                "id": "EP-1", "name": "Primary score", "endpoint_type": "continuous",
                "definition": "Primary score at Week 4", "priority": "primary",
                "provenance": _provenance(),
            }],
            "derivation_rules": [], "clarifications": [],
        },
        {
            "estimands": [{
                "id": "EST-1", "objective": "Compare primary score", "population": "FAS",
                "variable": "Primary score", "treatment_condition": "A versus B",
                "population_summary": "Mean difference", "endpoint_id": "EP-1",
                "provenance": _provenance(),
            }],
            "clarifications": [],
        },
        {
            "analysis_populations": [{
                "id": "FAS", "name": "Full Analysis Set", "definition": "All randomized",
                "provenance": _provenance(),
            }],
            "safety": None, "clarifications": [],
        },
        {
            "analysis_methods": [], "intercurrent_events": [], "missing_data": [],
            "multiplicity": None, "clarifications": [],
        },
        {
            "analysis_methods": [{
                "id": "AN-1", "estimand_id": "EST-1", "role": "primary",
                "endpoint_type": "continuous", "analysis_population_id": "FAS",
                "model": "ANCOVA", "effect_measure": "Adjusted mean difference",
                "test_method": "Wald test", "provenance": _provenance(),
            }],
            "intercurrent_events": [], "missing_data": [], "multiplicity": None,
            "clarifications": [],
        },
    ]
    harness = FakeHarnessAdapter(responses)
    corpus = EvidenceCorpus([
        EvidenceChunk("x", "p.txt", "block 1", "Statistical analysis uses ANCOVA for the primary score.")
    ])
    ir, _ = SAPIRExtractor(harness).extract(corpus, session_id="recovery", allow_fallback=False)
    assert ir.analysis_methods[0].model == "ANCOVA"
    assert harness.calls[-1]["session_id"] == "recovery-method-coverage-analysis-compact-retry"


def test_confirmed_evidence_requires_a_matching_source_quote() -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk("source-1", "protocol.txt", "block 1", "Primary score at Week 4")
    ])
    ir = SAPIR(endpoints=[Endpoint(
        id="EP-1", name="Primary score", endpoint_type=EndpointType.CONTINUOUS,
        definition="Score at Week 4", priority="primary",
        provenance=Provenance(
            status=EvidenceStatus.CONFIRMED,
            evidence=[EvidenceRef(
                source_id="source-1", document_name="protocol.txt", locator="block 1",
                quote="Primary score at Week 4",
            )],
        ),
    )])
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.status == EvidenceStatus.CONFIRMED

    ir.endpoints[0].provenance.evidence[0].locator = "block 1 / Primary endpoint"
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.status == EvidenceStatus.CONFIRMED

    ir.endpoints[0].provenance.evidence[0].locator = "page 1"
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.evidence[0].locator == "block 1"

    ir.endpoints[0].provenance.evidence[0].document_name = "original_protocol.pdf"
    ir.endpoints[0].provenance.evidence[0].locator = "page 3, block 2"
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.status == EvidenceStatus.CONFIRMED
    assert ir.endpoints[0].provenance.evidence[0].document_name == "protocol.txt"
    assert ir.endpoints[0].provenance.evidence[0].locator == "block 1"

    ir.endpoints[0].provenance.evidence[0].quote = "A statement absent from the protocol"
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.status == EvidenceStatus.INFERRED


def test_source_alias_is_reconciled_only_for_an_unambiguous_exact_quote() -> None:
    quote = "The primary outcome is assessed at the scheduled Week 4 visit."
    corpus = EvidenceCorpus([
        EvidenceChunk("hash-1", "protocol_input.txt", "block 2", quote),
        EvidenceChunk("hash-1", "protocol_input.txt", "block 5", quote),
    ])
    ir = SAPIR(endpoints=[Endpoint(
        id="EP-1", name="Primary outcome", endpoint_type=EndpointType.BINARY,
        definition="Response at Week 4", priority="primary",
        provenance=Provenance(
            status=EvidenceStatus.CONFIRMED,
            evidence=[EvidenceRef(
                source_id="original.pdf", document_name="original.pdf",
                locator="page 3", quote=quote,
            )],
        ),
    )])

    SAPIRExtractor._verify_provenance(ir, corpus)
    ref = ir.endpoints[0].provenance.evidence[0]
    assert ir.endpoints[0].provenance.status == EvidenceStatus.CONFIRMED
    assert (ref.source_id, ref.document_name, ref.locator) == (
        "hash-1", "protocol_input.txt", "block 2"
    )

    ir.endpoints[0].provenance.status = EvidenceStatus.CONFIRMED
    ref.source_id = "original.pdf"
    ref.document_name = "original.pdf"
    corpus.chunks.append(EvidenceChunk("hash-2", "other.txt", "block 1", quote))
    SAPIRExtractor._verify_provenance(ir, corpus)
    assert ir.endpoints[0].provenance.status == EvidenceStatus.INFERRED


def test_chapter_generation_and_review_receive_relevant_source(demo_ir) -> None:
    corpus = EvidenceCorpus([
        EvidenceChunk("source-1", "protocol.txt", "block 1", "Statistical analysis uses ANCOVA.")
    ])
    writer = FakeHarnessAdapter([
        {"body_markdown": "Draft"} for _ in CHAPTER_PLAN
    ])
    HarnessChapterGenerator(writer).generate(demo_ir, session_id="draft", corpus=corpus)
    methods_call = next(
        call for call in writer.calls if call["session_id"] == "draft-06"
    )
    assert "Statistical analysis uses ANCOVA." in methods_call["user_prompt"]

    reviewer = FakeHarnessAdapter([
        {"issues": [], "body_markdown": ""} for _ in CHAPTER_PLAN
    ])
    HarnessDraftReviewer(reviewer).review(demo_ir, session_id="review", corpus=corpus)
    assert "Statistical analysis uses ANCOVA." in reviewer.calls[5]["user_prompt"]


def test_chapter_ir_limits_unrelated_lists_but_keeps_method_bindings(demo_ir) -> None:
    method_context = chapter_ir_json(demo_ir, "section-methods")
    overview_context = chapter_ir_json(demo_ir, "section-overview")
    assert '"endpoints"' in method_context
    assert '"analysis_populations"' in method_context
    assert '"tfl_specs"' not in method_context
    assert '"endpoints"' not in overview_context


def test_tfl_shells_cover_secondary_endpoints_beyond_six(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    for number in range(2, 9):
        ir.endpoints.append(ir.endpoints[0].model_copy(update={
            "id": f"EP-{number}", "name": f"Secondary outcome {number}",
            "priority": "secondary",
        }))
    TFLSpecificationModule().enrich(ir)
    assert len(ir.tfl_specs) == 8


def test_chapter_generation_carries_every_previous_chapter(demo_ir) -> None:
    responses = [
        {"body_markdown": f"Unique body for chapter {index}"}
        for index in range(1, len(CHAPTER_PLAN) + 1)
    ]
    harness = FakeHarnessAdapter(responses)

    sections = HarnessChapterGenerator(harness).generate(demo_ir, session_id="draft")

    assert len(sections) == len(CHAPTER_PLAN)
    assert len(harness.calls) == len(CHAPTER_PLAN)
    for index, call in enumerate(harness.calls, start=1):
        for previous in range(1, index):
            assert f"Unique body for chapter {previous}" in call["user_prompt"]
        assert f"Unique body for chapter {index}" not in call["user_prompt"]


def test_chapter_generation_retries_with_compact_evidence(demo_ir) -> None:
    class OneFailureHarness(FakeHarnessAdapter):
        def complete_json(self, **kwargs) -> dict:
            if kwargs["session_id"] == "draft-03":
                self.calls.append(kwargs)
                raise HarnessResponseError("ended with max-tokens")
            return super().complete_json(**kwargs)

    corpus = EvidenceCorpus([
        EvidenceChunk("source-1", "protocol.txt", "block 1", "Primary endpoint " * 5000)
    ])
    harness = OneFailureHarness([
        {"body_markdown": f"Chapter {index}"}
        for index in range(1, len(CHAPTER_PLAN) + 1)
    ])

    sections = HarnessChapterGenerator(harness).generate(
        demo_ir, session_id="draft", corpus=corpus
    )

    full = next(call for call in harness.calls if call["session_id"] == "draft-03")
    compact = next(
        call for call in harness.calls if call["session_id"] == "draft-03-compact"
    )
    assert len(compact["user_prompt"]) < len(full["user_prompt"])
    assert '"endpoints"' in compact["user_prompt"]
    assert sections[2].body_markdown == "Chapter 3"


def test_chapter_generation_uses_structured_fallback_after_two_failures(demo_ir) -> None:
    class TwoFailuresHarness(FakeHarnessAdapter):
        def complete_json(self, **kwargs) -> dict:
            if kwargs["session_id"] in {"draft-03", "draft-03-compact"}:
                self.calls.append(kwargs)
                raise HarnessResponseError("ended with max-tokens")
            return super().complete_json(**kwargs)

    harness = TwoFailuresHarness([
        {"body_markdown": f"Chapter {index}"}
        for index in range(1, len(CHAPTER_PLAN))
    ])

    with pytest.warns(UserWarning, match="structured SAP-IR fallback"):
        sections = HarnessChapterGenerator(harness).generate(demo_ir, session_id="draft")

    assert len(sections) == len(CHAPTER_PLAN)
    assert "Endpoint inventory" in sections[2].body_markdown
    assert demo_ir.endpoints[0].name in sections[2].body_markdown
    assert [item.id for item in demo_ir.generated_sections] == [
        item[0] for item in CHAPTER_PLAN
    ]


def test_chapter_guidance_is_scoped_and_keeps_evidence_boundary(demo_ir) -> None:
    harness = FakeHarnessAdapter(
        [{"body_markdown": "Draft"} for _ in CHAPTER_PLAN]
    )
    sections = HarnessChapterGenerator(harness).generate(demo_ir, session_id="draft")

    endpoint_prompt = harness.calls[2]["user_prompt"]
    assert "GENERAL CHAPTER GUIDANCE" in endpoint_prompt
    assert "treatment, population, variable, intercurrent-event strategy" in endpoint_prompt
    assert "not study evidence or mandatory choices" in endpoint_prompt
    assert "routine monitoring" not in endpoint_prompt

    reviewer = FakeHarnessAdapter(
        [{"issues": [], "body_markdown": ""} for _ in sections]
    )
    HarnessDraftReviewer(reviewer).review(demo_ir, session_id="review")
    assert "treatment, population, variable, intercurrent-event strategy" in (
        reviewer.calls[2]["user_prompt"]
    )


def test_final_review_applies_only_named_chapter_revisions(demo_ir) -> None:
    demo_ir.generated_sections = [
        SAPSection(id="one", title="One", body_markdown="Original one"),
        SAPSection(id="two", title="Two", body_markdown="Original two"),
    ]
    harness = FakeHarnessAdapter(
        [
            {"issues": [], "body_markdown": ""},
            {
                "issues": ["Population binding was inconsistent."],
                "body_markdown": "Revised two",
            },
        ]
    )

    HarnessDraftReviewer(harness).review(demo_ir, session_id="review")

    assert demo_ir.generated_sections[0].body_markdown == "Original one"
    assert demo_ir.generated_sections[1].body_markdown == "Revised two"
    assert len(harness.calls) == 2
    assert [call["session_id"] for call in harness.calls] == ["review-01", "review-02"]
    assert "CURRENT CHAPTER 1: One [one]\nOriginal one" in harness.calls[0]["user_prompt"]
    assert "[two] Two: Original two" in harness.calls[0]["user_prompt"]
    assert "CURRENT CHAPTER 2: Two [two]\nOriginal two" in harness.calls[1]["user_prompt"]
    assert "[one] One: Original one" in harness.calls[1]["user_prompt"]


def test_final_review_keeps_chapter_after_two_harness_failures(demo_ir) -> None:
    class FailingHarness:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def complete_json(self, **kwargs) -> dict:
            self.calls.append(kwargs["session_id"])
            raise HarnessResponseError("ended with max-tokens")

    demo_ir.generated_sections = [SAPSection(id="one", title="One", body_markdown="Original one")]
    harness = FailingHarness()

    with pytest.warns(UserWarning, match="keeping the generated chapter"):
        HarnessDraftReviewer(harness).review(demo_ir, session_id="review")

    assert demo_ir.generated_sections[0].body_markdown == "Original one"
    assert harness.calls == ["review-01", "review-01-retry"]


def test_final_review_retries_an_overlong_chapter(demo_ir) -> None:
    demo_ir.generated_sections = [SAPSection(id="one", title="One", body_markdown="Original one")]
    harness = FakeHarnessAdapter(
        [
            {
                "issues": ["Too verbose."],
                "body_markdown": "x" * (CHAPTER_BODY_MAX_CHARS + 1),
            },
            {"issues": ["Condensed."], "body_markdown": "Revised one"},
        ]
    )

    HarnessDraftReviewer(harness).review(demo_ir, session_id="review")

    assert demo_ir.generated_sections[0].body_markdown == "Revised one"
    assert [call["session_id"] for call in harness.calls] == [
        "review-01",
        "review-01-retry",
    ]


def test_final_review_allows_bounded_growth_for_an_already_long_chapter(demo_ir) -> None:
    original = "x" * 12_500
    revised = "y" * 13_000
    demo_ir.generated_sections = [SAPSection(id="one", title="One", body_markdown=original)]
    harness = FakeHarnessAdapter(
        [{"issues": ["A concise correction was applied."], "body_markdown": revised}]
    )

    HarnessDraftReviewer(harness).review(demo_ir, session_id="review")

    assert demo_ir.generated_sections[0].body_markdown == revised
    assert len(harness.calls) == 1
    assert harness.calls[0]["schema"]["properties"]["body_markdown"]["maxLength"] == 14_500


def test_study_contract_carries_primary_method_and_missing_rule(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].name = "Week 4 responder"
    ir.endpoints[0].definition = "Response at Week 4"
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Week 4"
    AnalysisDesignModule().enrich(ir)
    ComplexDataModule().enrich(ir)

    contract = json.loads(build_study_contract(ir))

    assert contract["primary_analyses"][0]["estimand_id"] == ir.estimands[0].id
    assert contract["primary_analyses"][0]["model"]
    assert contract["primary_missing_data"][0]["primary_method"]
    assert contract["primary_intercurrent_events"]
