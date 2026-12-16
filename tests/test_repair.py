from __future__ import annotations

from sapgen.domain.models import (
    SAPIR,
    AnalysisMethodSpec,
    AnalysisRole,
    Endpoint,
    EndpointType,
    Estimand,
    EvidenceStatus,
    Severity,
    ValidationIssue,
    ValidationReport,
)
from sapgen.harness.fake import FakeHarnessAdapter
from sapgen.repair import ValidationRepairer


def _ir() -> SAPIR:
    return SAPIR(
        estimands=[
            Estimand(
                id="EST-1",
                objective="Estimate the endpoint",
                population="FAS",
                variable="Change from baseline",
                treatment_condition="A versus B",
                population_summary="Mean difference",
                endpoint_id="EP-1",
            )
        ]
    )


def _report() -> ValidationReport:
    return ValidationReport(
        issues=[
            ValidationIssue(
                code="TEST",
                severity=Severity.ERROR,
                module="analysis_design",
                message="Needs repair",
                path="estimands.0.variable",
            )
        ]
    )


def test_repair_preserves_valid_field_when_list_replacement_contains_null() -> None:
    replacement = _ir().model_dump(mode="json")["estimands"]
    replacement[0]["variable"] = "Change at Week 12"
    replacement[0]["population_summary"] = None
    harness = FakeHarnessAdapter(
        {"operations": [{"op": "replace", "path": "/estimands", "value": replacement}]}
    )
    repaired = ValidationRepairer(harness).repair(
        _ir(), _report(), source_context="Source", session_id="test"
    )
    assert repaired.estimands[0].variable == "Change at Week 12"
    assert repaired.estimands[0].population_summary == "Mean difference"


def test_repair_keeps_valid_operations_when_another_patch_is_invalid() -> None:
    harness = FakeHarnessAdapter(
        {
            "operations": [
                {"op": "replace", "path": "/estimands/0/variable", "value": "Week 12"},
                {"op": "replace", "path": "/estimands/0/population_summary", "value": None},
            ]
        }
    )
    repaired = ValidationRepairer(harness).repair(
        _ir(), _report(), source_context="Source", session_id="test"
    )
    assert repaired.estimands[0].variable == "Week 12"
    assert repaired.estimands[0].population_summary == "Mean difference"


def test_repair_fills_blank_population_summary_as_explicit_proposal() -> None:
    ir = _ir()
    ir.estimands[0].population_summary = ""
    ir.endpoints.append(
        Endpoint(
            id="EP-1",
            name="Response",
            endpoint_type=EndpointType.BINARY,
            definition="Response at Week 12",
            priority="primary",
        )
    )
    ir.analysis_methods.append(
        AnalysisMethodSpec(
            id="AN-1",
            estimand_id="EST-1",
            role=AnalysisRole.PRIMARY,
            endpoint_type=EndpointType.BINARY,
            analysis_population_id="FAS",
            model="Logistic regression",
            effect_measure="Odds ratio with 95% CI",
            test_method="Wald test",
        )
    )
    repaired = ValidationRepairer(FakeHarnessAdapter({"operations": []})).repair(
        ir, _report(), source_context="Source", session_id="test"
    )
    assert repaired.estimands[0].population_summary == "Odds ratio with 95% CI"
    assert repaired.estimands[0].provenance.status == EvidenceStatus.INFERRED
    assert any(item.id == "confirm-population-summary-EST-1" for item in repaired.clarifications)


def test_repair_recovers_missing_endpoint_reference_as_explicit_proposal() -> None:
    ir = _ir()
    report = ValidationReport(
        issues=[
            ValidationIssue(
                code="REF-EST-ENDPOINT",
                severity=Severity.ERROR,
                module="analysis_design",
                message="Missing endpoint",
                path="estimands.0.endpoint_id",
            )
        ]
    )
    repaired = ValidationRepairer(FakeHarnessAdapter({"operations": []})).repair(
        ir, report, source_context="Source", session_id="test"
    )
    assert repaired.endpoints[0].id == "EP-1"
    assert repaired.endpoints[0].provenance.status == EvidenceStatus.INFERRED
    assert any(item.id == "confirm-endpoint-reference-EP-1" for item in repaired.clarifications)


def test_repair_rebinds_exactly_matching_endpoint_text() -> None:
    ir = _ir()
    ir.estimands[0].endpoint_id = "UNKNOWN"
    ir.endpoints.append(
        Endpoint(
            id="EP-1",
            name="Change from baseline",
            endpoint_type=EndpointType.CONTINUOUS,
            definition="Change from baseline",
            priority="primary",
        )
    )
    repaired = ValidationRepairer(FakeHarnessAdapter({"operations": []})).repair(
        ir, _report(), source_context="Source", session_id="test"
    )
    assert repaired.estimands[0].endpoint_id == "EP-1"
    assert len(repaired.endpoints) == 1
