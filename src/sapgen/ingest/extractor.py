from __future__ import annotations

import re
from typing import Any

from pydantic import Field, ValidationError

from sapgen.domain.models import (
    SAPIR,
    AnalysisConventions,
    AnalysisMethodSpec,
    AnalysisPopulation,
    CenterHandlingPlan,
    ClarificationItem,
    DerivationRule,
    Endpoint,
    EndpointType,
    Estimand,
    EvidenceRef,
    EvidenceStatus,
    IntercurrentEventPlan,
    InterimAnalysisPlan,
    MissingDataPlan,
    MultiplicityPlan,
    Provenance,
    RandomizationPlan,
    SafetyAnalysisPlan,
    SampleSizePlan,
    StrictModel,
    StudyDesign,
    SuccessCriteria,
    VisitSchedule,
)
from sapgen.harness.base import (
    HarnessAdapter,
    HarnessResponseError,
    HarnessUnavailableError,
)
from sapgen.ingest.documents import EvidenceChunk, EvidenceCorpus
from sapgen.ingest.selection import complete_with_sources

SYSTEM_PROMPT = """You are the evidence-extraction stage of a clinical-trial SAP
system. Extract only study facts and decisions supported by the supplied materials. Every
confirmed record must include a short verbatim quote and its exact source locator.

Within the requested endpoint scope, inventory distinct analyzed variables, outcome instruments,
safety endpoints, and qualitative outcomes. Keep the assessment schedule in the timepoint field rather than making
separate endpoint records for every visit of the same variable. Preserve every source-declared
primary and key secondary endpoint. Group ancillary exploratory measurements by analyzed
variable or instrument when they share the same method and hierarchy. The endpoint inventory
has at most 32 records; reserve space for every primary and secondary endpoint first, then
represent remaining exploratory measurements as source-traceable endpoint families.
Do not omit secondary or exploratory outcome families merely because the protocol does not
declare a formal primary endpoint.
Preserve an explicit primary/secondary/exploratory hierarchy when supported; otherwise use the
least-promotional defensible hierarchy and add a blocking clarification instead of labelling every
endpoint primary. Do not expand an instrument's items into separate endpoints unless the protocol
analyzes those items separately. Do not invent analysis decisions.

Describe whether the study is single-arm, multi-arm, randomized, controlled, and longitudinal
only from supported evidence, and explicitly retain evidence that no comparator or randomization
is described. Keep estimands, intercurrent events, missing data, safety rules, and analysis methods
separate. When a statistical choice is absent or ambiguous, leave the relevant field explicitly
missing and add a blocking clarification. Do not convert common practice into a protocol decision;
deterministic downstream modules will create visibly labelled proposals."""


class DesignExtraction(StrictModel):
    study: StudyDesign
    sample_size: SampleSizePlan | None = None
    randomization_plan: RandomizationPlan | None = None
    visit_schedule: VisitSchedule | None = None
    analysis_conventions: AnalysisConventions | None = None
    center_handling: CenterHandlingPlan | None = None
    success_criteria: SuccessCriteria | None = None
    interim_analysis: InterimAnalysisPlan | None = None
    clarifications: list[ClarificationItem] = Field(default_factory=list)


class OutcomeExtraction(StrictModel):
    endpoints: list[Endpoint] = Field(default_factory=list, max_length=32)
    derivation_rules: list[DerivationRule] = Field(default_factory=list)
    clarifications: list[ClarificationItem] = Field(default_factory=list)


class EstimandExtraction(StrictModel):
    estimands: list[Estimand] = Field(default_factory=list)
    clarifications: list[ClarificationItem] = Field(default_factory=list)


class PopulationSafetyExtraction(StrictModel):
    analysis_populations: list[AnalysisPopulation] = Field(default_factory=list)
    safety: SafetyAnalysisPlan | None = None
    clarifications: list[ClarificationItem] = Field(default_factory=list)


class AnalysisExtraction(StrictModel):
    analysis_methods: list[AnalysisMethodSpec] = Field(default_factory=list)
    intercurrent_events: list[IntercurrentEventPlan] = Field(default_factory=list)
    missing_data: list[MissingDataPlan] = Field(default_factory=list)
    multiplicity: MultiplicityPlan | None = None
    clarifications: list[ClarificationItem] = Field(default_factory=list)


STAGES: tuple[tuple[str, type[StrictModel], str], ...] = (
    (
        "design",
        DesignExtraction,
        (
            "Extract study design, arms, masking, randomization, planned sample size and its basis, "
            "visit schedule, global statistical conventions, center handling, success criteria, and "
            "interim-analysis rules. Distinguish a statistical calculation from an operational target."
        ),
    ),
    (
        "endpoints",
        OutcomeExtraction,
        (
            "Inventory primary, key secondary, other secondary, safety, qualitative, and "
            "feasibility outcomes with analysis unit, timepoint, derivation, unit, direction of "
            "benefit, and supported hierarchy. Preserve every explicit primary and key secondary "
            "definition. For exploratory outcomes, group repeated visits of the same measurement "
            "into one record unless the protocol prespecifies separate tests or derivations. "
            "Keep related instrument components together when analyzed as a family. Aim for a "
            "compact JSON inventory of at most 32 endpoint records: preserve every primary and "
            "secondary endpoint, then group exploratory measurements by instrument and analysis "
            "family. Use one short evidence quote per record, no reasoning or narrative outside "
            "the JSON, and avoid restating the source in every field."
        ),
    ),
    (
        "estimands",
        EstimandExtraction,
        (
            "Create estimands for primary clinical questions and for secondary endpoints with a "
            "source-specified analysis. Link them to the endpoint IDs in the prior domain, keep "
            "every field concise, and record a precise clarification instead of guessing missing "
            "attributes. Do not create a separate estimand for every item of an instrument."
        ),
    ),
    (
        "populations-safety",
        PopulationSafetyExtraction,
        (
            "Extract operational FAS/ITT, per-protocol, and safety-population membership and "
            "denominator rules. Extract safety windows, coding, counting units, and summaries only "
            "when supported. Never use an efficacy population as a provisional safety population."
        ),
    ),
    (
        "analysis",
        AnalysisExtraction,
        (
            "Extract protocol-specified statistical methods, treatment contrasts, covariates, alpha, "
            "multiplicity, missing-data handling, and intercurrent-event decisions. Preserve "
            "descriptive or qualitative intent; do not introduce inferential models not stated in "
            "the source. Bind each method to the exact estimand and analysis-population IDs in the "
            "prior domains. If a binding is unclear, add a clarification instead of choosing an ID."
        ),
    ),
)

