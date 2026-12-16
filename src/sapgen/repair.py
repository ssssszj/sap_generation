from __future__ import annotations

import re
from copy import deepcopy
from typing import Any, Literal

from pydantic import Field, ValidationError

from sapgen.domain.models import (
    SAPIR,
    Endpoint,
    EndpointType,
    EvidenceStatus,
    Provenance,
    StrictModel,
    ValidationReport,
)
from sapgen.harness.base import HarnessAdapter
from sapgen.ingest.documents import EvidenceCorpus
from sapgen.ingest.selection import complete_with_sources
from sapgen.modules.analysis_design import AnalysisDesignModule
from sapgen.modules.common import add_clarification


class RepairOperation(StrictModel):
    op: Literal["add", "replace", "remove"]
    path: str
    value: Any | None = None


class RepairPlan(StrictModel):
    operations: list[RepairOperation] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)


class ValidationRepairer:
    """Apply small, reviewable JSON-pointer patches instead of regenerating the whole IR."""

    def __init__(self, harness: HarnessAdapter) -> None:
        self.harness = harness

    def repair(
        self,
        ir: SAPIR,
        report: ValidationReport,
        *,
        source_context: str = "",
        corpus: EvidenceCorpus | None = None,
        session_id: str,
    ) -> SAPIR:
        errors = [item for item in report.issues if item.severity.value == "error"]
        if not errors:
            return ir
        payload = complete_with_sources(
            self.harness, corpus=corpus, task="repair",
            terms=["analysis", "endpoint", "estimand", "population", "missing", "safety"],
            focused=True,
            system_prompt=(
                "You repair a clinical-trial SAP intermediate representation. Return the smallest "
                "RFC-6901-style JSON-pointer patch that resolves structural validation errors. "
                "Use only source-supported facts. If a decision is unsupported, remove the invalid "
                "record and add or preserve a precise clarification; never invent a replacement."
            ),
            prefix=(
                "VALIDATION ERRORS\n"
                f"{ValidationReport(issues=errors).model_dump_json(indent=2)}\n\n"
                "CURRENT SAP-IR\n"
                f"{ir.model_dump_json(indent=2, exclude={'generated_sections'})}\n\n"
                f"SOURCE MATERIALS\n{source_context}"
            ),
            schema=RepairPlan.model_json_schema(),
            session_id=session_id,
        )
        plan = RepairPlan.model_validate(payload)
        original = ir.model_dump(mode="json")
        document = deepcopy(original)
        try:
            for operation in plan.operations:
                self._apply(document, operation)
            return self._finalize(SAPIR.model_validate(document))
        except (ValidationError, ValueError, KeyError, IndexError, TypeError):
            pass

        # A repair response may replace an entire list while accidentally setting
        # previously valid required fields to null. Keep the valid original values.
        try:
            self._restore_invalid_fields(document, original)
            return self._finalize(SAPIR.model_validate(document))
        except (ValidationError, ValueError, KeyError, IndexError, TypeError):
            pass

        # Retain independent valid operations if one patch is malformed.
        document = deepcopy(original)
        for operation in plan.operations:
            candidate = deepcopy(document)
            try:
                self._apply(candidate, operation)
                document = SAPIR.model_validate(candidate).model_dump(mode="json")
            except (ValidationError, ValueError, KeyError, IndexError, TypeError):
                continue
        return self._finalize(SAPIR.model_validate(document))

    @staticmethod
    def _finalize(ir: SAPIR) -> SAPIR:
        endpoints = {endpoint.id: endpoint for endpoint in ir.endpoints}
        for estimand in ir.estimands:
            if estimand.endpoint_id not in endpoints:
                variable_key = re.sub(r"\W+", " ", estimand.variable.casefold()).strip()
                matches = [
                    item
                    for item in endpoints.values()
                    if variable_key
                    and variable_key
                    in {
                        re.sub(r"\W+", " ", item.name.casefold()).strip(),
                        re.sub(r"\W+", " ", item.definition.casefold()).strip(),
                    }
                ]
                if len(matches) == 1:
                    estimand.endpoint_id = matches[0].id
                    estimand.provenance = Provenance(
                        status=EvidenceStatus.INFERRED,
                        evidence=list(estimand.provenance.evidence),
                        note="Endpoint reference matched by exact endpoint text; confirm the binding.",
                    )
                    add_clarification(
                        ir,
                        item_id=f"confirm-endpoint-binding-{estimand.id}",
                        module="analysis_design",
                        question=f"请确认估计目标 {estimand.id} 与终点 {matches[0].id} 的对应关系。",
                        paths=["endpoints", "estimands"],
                    )
                else:
                    method = next(
                        (item for item in ir.analysis_methods if item.estimand_id == estimand.id),
                        None,
                    )
                    endpoint = Endpoint(
                        id=estimand.endpoint_id,
                        name=estimand.variable or estimand.objective,
                        endpoint_type=(
                            method.endpoint_type if method is not None else EndpointType.OTHER
                        ),
                        definition=estimand.variable or estimand.objective,
                        priority=(
                            "primary"
                            if method is not None and method.role.value == "primary"
                            else "secondary"
                        ),
                        provenance=Provenance(
                            status=EvidenceStatus.INFERRED,
                            evidence=list(estimand.provenance.evidence),
                            note=(
                                "Proposed endpoint frame reconstructed from the extracted estimand; "
                                "confirm the source definition and hierarchy."
                            ),
                        ),
                    )
                    ir.endpoints.append(endpoint)
                    endpoints[endpoint.id] = endpoint
                    add_clarification(
                        ir,
                        item_id=f"confirm-endpoint-reference-{endpoint.id}",
                        module="analysis_design",
                        question=f"请确认估计目标 {estimand.id} 引用的终点 {endpoint.id} 的定义和层级。",
                        paths=["endpoints", "estimands"],
                    )
            if estimand.population_summary.strip() not in {"", "TBD", "待确认"}:
                continue
            endpoint = endpoints.get(estimand.endpoint_id)
            if endpoint is None:
                continue
            method = next(
                (
                    item
                    for item in ir.analysis_methods
                    if item.estimand_id == estimand.id and item.effect_measure.strip()
                ),
                None,
            )
            estimand.population_summary = (
                method.effect_measure
                if method is not None
                else AnalysisDesignModule._population_summary(endpoint.endpoint_type)
            )
            estimand.provenance = Provenance(
                status=EvidenceStatus.INFERRED,
                evidence=list(estimand.provenance.evidence),
                note="Proposed population summary inferred from the analysis method; confirm before use.",
            )
            add_clarification(
                ir,
                item_id=f"confirm-population-summary-{estimand.id}",
                module="analysis_design",
                question=(
                    f"请确认估计目标 {estimand.id} 的总体汇总量及其置信区间。"
                ),
                paths=["estimands", "analysis_methods"],
            )
        return ir

    @staticmethod
    def _restore_invalid_fields(document: dict[str, Any], original: dict[str, Any]) -> None:
        try:
            SAPIR.model_validate(document)
        except ValidationError as exc:
            locations = [error["loc"] for error in exc.errors()]
        else:
            return
        for location in locations:
            current: Any = document
            previous: Any = original
            try:
                for part in location[:-1]:
                    current = current[part]
                    previous = previous[part]
                    if (
                        isinstance(current, dict)
                        and isinstance(previous, dict)
                        and current.get("id") != previous.get("id")
                    ):
                        raise KeyError("record changed")
                key = location[-1]
                value = previous[key]
                if isinstance(current, (dict, list)):
                    current[key] = deepcopy(value)
            except (KeyError, IndexError, TypeError):
                continue

    @staticmethod
    def _apply(document: dict[str, Any], operation: RepairOperation) -> None:
        if not operation.path.startswith("/"):
            raise ValueError(f"Repair path must be an absolute JSON pointer: {operation.path}")
        parts = [
            part.replace("~1", "/").replace("~0", "~") for part in operation.path[1:].split("/")
        ]
        if not parts or parts[0] in {"schema_version", "created_at"}:
            raise ValueError(f"Repair path is not allowed: {operation.path}")
        parent: Any = document
        for part in parts[:-1]:
            parent = parent[int(part)] if isinstance(parent, list) else parent[part]
        key = parts[-1]
        if operation.op == "remove":
            if isinstance(parent, list):
                parent.pop(int(key))
            else:
                parent.pop(key, None)
            return
        value = operation.value
        if isinstance(parent, list):
            if key == "-":
                parent.append(value)
            elif operation.op == "add":
                parent.insert(int(key), value)
            else:
                parent[int(key)] = value
        else:
            parent[key] = value