STAGE_RECOVERY_TERMS: dict[str, tuple[str, ...]] = {
    "design": (
        "design",
        "random",
        "allocation",
        "blind",
        "mask",
        "sample size",
        "power",
        "visit",
        "interim",
        "alpha",
    ),
    "endpoints": (
        "endpoint",
        "eCRF",
        "outcome",
        "objective",
        "measure",
        "assessment",
        "questionnaire",
        "score",
        "primary",
        "secondary",
        "exploratory",
    ),
    "estimands": (
        "estimand",
        "objective",
        "endpoint",
        "population",
        "treatment",
        "intercurrent",
    ),
    "populations-safety": (
        "population",
        "intention-to-treat",
        "per-protocol",
        "safety",
        "adverse",
        "treatment-emergent",
        "serious adverse",
        "laboratory",
        "vital",
    ),
    "analysis": (
        "analysis",
        "statistical",
        "model",
        "regression",
        "ancova",
        "mixed effects",
        "log-rank",
        "missing",
        "multiplicity",
        "covariate",
        "sensitivity",
        "intercurrent",
    ),
}
EXTRACTION_GUIDANCE = {
    "design": (
        "Check the synopsis, randomization section, sample-size calculation and schedule of "
        "assessments, including tables. Distinguish planned allocation and recruitment targets "
        "from any sample-size calculation. Read Chinese punctuation and ratios literally. "
        "Give the physical source locator for each design, randomization and sample-size record."
    ),
    "endpoints": (
        "Preserve exact assessment times, visit windows and decision criteria. If an eCRF is "
        "supplied, map collected components of primary endpoints and key safety measures to "
        "documented form/item identifiers, visit labels and codes in derivation_rules. "
        "For each supported mapping, include a direct eCRF evidence reference with an exact "
        "annotation or text quote and PDF locator. Do not use an eCRF as a statistical rule."
    ),
    "populations-safety": (
        "Check population membership, denominators and safety windows in the protocol. "
        "If present, use eCRF fields and physical locators to identify collected records."
    ),
    "analysis": (
        "Distinguish prespecified primary, sensitivity and supplementary procedures. Keep "
        "the actual protocol wording and population binding. Do not promote an inference."
    ),
}


class SAPIRExtractor:
    def __init__(self, harness: HarnessAdapter | None = None) -> None:
        self.harness = harness

    def extract(
        self,
        corpus: EvidenceCorpus,
        *,
        session_id: str,
        allow_fallback: bool = True,
    ) -> tuple[SAPIR, bool]:
        if self.harness is not None:
            try:
                return self._extract_staged(corpus, session_id=session_id), True
            except (HarnessUnavailableError, HarnessResponseError, ValidationError):
                if not allow_fallback:
                    raise
        return self._heuristic_seed(corpus), False

    def _extract_staged(self, corpus: EvidenceCorpus, *, session_id: str) -> SAPIR:
        if self.harness is None:
            raise HarnessUnavailableError("No harness is configured.")
        source = "\n".join(chunk.text for chunk in corpus.chunks)
        results: dict[str, StrictModel] = {}
        for stage_name, stage_model, instruction in STAGES:
            prior = self._compact_prior(results)
            if stage_name == "endpoints" and self._should_split_endpoints(source):
                results[stage_name] = self._extract_split_endpoints(
                    corpus, instruction=instruction, prior=prior,
                    session_id=session_id, results=results,
                )
            else:
                try:
                    results[stage_name] = self._extract_stage(
                        stage_name=stage_name,
                        stage_model=stage_model,
                        instruction=instruction,
                        prior=prior,
                        corpus=corpus,
                        session_id=session_id,
                        results=results,
                    )
                except (HarnessResponseError, ValidationError):
                    results[stage_name] = self._extract_stage(
                        stage_name=stage_name,
                        stage_model=stage_model,
                        instruction=instruction,
                        prior=prior,
                        corpus=corpus,
                        session_id=session_id,
                        results=results,
                        recovery=True,
                    )
            if stage_name == "endpoints" and self._needs_endpoint_recovery(results, corpus):
                table_rows = self._explicit_primary_table_rows(corpus)
                recovery_scope = (
                    "When an explicit Primary Endpoints table is present, return only omitted "
                    "rows from that table or its adjacent Secondary Endpoints table. Preserve "
                    "the table's hierarchy. Do not add screening markers, ancillary measures, "
                    "questionnaire items, or exploratory measures from other sections. "
                    if table_rows else ""
                )
                try:
                    recovered_outcomes = self._extract_stage(
                        stage_name=stage_name,
                        stage_model=stage_model,
                        instruction=(
                            "Audit the prior outcome inventory for omitted primary or secondary "
                            "endpoints. Return only additional source-supported endpoints and "
                            "derivations; do not repeat an existing endpoint. "
                            + recovery_scope + instruction
                        ),
                        prior=self._compact_prior(results),
                        corpus=corpus,
                        session_id=f"{session_id}-endpoint-coverage",
                        results=results,
                        recovery=True,
                    )
                except (HarnessResponseError, ValidationError):
                    pass
                else:
                    current = results[stage_name]
                    existing_keys = {
                        (item.name.casefold().strip(), (item.timepoint or "").casefold().strip())
                        for item in current.endpoints
                    }
                    existing_ids = {item.id for item in current.endpoints}
                    for endpoint in recovered_outcomes.endpoints:
                        key = (
                            endpoint.name.casefold().strip(),
                            (endpoint.timepoint or "").casefold().strip(),
                        )
                        if key in existing_keys:
                            continue
                        if endpoint.id in existing_ids:
                            suffix = len(existing_ids) + 1
                            while f"endpoint-recovered-{suffix}" in existing_ids:
                                suffix += 1
                            endpoint.id = f"endpoint-recovered-{suffix}"
                        current.endpoints.append(endpoint)
                        existing_keys.add(key)
                        existing_ids.add(endpoint.id)
                    existing_rule_ids = {item.id for item in current.derivation_rules}
                    for item in recovered_outcomes.derivation_rules:
                        if item.id not in existing_rule_ids:
                            current.derivation_rules.append(item)
                            existing_rule_ids.add(item.id)
            if stage_name == "endpoints":
                self._align_explicit_primary_table(results[stage_name], corpus)
            if stage_name == "analysis" and self._needs_method_recovery(results, corpus):
                try:
                    recovered = self._extract_stage(
                        stage_name=stage_name,
                        stage_model=stage_model,
                        instruction=(
                            "Recover the concrete source-specified analyses and their exact endpoint, "
                            "estimand and population bindings. Include model, contrast, effect measure, "
                            "test, covariates and uncertainty when stated. Return no invented method. "
                            + instruction
                        ),
                        prior=prior,
                        corpus=corpus,
                        session_id=f"{session_id}-method-coverage",
                        results=results,
                        recovery=True,
                    )
                except (HarnessResponseError, ValidationError):
                    pass
                else:
                    current = results[stage_name]
                    known = {item.id for item in current.analysis_methods}
                    current.analysis_methods.extend(
                        item for item in recovered.analysis_methods if item.id not in known
                    )
                    if current.analysis_methods:
                        current.clarifications = [
                            item
                            for item in current.clarifications
                            if item.id != "confirm-incomplete-analysis-methods"
                        ]

        design = results["design"]
        outcomes = results["endpoints"]
        estimands = results["estimands"]
        populations = results["populations-safety"]
        analysis = results["analysis"]
        clarifications: list[ClarificationItem] = []
        seen: set[str] = set()
        for stage in results.values():
            for item in getattr(stage, "clarifications", []):
                if item.id not in seen:
                    clarifications.append(item)
                    seen.add(item.id)
        ir = SAPIR(
            study=design.study,
            sample_size=design.sample_size,
            randomization_plan=design.randomization_plan,
            visit_schedule=design.visit_schedule,
            analysis_conventions=design.analysis_conventions,
            center_handling=design.center_handling,
            success_criteria=design.success_criteria,
            interim_analysis=design.interim_analysis,
            analysis_populations=populations.analysis_populations,
            endpoints=outcomes.endpoints,
            derivation_rules=outcomes.derivation_rules,
            estimands=estimands.estimands,
            analysis_methods=analysis.analysis_methods,
            intercurrent_events=analysis.intercurrent_events,
            missing_data=analysis.missing_data,
            multiplicity=analysis.multiplicity,
            safety=populations.safety,
            clarifications=clarifications,
        )
        self._verify_provenance(ir, corpus)
        return ir

    @staticmethod
    def _should_split_endpoints(source: str) -> bool:
        if len(source) < 10_000:
            return False
        has_core = re.search(
            r"\b(?:primary|secondary).{0,35}\b(?:endpoints?|outcomes?)\b",
            source, re.IGNORECASE | re.DOTALL,
        )
        has_exploratory = re.search(
            r"\bexploratory.{0,35}\b(?:endpoints?|outcomes?)\b",
            source, re.IGNORECASE | re.DOTALL,
        )
        return bool(has_core and has_exploratory)

    def _extract_split_endpoints(
        self,
        corpus: EvidenceCorpus,
        *,
        instruction: str,
        prior: str,
        session_id: str,
        results: dict[str, StrictModel],
    ) -> OutcomeExtraction:
        core_instruction = (
            "This is the CORE endpoint pass. Return only primary, key/additional secondary, "
            "and safety endpoints. Preserve each explicitly listed primary or secondary "
            "analysis variable and its exact visit. Do not inventory exploratory endpoints "
            "in this pass. " + instruction
        )
        try:
            core = self._extract_stage(
                stage_name="endpoints", stage_model=OutcomeExtraction,
                instruction=core_instruction, prior=prior, corpus=corpus, scope="core",
                session_id=f"{session_id}-core", results=results,
            )
        except (HarnessResponseError, ValidationError):
            core = self._extract_stage(
                stage_name="endpoints", stage_model=OutcomeExtraction,
                instruction=core_instruction, prior=prior,
                corpus=corpus, scope="core",
                session_id=f"{session_id}-core", results=results, recovery=True,
            )

        exploratory_instruction = (
            "This is the EXPLORATORY endpoint pass. Return only exploratory endpoint families; "
            "do not repeat primary, secondary, or safety endpoints. Group repeat visits and "
            "closely related instrument components that share one descriptive analysis into "
            "one source-traceable record. Aim for at most 12 family records, with a concise "
            "definition and one short source quote each. "
        )
        try:
            exploratory = self._extract_stage(
                stage_name="endpoints", stage_model=OutcomeExtraction,
                instruction=exploratory_instruction, prior=prior,
                corpus=corpus, scope="exploratory",
                session_id=f"{session_id}-exploratory", results=results,
            )
        except (HarnessResponseError, ValidationError):
            core.clarifications.append(ClarificationItem(
                id="confirm-exploratory-endpoint-inventory",
                module="extractor",
                question=(
                    "探索性结局清单的结构化抽取未完成；请根据方案核对探索性变量、"
                    "访视及对应的描述性分析。"
                ),
                related_paths=["endpoints"],
            ))
            return core
        self._merge_outcomes(core, exploratory, exploratory_only=True)
        return core

    @staticmethod
    def _endpoint_scope_source(corpus: EvidenceCorpus, *, exploratory: bool) -> str:
        pattern = (
            r"\b(?:other\s+)?exploratory\s+(?:efficacy\s+)?(?:endpoints?|outcomes?)\b"
            if exploratory else
            r"\b(?:primary|key secondary|additional secondary|secondary|safety)\s+"
            r"(?:efficacy\s+)?(?:endpoints?|outcomes?)\b"
        )
        anchors = [
            index for index, chunk in enumerate(corpus.chunks)
            if re.search(pattern, chunk.text, re.IGNORECASE)
        ]
        if anchors:
            selected: set[int] = set()
            used = 0
            for index in anchors:
                for neighbor in (index, index + 1):
                    if neighbor >= len(corpus.chunks) or neighbor in selected:
                        continue
                    chunk = corpus.chunks[neighbor]
                    cost = len(chunk.text) + len(chunk.locator) + len(chunk.document_name) + 80
                    if used + cost <= 14_000:
                        selected.add(neighbor)
                        used += cost
            if selected:
                return EvidenceCorpus(
                    [corpus.chunks[index] for index in sorted(selected)]
                ).to_prompt(max_chars=14_000)
        terms = (
            ["exploratory endpoint", "exploratory outcome", "biomarker"]
            if exploratory else
            ["primary endpoint", "secondary endpoint", "safety endpoint"]
        )
        return corpus.relevant_prompt(terms, max_chars=14_000, include_first=0)

    @staticmethod
    def _merge_outcomes(
        current: OutcomeExtraction,
        additional: OutcomeExtraction,
        *,
        exploratory_only: bool = False,
    ) -> None:
        keys = {
            (item.name.casefold().strip(), (item.timepoint or "").casefold().strip())
            for item in current.endpoints
        }
        ids = {item.id for item in current.endpoints}
        for item in additional.endpoints:
            if exploratory_only and item.priority != "exploratory":
                continue
            key = (item.name.casefold().strip(), (item.timepoint or "").casefold().strip())
            if key in keys:
                continue
            if item.id in ids:
                next_id = 1
                while f"endpoint-exploratory-{next_id:03d}" in ids:
                    next_id += 1
                item.id = f"endpoint-exploratory-{next_id:03d}"
            current.endpoints.append(item)
            keys.add(key)
            ids.add(item.id)
        rule_ids = {item.id for item in current.derivation_rules}
        for item in additional.derivation_rules:
            if item.id not in rule_ids:
                current.derivation_rules.append(item)
                rule_ids.add(item.id)
        clarification_ids = {item.id for item in current.clarifications}
        for item in additional.clarifications:
            if item.id not in clarification_ids:
                current.clarifications.append(item)
                clarification_ids.add(item.id)

    @staticmethod
    def _verify_provenance(ir: SAPIR, corpus: EvidenceCorpus) -> None:
        """Prevent an unsupported model quote from being marked as protocol-confirmed."""
        source = [
            (
                chunk.source_id,
                chunk.document_name,
                chunk.locator,
                " ".join(chunk.text.split()).casefold(),
            )
            for chunk in corpus.chunks
        ]
        records: list[Any] = [ir.study]
        records.extend(
            value
            for value in (
                ir.sample_size,
                ir.randomization_plan,
                ir.visit_schedule,
                ir.analysis_conventions,
                ir.center_handling,
                ir.success_criteria,
                ir.interim_analysis,
                ir.multiplicity,
                ir.safety,
            )
            if value is not None
        )
        for group in (
            ir.analysis_populations,
            ir.endpoints,
            ir.derivation_rules,
            ir.estimands,
            ir.analysis_methods,
            ir.intercurrent_events,
            ir.missing_data,
        ):
            records.extend(group)
        for record in records:
            provenance = record.provenance
            if provenance.status != EvidenceStatus.CONFIRMED:
                continue
            verified = False
            for ref in provenance.evidence:
                quote = " ".join(ref.quote.split()).casefold()
                matching = [
                    (document_name, locator)
                    for source_id, document_name, locator, text in source
                    if ref.source_id == source_id
                    and quote in text
                ]
                if any(
                    ref.document_name == document_name
                    and (
                        ref.locator == locator
                        or ref.locator.startswith(f"{locator} /")
                        or locator.startswith(f"{ref.locator} /")
                    )
                    for document_name, locator in matching
                ):
                    verified = True
                    break
                if len(matching) == 1:
                    ref.document_name, ref.locator = matching[0]
                    verified = True
                    break
                if len(quote) >= 32:
                    source_matches = [
                        (source_id, document_name, locator)
                        for source_id, document_name, locator, text in source
                        if quote in text
                    ]
                    source_files = {
                        (source_id, document_name)
                        for source_id, document_name, _ in source_matches
                    }
                    if len(source_files) == 1:
                        ref.source_id, ref.document_name, ref.locator = source_matches[0]
                        verified = True
                        break
            if not verified:
                provenance.status = EvidenceStatus.INFERRED
                provenance.note = (
                    f"{provenance.note or ''} Source quote or locator was not verified; "
                    "confirm before finalization."
                ).strip()

    def _extract_stage(
        self,
        *,
        stage_name: str,
        stage_model: type[StrictModel],
        instruction: str,
        prior: str,
        corpus: EvidenceCorpus,
        session_id: str,
        results: dict[str, StrictModel],
        recovery: bool = False,
        scope: str = "",
    ) -> StrictModel:
        assert self.harness is not None
        terms = list(STAGE_RECOVERY_TERMS[stage_name])
        if scope == "core":
            terms = ["primary endpoint", "secondary endpoint", "safety endpoint", "assessment"]
        elif scope == "exploratory":
            terms = ["exploratory endpoint", "exploratory outcome", "biomarker"]
        payload = complete_with_sources(
            self.harness,
            corpus=corpus,
            task=stage_name + (f"-{scope}" if scope else ""),
            terms=terms,
            compact=recovery,
            system_prompt=(
                f"{SYSTEM_PROMPT}\n\nYou are now working only on the {stage_name} domain. "
                "Do not duplicate records outside this domain. "
                + EXTRACTION_GUIDANCE.get(stage_name, "")
            ),
            prefix=(
                f"{instruction}\n\n"
                + (
                    "RECOVERY MODE\nThe source below is a relevance-selected excerpt. "
                    "Extract only supported facts and keep records concise.\n\n"
                    if recovery else ""
                )
                + f"PRIOR EXTRACTED DOMAINS\n{prior or 'None; this is the first stage.'}\n\n"
                + "SOURCE MATERIALS\n"
            ),
            schema=stage_model.model_json_schema(),
            session_id=(
                f"{session_id}-{stage_name}-compact-retry"
                if recovery else f"{session_id}-{stage_name}"
            ),
        )
        payload = self._normalize_stage_payload(stage_name, payload, results)
        return stage_model.model_validate(payload)

    @staticmethod
    def _compact_stage_source(corpus: EvidenceCorpus, stage_name: str) -> str:
        """Select a bounded, source-ordered excerpt for one failed extraction domain."""
        return corpus.relevant_prompt(
            list(STAGE_RECOVERY_TERMS[stage_name]),
            include_first=1 if stage_name == "endpoints" else 4,
        )

    @staticmethod
    def _compact_prior(results: dict[str, StrictModel]) -> str:
        """Keep binding IDs visible without repeating long derivations and clarifications."""
        lines: list[str] = []
        design = results.get("design")
        if design is not None:
            lines.append(
                f"STUDY: {design.study.study_id}; design={design.study.design}; "
                f"arms={design.study.treatment_arms}; randomization={design.study.randomization}; "
                f"allocation={getattr(design.randomization_plan, 'allocation_ratio', None)}; "
                f"planned total={getattr(design.sample_size, 'planned_total', None)}"
            )
        outcomes = results.get("endpoints")
        if outcomes is not None:
            lines.extend(
                f"ENDPOINT: {item.id} | {item.name} | {item.endpoint_type.value} | "
                f"{item.priority} | {item.timepoint or ''}"
                for item in outcomes.endpoints
            )
        estimands = results.get("estimands")
        if estimands is not None:
            lines.extend(
                f"ESTIMAND: {item.id} -> endpoint {item.endpoint_id}; {item.objective}"
                for item in estimands.estimands
            )
        populations = results.get("populations-safety")
        if populations is not None:
            lines.extend(
                f"POPULATION: {item.id} | {item.name} | {item.definition}"
                for item in populations.analysis_populations
            )
        return "\n".join(lines) or "None; this is the first stage."

    @staticmethod
    def _needs_method_recovery(results: dict[str, StrictModel], corpus: EvidenceCorpus) -> bool:
        analysis = results["analysis"]
        if any(item.id == "confirm-incomplete-analysis-methods" for item in analysis.clarifications):
            return True
        endpoints = getattr(results.get("endpoints"), "endpoints", [])
        if not endpoints:
            return False
        primary_ids = {item.id for item in endpoints if item.priority == "primary"}
        expected = {
            item.id
            for item in getattr(results.get("estimands"), "estimands", [])
            if item.endpoint_id in primary_ids
        }
        covered = {item.estimand_id for item in analysis.analysis_methods}
        if analysis.analysis_methods and (not expected or expected.issubset(covered)):
            return False
        text = " ".join(chunk.text.lower() for chunk in corpus.chunks)
        return any(
            term in text
            for term in (
                "statistical analysis",
                "analysis method",
                "统计分析",
                "分析方法",
                "logistic regression",
                "cox regression",
                "mixed model",
                "analysis of covariance",
            )
        )

    @staticmethod
    def _needs_endpoint_recovery(results: dict[str, StrictModel], corpus: EvidenceCorpus) -> bool:
        endpoints = results["endpoints"].endpoints
        text = " ".join(chunk.text.lower() for chunk in corpus.chunks)
        if not endpoints:
            return any(
                term in text
                for term in ("primary endpoint", "primary outcome", "secondary endpoint", "主要终点")
            )
        missing_primary = (
            not any(item.priority == "primary" for item in endpoints)
            and any(term in text for term in ("primary endpoint", "primary outcome", "主要终点"))
        )
        missing_secondary = (
            not any(item.priority == "secondary" for item in endpoints)
            and any(term in text for term in ("secondary endpoint", "secondary outcome", "次要终点"))
        )
        extracted_primary = sum(item.priority == "primary" for item in endpoints)
        primary_rows = SAPIRExtractor._explicit_primary_table_rows(corpus)
        table_gap = len(primary_rows) >= 3 and extracted_primary < len(primary_rows)
        return missing_primary or missing_secondary or table_gap

    @staticmethod
    def _explicit_primary_table_rows(corpus: EvidenceCorpus) -> list[tuple[EvidenceChunk, str]]:
        rows: list[tuple[EvidenceChunk, str]] = []
        for chunk in corpus.chunks:
            heading = re.search(r"\bprimary endpoints?\b", chunk.text, re.IGNORECASE)
            if heading is None:
                continue
            section = chunk.text[heading.end():heading.end() + 5_000]
            secondary = re.search(r"\bsecondary endpoints?\b", section, re.IGNORECASE)
            if secondary is None:
                continue
            for line in section[:secondary.start()].splitlines():
                line = line.strip()
                if re.search(
                    r"\b(?:continuous|binary|count|ordinal|categorical|time.to.event)\s*$",
                    line, re.IGNORECASE,
                ):
                    rows.append((chunk, line))
        return rows

    @staticmethod
    def _align_explicit_primary_table(outcomes: OutcomeExtraction, corpus: EvidenceCorpus) -> None:
        """Apply an explicit source hierarchy only when a row has one clear endpoint match."""
        stopwords = {
            "primary", "secondary", "endpoint", "endpoints", "app", "self", "report",
            "continuous", "binary", "ordinal", "categorical", "paper", "print",
            "out", "scale", "source", "measure", "vas", "interview", "questionnaire",
            "diary",
        }

        def tokens(value: str) -> set[str]:
            return {
                token for token in re.findall(r"[a-z0-9]+", value.casefold())
                if len(token) >= 3 and token not in stopwords
            }

        claimed: set[str] = set()
        for chunk, row in SAPIRExtractor._explicit_primary_table_rows(corpus):
            row_tokens = tokens(row)
            if len(row_tokens) < 3:
                continue
            ranked = []
            for item in outcomes.endpoints:
                if item.id in claimed:
                    continue
                overlap = len(row_tokens & tokens(f"{item.name} {item.definition}"))
                ranked.append((overlap / len(row_tokens), overlap, item))
            ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
            if not ranked:
                continue
            best_score, overlap, endpoint = ranked[0]
            runner_up = ranked[1][0] if len(ranked) > 1 else 0.0
            if best_score < 0.70 or overlap < 3 or best_score - runner_up < 0.10:
                continue
            claimed.add(endpoint.id)
            if endpoint.priority == "primary" or endpoint.provenance.status == EvidenceStatus.USER_CONFIRMED:
                continue
            endpoint.priority = "primary"
            evidence = list(endpoint.provenance.evidence)
            evidence.append(EvidenceRef(
                source_id=chunk.source_id,
                document_name=chunk.document_name,
                locator=chunk.locator,
                quote=row,
            ))
            endpoint.provenance = Provenance(
                status=EvidenceStatus.INFERRED,
                evidence=evidence,
                note=(
                    "The endpoint was uniquely matched to an explicitly labelled Primary "
                    "Endpoints table row. Confirm the row-to-record mapping before finalization."
                ),
            )

    @staticmethod
    def _normalize_stage_payload(
        stage_name: str,
        payload: dict[str, Any],
        prior_results: dict[str, StrictModel],
    ) -> dict[str, Any]:
        """Accept only explicit or uniquely resolvable method bindings."""

        if stage_name == "endpoints":
            normalized = dict(payload)
            endpoints = SAPIRExtractor._coerce_record_list(normalized.get("endpoints"))
            seen_keys: set[tuple[str, str]] = set()
            seen_ids: set[str] = set()
            distinct: list[dict[str, Any]] = []
            for item in endpoints:
                name = re.sub(r"\W+", " ", str(item.get("name") or "").lower()).strip()
                timepoint = re.sub(
                    r"\W+", " ", str(item.get("timepoint") or "").lower()
                ).strip()
                key = (name, timepoint)
                if not name or key in seen_keys:
                    continue
                endpoint_id = str(item.get("id") or "").strip()
                if endpoint_id in seen_ids:
                    endpoint_id = f"{endpoint_id}-{len(distinct) + 1}"
                    item = {**item, "id": endpoint_id}
                distinct.append(item)
                seen_keys.add(key)
                seen_ids.add(endpoint_id)
            normalized["endpoints"] = distinct
            return normalized
        if stage_name != "analysis":
            return payload
        normalized = dict(payload)
        for field_name in (
            "analysis_methods",
            "intercurrent_events",
            "missing_data",
            "clarifications",
        ):
            normalized[field_name] = SAPIRExtractor._coerce_record_list(normalized.get(field_name))
        estimands = getattr(prior_results.get("estimands"), "estimands", [])
        endpoints = {
            item.id: item for item in getattr(prior_results.get("endpoints"), "endpoints", [])
        }
        populations = getattr(prior_results.get("populations-safety"), "analysis_populations", [])
        valid_estimands = {item.id for item in estimands}
        valid_populations = {item.id for item in populations}
        methods: list[dict[str, Any]] = []
        unresolved_methods: list[str] = []
        for index, raw in enumerate(normalized["analysis_methods"], start=1):
            candidate = dict(raw)
            if not candidate.get("id"):
                candidate["id"] = f"analysis-extracted-{index:03d}"
            if candidate.get("role") == "secondary":
                candidate["role"] = "supportive"
            method_text = " ".join(
                str(candidate.get(field) or "")
                for field in ("id", "model", "effect_measure", "test_method", "rationale")
            ).lower()
            method_text += " " + " ".join(
                str(ref.get("quote") or "")
                for ref in (candidate.get("provenance") or {}).get("evidence", [])
                if isinstance(ref, dict)
            ).lower()
            inferred_binding = False
            if candidate.get("estimand_id") not in valid_estimands:
                matched = {
                    item.id
                    for item in estimands
                    if item.id.lower() in method_text
                    or (
                        (endpoint := endpoints.get(item.endpoint_id)) is not None
                        and len(endpoint.name) >= 6
                        and endpoint.name.lower() in method_text
                    )
                }
                if len(matched) == 1:
                    candidate["estimand_id"] = matched.pop()
                    inferred_binding = True
                elif len(valid_estimands) == 1:
                    candidate["estimand_id"] = next(iter(valid_estimands))
                    inferred_binding = True
            if candidate.get("analysis_population_id") not in valid_populations:
                matched = {
                    item.id
                    for item in populations
                    if item.id.lower() in method_text
                    or (len(item.name) >= 4 and item.name.lower() in method_text)
                }
                if len(matched) == 1:
                    candidate["analysis_population_id"] = matched.pop()
                    inferred_binding = True
                elif len(valid_populations) == 1:
                    only = populations[0]
                    linked_estimand = next(
                        (item for item in estimands if item.id == candidate.get("estimand_id")),
                        None,
                    )
                    linked_endpoint = endpoints.get(getattr(linked_estimand, "endpoint_id", ""))
                    safety_only = any(
                        term in f"{only.id} {only.name}".lower()
                        for term in ("safety", "saf", "安全")
                    )
                    if not safety_only or getattr(linked_endpoint, "priority", None) == "safety":
                        candidate["analysis_population_id"] = only.id
                        inferred_binding = True
            if inferred_binding:
                provenance = dict(candidate.get("provenance") or {})
                previous_note = str(provenance.get("note") or "").strip()
                selection_note = (
                    "Cross-record binding was uniquely resolved from the extracted records; "
                    "confirm against the source before finalization."
                )
                provenance["status"] = "inferred"
                provenance.setdefault("evidence", [])
                provenance["note"] = (
                    f"{previous_note} {selection_note}".strip() if previous_note else selection_note
                )
                candidate["provenance"] = provenance
            linked_estimand = next(
                (item for item in estimands if item.id == candidate.get("estimand_id")),
                None,
            )
            linked_endpoint = endpoints.get(getattr(linked_estimand, "endpoint_id", ""))
            if linked_endpoint is not None:
                if not candidate.get("endpoint_type"):
                    candidate["endpoint_type"] = linked_endpoint.endpoint_type.value
                if not candidate.get("role"):
                    candidate["role"] = (
                        "primary" if linked_endpoint.priority == "primary" else "supportive"
                    )
            for field_name in ("model", "effect_measure", "test_method"):
                if not candidate.get(field_name):
                    candidate[field_name] = "Not specified"
            try:
                method = AnalysisMethodSpec.model_validate(candidate)
            except ValidationError:
                unresolved_methods.append(str(candidate.get("id") or "unnamed method"))
                continue
            if method.estimand_id not in valid_estimands:
                unresolved_methods.append(method.id)
                continue
            if method.analysis_population_id not in valid_populations:
                unresolved_methods.append(method.id)
                continue
            methods.append(method.model_dump(mode="json"))
        normalized["analysis_methods"] = methods
        unresolved_plans: list[str] = []
        for field_name in ("intercurrent_events", "missing_data"):
            bound: list[dict[str, Any]] = []
            for index, raw in enumerate(normalized[field_name], start=1):
                candidate = dict(raw)
                reference = str(candidate.get("estimand_id") or "").strip()
                if reference not in valid_estimands:
                    matches = {
                        item.id for item in estimands
                        if item.id.casefold() == reference.casefold()
                    }
                    suffix = re.search(r"(\d+)$", reference)
                    if not matches and suffix is not None:
                        matches = {
                            item.id for item in estimands
                            if re.search(r"(\d+)$", item.id)
                            and int(re.search(r"(\d+)$", item.id).group(1)) == int(suffix.group(1))
                        }
                    if len(matches) == 1:
                        candidate["estimand_id"] = matches.pop()
                        provenance = dict(candidate.get("provenance") or {})
                        provenance["status"] = "inferred"
                        provenance.setdefault("evidence", [])
                        provenance["note"] = (
                            f"{str(provenance.get('note') or '').strip()} "
                            "Estimand reference normalized from a unique extracted ID; confirm binding."
                        ).strip()
                        candidate["provenance"] = provenance
                    else:
                        unresolved_plans.append(str(candidate.get("id") or f"{field_name}-{index}"))
                        continue
                bound.append(candidate)
            normalized[field_name] = bound
        if unresolved_methods:
            clarifications = list(normalized["clarifications"])
            clarifications.append(
                {
                    "id": "confirm-incomplete-analysis-methods",
                    "module": "evidence",
                    "question": (
                        "Source analysis records need a targeted binding review: "
                        f"{', '.join(unresolved_methods[:12])}. Confirm the endpoint, estimand, "
                        "analysis population, model, effect measure and test before finalization."
                    ),
                    "related_paths": ["analysis_methods"],
                }
            )
            normalized["clarifications"] = clarifications
        if unresolved_plans:
            normalized["clarifications"].append(
                {
                    "id": "confirm-incomplete-complex-data-bindings",
                    "module": "evidence",
                    "question": (
                        "Confirm the estimand bindings for source intercurrent-event or "
                        f"missing-data plans: {', '.join(unresolved_plans[:12])}. "
                        "Unbound records were withheld from the executable plan."
                    ),
                    "related_paths": ["intercurrent_events", "missing_data"],
                }
            )
        return normalized

    @staticmethod
    def _coerce_record_list(value: Any) -> list[dict[str, Any]]:
        """Flatten provider-created record groupings into the schema's list shape."""

        if value is None:
            return []
        if isinstance(value, list):
            records: list[dict[str, Any]] = []
            for item in value:
                records.extend(SAPIRExtractor._coerce_record_list(item))
            return records
        if not isinstance(value, dict):
            return []
        if "id" in value:
            return [dict(value)]
        records = []
        for nested in value.values():
            records.extend(SAPIRExtractor._coerce_record_list(nested))
        return records

    def _heuristic_seed(self, corpus: EvidenceCorpus) -> SAPIR:
        title_chunk = self._find_title(corpus.chunks)
        title = title_chunk.text[:300] if title_chunk else "待确认"
        study_provenance = self._provenance(title_chunk)

        populations: list[AnalysisPopulation] = []
        joined = "\n".join(chunk.text for chunk in corpus.chunks).lower()
        if any(term in joined for term in ("full analysis set", "intent-to-treat", "itt", "fas")):
            populations.append(
                AnalysisPopulation(
                    id="FAS",
                    name="Full Analysis Set",
                    definition="Protocol-defined full analysis set; exact inclusion rules require confirmation.",
                    denominator_rule="Number of subjects in the Full Analysis Set",
                    provenance=Provenance(status=EvidenceStatus.INFERRED),
                )
            )
        if any(term in joined for term in ("safety set", "safety population", "安全性分析集")):
            populations.append(
                AnalysisPopulation(
                    id="SAF",
                    name="Safety Analysis Set",
                    definition=(
                        "Subjects who received at least one dose; verify against the protocol."
                    ),
                    denominator_rule="Number of subjects in the Safety Analysis Set",
                    provenance=Provenance(status=EvidenceStatus.INFERRED),
                )
            )
        if not populations:
            populations = [
                AnalysisPopulation(
                    id="FAS",
                    name="Full Analysis Set",
                    definition="待确认",
                    denominator_rule="待确认",
                    provenance=Provenance(status=EvidenceStatus.MISSING),
                ),
                AnalysisPopulation(
                    id="SAF",
                    name="Safety Analysis Set",
                    definition="待确认",
                    denominator_rule="待确认",
                    provenance=Provenance(status=EvidenceStatus.MISSING),
                ),
            ]

        endpoints = self._find_endpoints(corpus.chunks)
        clarifications = [
            ClarificationItem(
                id="confirm-populations",
                module="evidence",
                question="请依据方案确认 FAS 和安全性分析集的纳入规则与分母。",
                related_paths=["analysis_populations"],
            )
        ]
        if not endpoints:
            clarifications.append(
                ClarificationItem(
                    id="confirm-primary-endpoint",
                    module="evidence",
                    question="未可靠识别主要终点，请确认终点定义、时间点、推导规则和类型。",
                    related_paths=["endpoints"],
                )
            )
        return SAPIR(
            study=StudyDesign(title=title, provenance=study_provenance),
            analysis_populations=populations,
            endpoints=endpoints,
            clarifications=clarifications,
        )

    @staticmethod
    def _find_title(chunks: list[EvidenceChunk]) -> EvidenceChunk | None:
        title_pattern = re.compile(
            r"^(study\s+title|protocol\s+title|研究题目|试验名称)\s*[:：]", re.IGNORECASE
        )
        for chunk in chunks:
            if title_pattern.search(chunk.text):
                return chunk
        return chunks[0] if chunks else None

    def _find_endpoints(self, chunks: list[EvidenceChunk]) -> list[Endpoint]:
        endpoints: list[Endpoint] = []
        patterns = (
            (re.compile(r"primary\s+endpoint", re.IGNORECASE), "primary"),
            (re.compile(r"主要终点"), "primary"),
            (re.compile(r"secondary\s+endpoint", re.IGNORECASE), "secondary"),
            (re.compile(r"次要终点"), "secondary"),
        )
        for chunk in chunks:
            for pattern, priority in patterns:
                if not pattern.search(chunk.text):
                    continue
                endpoint_id = f"endpoint-{len(endpoints) + 1:03d}"
                endpoints.append(
                    Endpoint(
                        id=endpoint_id,
                        name=self._endpoint_name(chunk.text),
                        endpoint_type=self._endpoint_type(chunk.text),
                        definition=chunk.text[:1000],
                        priority=priority,
                        provenance=self._provenance(chunk),
                    )
                )
                break
            if len(endpoints) >= 12:
                break
        return endpoints

    @staticmethod
    def _endpoint_name(text: str) -> str:
        cleaned = re.sub(
            r"^(primary|secondary)\s+endpoint\s*[:：-]?\s*|^(主要|次要)终点\s*[:：-]?\s*",
            "",
            text.strip(),
            flags=re.IGNORECASE,
        )
        return cleaned[:180] or "待确认"

    @staticmethod
    def _endpoint_type(text: str) -> EndpointType:
        value = text.lower()
        if any(term in value for term in ("time to", "survival", "hazard", "生存", "至事件时间")):
            return EndpointType.TIME_TO_EVENT
        if any(
            term in value for term in ("response rate", "proportion", "responder", "率", "比例")
        ):
            return EndpointType.BINARY
        if any(term in value for term in ("count", "number of episodes", "次数", "计数")):
            return EndpointType.COUNT
        if any(term in value for term in ("score category", "ordinal", "等级", "分级")):
            return EndpointType.ORDINAL
        if any(
            term in value
            for term in ("change from baseline", "mean", "score", "较基线变化", "均值")
        ):
            return EndpointType.CONTINUOUS
        return EndpointType.OTHER

    @staticmethod
    def _provenance(chunk: EvidenceChunk | None) -> Provenance:
        if chunk is None:
            return Provenance(status=EvidenceStatus.MISSING)
        return Provenance(
            status=EvidenceStatus.CONFIRMED,
            evidence=[
                EvidenceRef(
                    source_id=chunk.source_id,
                    document_name=chunk.document_name,
                    locator=chunk.locator,
                    quote=chunk.text[:2000],
                )
            ],
        )
