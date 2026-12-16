from __future__ import annotations

from sapgen.domain.models import (
    SAPIR,
    AnalysisMethodSpec,
    AnalysisRole,
    Endpoint,
    EndpointType,
    EvidenceStatus,
    IntercurrentEventPlan,
    IntercurrentEventStrategy,
    MissingDataPlan,
    MissingnessMechanism,
    Provenance,
)
from sapgen.modules.common import add_clarification

DEFAULT_EVENTS = (
    "study intervention discontinuation or non-completion",
    "treatment switching or initiation of an alternative therapy",
    "rescue treatment",
    "death before endpoint assessment",
)


class ComplexDataModule:
    """Preserve supported decisions and complete explicitly labelled robustness proposals."""

    def enrich(self, ir: SAPIR) -> SAPIR:
        primary_endpoints = {
            endpoint.id: endpoint for endpoint in ir.endpoints if endpoint.priority == "primary"
        }
        for estimand in ir.estimands:
            endpoint = primary_endpoints.get(estimand.endpoint_id)
            if endpoint is None:
                self._sync_estimand_strategies(ir, estimand.id)
                continue
            events = DEFAULT_EVENTS
            endpoint_text = f"{endpoint.name} {endpoint.definition}".lower()
            if endpoint.endpoint_type == EndpointType.TIME_TO_EVENT or any(
                term in endpoint_text for term in ("death", "mortality", "survival")
            ):
                events = tuple(event for event in DEFAULT_EVENTS if "death" not in event)
            self._enrich_events(ir, estimand.id, events, endpoint)
            primary_method = next(
                (
                    method for method in ir.analysis_methods
                    if method.estimand_id == estimand.id and method.role == AnalysisRole.PRIMARY
                ),
                None,
            )
            missing_plan = self._enrich_missing_data(
                ir, estimand.id, endpoint, primary_method
            )
            self._bind_missing_strategy(ir, estimand.id, missing_plan)
            self._add_sensitivity_method(ir, estimand.id, missing_plan)
            self._sync_estimand_strategies(ir, estimand.id)
        ir.touch()
        return ir

    def _enrich_events(
        self,
        ir: SAPIR,
        estimand_id: str,
        proposed_events: tuple[str, ...],
        endpoint: Endpoint,
    ) -> None:
        plans = [item for item in ir.intercurrent_events if item.estimand_id == estimand_id]
        existing_kinds = {self._event_kind(item.event) for item in plans}
        for plan in plans:
            if plan.strategy == IntercurrentEventStrategy.UNRESOLVED:
                self._apply_event_proposal(plan, endpoint)
                self._add_event_clarification(ir, plan)

        for event_index, event in enumerate(proposed_events, start=1):
            kind = self._event_kind(event)
            if kind in existing_kinds:
                continue
            plan = IntercurrentEventPlan(
                id=f"ice-{estimand_id}-{event_index}",
                estimand_id=estimand_id,
                event=event,
                strategy=IntercurrentEventStrategy.UNRESOLVED,
                operational_rule="",
                provenance=Provenance(status=EvidenceStatus.MISSING),
            )
            self._apply_event_proposal(plan, endpoint)
            ir.intercurrent_events.append(plan)
            self._add_event_clarification(ir, plan)
            existing_kinds.add(kind)

    @staticmethod
    def _apply_event_proposal(plan: IntercurrentEventPlan, endpoint: Endpoint) -> None:
        kind = ComplexDataModule._event_kind(plan.event)
        binary_response = ComplexDataModule._binary_response_endpoint(endpoint)
        if kind == "death" and binary_response:
            plan.strategy = IntercurrentEventStrategy.COMPOSITE
            plan.operational_rule = (
                "Death before the response assessment is classified as non-response; retain "
                "the randomized participant in the primary analysis denominator."
            )
            plan.rationale = (
                "A response cannot be observed after death; defining death as non-response "
                "keeps the binary outcome and primary denominator operationally consistent."
            )
        elif kind == "death":
            plan.strategy = IntercurrentEventStrategy.HYPOTHETICAL
            plan.operational_rule = (
                "Post-death endpoint values are not imputed in the primary analysis. Estimate "
                "the outcome under the hypothetical condition that the participant remained "
                "alive through assessment, and assess departures with a prespecified "
                "worst-plausible delta sensitivity analysis."
            )
            plan.rationale = (
                "Death makes the patient-reported endpoint undefined; a hypothetical strategy "
                "keeps that assumption explicit and testable."
            )
        elif kind in {"switch", "rescue"}:
            plan.strategy = IntercurrentEventStrategy.TREATMENT_POLICY
            plan.operational_rule = (
                "Retain all outcome observations collected after the event in the primary "
                "analysis, record timing and reason, and repeat the analysis censoring at the "
                "event as a supportive analysis."
            )
            plan.rationale = (
                "The primary effect concerns outcomes after offering the study intervention, "
                "regardless of additional care; censoring is reserved for a supportive analysis."
            )
        else:
            plan.strategy = IntercurrentEventStrategy.TREATMENT_POLICY
            plan.operational_rule = (
                "Keep the participant in the assigned analysis population and use all available "
                "post-event outcome assessments regardless of intervention completion. Summarize "
                "attendance, exposure, timing, and reason separately."
            )
            plan.rationale = (
                "A treatment-policy strategy avoids conditioning the primary result on "
                "post-baseline intervention completion."
            )
        plan.provenance = Provenance(
            status=EvidenceStatus.INFERRED,
            note=(
                "Operational proposal generated because the protocol did not specify an ICE "
                "strategy; statistical and clinical confirmation is required."
            ),
        )

    @staticmethod
    def _add_event_clarification(ir: SAPIR, plan: IntercurrentEventPlan) -> None:
        add_clarification(
            ir,
            item_id=f"confirm-{plan.id}",
            module="complex_data",
            question=(
                f"请确认估计目标 {plan.estimand_id} 对伴发事件“{plan.event}”采用 "
                f"{plan.strategy.value} 策略及以下操作规则：{plan.operational_rule}"
            ),
            paths=[f"intercurrent_events.{len(ir.intercurrent_events) - 1}"],
        )

    def _enrich_missing_data(
        self,
        ir: SAPIR,
        estimand_id: str,
        endpoint: Endpoint,
        primary_method: AnalysisMethodSpec | None,
    ) -> MissingDataPlan:
        plans = [item for item in ir.missing_data if item.estimand_id == estimand_id]
        if plans:
            plan = plans[0]
        else:
            plan = MissingDataPlan(
                id=f"missing-{estimand_id}-general",
                estimand_id=estimand_id,
                reason=(
                    "loss to follow-up, withdrawal, or an unavailable scheduled endpoint assessment"
                ),
                mechanism=MissingnessMechanism.UNRESOLVED,
                primary_method="",
                provenance=Provenance(status=EvidenceStatus.MISSING),
            )
            ir.missing_data.append(plan)

        if (
            plan.provenance.status in {EvidenceStatus.CONFIRMED, EvidenceStatus.USER_CONFIRMED}
            and not self._is_missing(plan.primary_method)
        ):
            return plan
        binary_response_cmh = self._binary_response_cmh(endpoint, primary_method)
        if binary_response_cmh and plan.provenance.status in {
            EvidenceStatus.INFERRED, EvidenceStatus.MISSING
        } and not self._source_missing_rule(plan):
            plan.mechanism = MissingnessMechanism.UNRESOLVED
            plan.primary_method = (
                "Classify an unavailable primary-visit binary response as non-response, retain "
                "the participant in the randomized analysis denominator, and apply the same "
                "stratified primary analysis. Tabulate missing assessments and reasons by arm."
            )
            plan.sensitivity_method = (
                "Repeat the stratified primary analysis under explicit arm-specific assignments "
                "of missing responses other than death: all non-response, missing active-arm "
                "response with placebo non-response, and active-arm non-response with missing "
                "placebo response."
            )
            plan.tipping_point_rule = (
                "Vary the number of non-death missing placebo responses assigned as responders "
                "from zero to all such responses, rerun the primary contrast, and report the "
                "first assignment that changes its conclusion."
            )
        elif plan.mechanism == MissingnessMechanism.UNRESOLVED:
            plan.mechanism = MissingnessMechanism.MAR
        if self._is_missing(plan.primary_method):
            plan.primary_method = self._primary_missing_method(endpoint, primary_method)
        if self._is_missing(plan.sensitivity_method):
            plan.sensitivity_method = self._sensitivity_missing_method(endpoint.endpoint_type)
        if self._is_missing(plan.tipping_point_rule):
            plan.tipping_point_rule = self._tipping_point_rule(endpoint.endpoint_type)
        plan.provenance = Provenance(
            status=EvidenceStatus.INFERRED,
            note=(
                "Endpoint- and model-compatible primary handling and a separate sensitivity "
                "analysis are proposals because the protocol did not specify a missing-data "
                "strategy."
            ),
        )
        add_clarification(
            ir,
            item_id=f"confirm-{plan.id}",
            module="complex_data",
            question=(
                f"请确认估计目标 {estimand_id} 的缺失结局主处理、"
                "与所选主模型匹配的敏感性分析及临界点规则。"
            ),
            paths=[f"missing_data.{ir.missing_data.index(plan)}"],
        )
        return plan

    @staticmethod
    def _source_missing_rule(plan: MissingDataPlan) -> bool:
        return any(
            term in item.quote.lower()
            for item in plan.provenance.evidence
            for term in ("missing", "imput", "non-respon", "nonrespon", "欠失", "缺失")
        )

    @staticmethod
    def _binary_response_cmh(
        endpoint: Endpoint, primary_method: AnalysisMethodSpec | None
    ) -> bool:
        if not ComplexDataModule._binary_response_endpoint(endpoint) or primary_method is None:
            return False
        model = primary_method.model.lower()
        return "cochran-mantel-haenszel" in model or "cmh" in model

    @staticmethod
    def _binary_response_endpoint(endpoint: Endpoint) -> bool:
        if endpoint.endpoint_type != EndpointType.BINARY:
            return False
        text = f"{endpoint.name} {endpoint.definition}".lower()
        return any(
            term in text
            for term in ("responder", "response", "remission", "clearance", "achieving", "应答", "缓解")
        )

    @staticmethod
    def _bind_missing_strategy(
        ir: SAPIR,
        estimand_id: str,
        plan: MissingDataPlan,
    ) -> None:
        for method in ir.analysis_methods:
            if (
                method.estimand_id == estimand_id
                and method.role != AnalysisRole.SENSITIVITY
                and method.provenance.status in {EvidenceStatus.INFERRED, EvidenceStatus.MISSING}
                and (
                    not method.missing_data_strategy
                    or (
                        "non-response" in plan.primary_method.lower()
                        and "model-compatible multiple imputation" in
                        method.missing_data_strategy.lower()
                    )
                )
            ):
                method.missing_data_strategy = plan.primary_method

    @staticmethod
    def _add_sensitivity_method(
        ir: SAPIR,
        estimand_id: str,
        plan: MissingDataPlan,
    ) -> None:
        if plan.provenance.status in {EvidenceStatus.CONFIRMED, EvidenceStatus.USER_CONFIRMED}:
            return
        primary = next(
            (
                method
                for method in ir.analysis_methods
                if method.estimand_id == estimand_id and method.role == AnalysisRole.PRIMARY
            ),
            None,
        )
        if primary is None or any(
            method.estimand_id == estimand_id and method.role == AnalysisRole.SENSITIVITY
            for method in ir.analysis_methods
        ):
            return
        assigned_response = "non-response" in plan.primary_method.lower()
        ir.analysis_methods.append(
            AnalysisMethodSpec(
                id=f"analysis-{estimand_id}-sensitivity-mnar",
                estimand_id=estimand_id,
                role=AnalysisRole.SENSITIVITY,
                endpoint_type=primary.endpoint_type,
                analysis_population_id=primary.analysis_population_id,
                model=(primary.model if assigned_response else
                       plan.sensitivity_method or "delta-adjusted pattern-mixture model"),
                effect_measure=primary.effect_measure,
                test_method=(
                    "Repeat the primary contrast across the prespecified departure grid and "
                    "identify where its direction, confidence interval, or conclusion changes."
                ),
                covariates=list(primary.covariates),
                missing_data_strategy=plan.sensitivity_method,
                assumptions=(
                    ["missing-response assignments span unfavorable and favorable outcomes"]
                    if assigned_response else
                    [
                        "missing not at random",
                        "the departure grid spans clinically plausible departures from the primary assumption",
                    ]
                ),
                rationale=(
                    "This sensitivity analysis varies the primary missing-response assignment "
                    "and measures robustness by a tipping point."
                    if assigned_response else
                    "This sensitivity analysis changes the MAR assumption in the primary analysis "
                    "to explicit MNAR departures and measures robustness by a tipping point."
                ),
                provenance=Provenance(
                    status=EvidenceStatus.INFERRED,
                    note="System-proposed sensitivity analysis; confirmation required.",
                ),
            )
        )

    @staticmethod
    def _sync_estimand_strategies(ir: SAPIR, estimand_id: str) -> None:
        estimand = next(item for item in ir.estimands if item.id == estimand_id)
        supported = [
            f"{plan.event}: {plan.strategy.value}; {plan.operational_rule}"
            for plan in ir.intercurrent_events
            if plan.estimand_id == estimand_id
        ]
        if supported:
            estimand.intercurrent_event_strategies = supported

    @staticmethod
    def _event_kind(event: str) -> str:
        value = event.lower()
        if "death" in value or "死亡" in value:
            return "death"
        if "rescue" in value or "救援" in value:
            return "rescue"
        if any(term in value for term in ("switch", "alternative", "concomitant", "换药")):
            return "switch"
        return "discontinuation"

    @staticmethod
    def _primary_missing_method(
        endpoint: Endpoint, primary_method: AnalysisMethodSpec | None
    ) -> str:
        endpoint_type = endpoint.endpoint_type
        model = primary_method.model.lower() if primary_method else ""
        if endpoint_type == EndpointType.TIME_TO_EVENT:
            return (
                "Use all observed event and censoring times; censor event-free participants at "
                "their last confirmed event-free assessment under the primary non-informative "
                "censoring assumption, with active follow-up status summarized by treatment."
            )
        if endpoint_type == EndpointType.BINARY:
            return (
                "Use model-compatible multiple imputation under MAR, conditioning on treatment, "
                "baseline outcome/risk factors and observed follow-up; fit the primary binary "
                "model in each imputed data set and combine estimates using Rubin's rules."
            )
        if endpoint_type == EndpointType.CONTINUOUS:
            if "mixed" in model or "repeated" in model:
                baseline = (
                    "baseline and post-baseline values"
                    if "baseline value" in model else "scheduled outcome values"
                )
                return (
                    "Use the likelihood-based longitudinal primary model with all observed "
                    f"{baseline} and no single imputation, under MAR conditional on observed "
                    "outcomes and prespecified predictors."
                )
            return (
                "Use model-compatible multiple imputation under MAR for an unavailable "
                "single-timepoint outcome, conditioning on treatment and observed predictors; "
                "refit the primary continuous-outcome model in each imputed data set and combine "
                "estimates using Rubin's rules."
            )
        if endpoint_type == EndpointType.ORDINAL:
            return (
                "Use model-compatible ordinal multiple imputation under MAR, conditioning on "
                "treatment and observed predictors; refit the primary ordinal model in each "
                "imputed data set and combine estimates using Rubin's rules."
            )
        if endpoint_type == EndpointType.COUNT:
            offset = (
                " and its prespecified exposure offset"
                if "offset" in model else ""
            )
            return (
                "Fit the primary count model using observed outcomes"
                f"{offset} under MAR conditional on observed predictors; summarize missing "
                "counts and their reasons by treatment, and impute missing covariates when needed."
            )
        return (
            "Analyze all observed endpoint data and describe the amount, timing and reasons for "
            "missingness; use model-compatible multiple imputation under MAR when the endpoint "
            "supports a formal contrast."
        )

    @staticmethod
    def _sensitivity_missing_method(endpoint_type: EndpointType) -> str:
        if endpoint_type == EndpointType.TIME_TO_EVENT:
            return (
                "Assess informative censoring with a prespecified tipping-point analysis that "
                "multiplies the post-censoring event hazard over a clinically plausible grid; "
                "refit the primary time-to-event model at each multiplier."
            )
        return (
            "Use an MNAR pattern-mixture sensitivity analysis, shifting imputed missing outcomes "
            "over the standardized departure grid 0, ±0.25, ±0.50, ±0.75 and ±1.00 residual SD "
            "or the endpoint-scale equivalent; refit the primary model at each value."
        )

    @staticmethod
    def _tipping_point_rule(endpoint_type: EndpointType) -> str:
        parameter = "post-censoring hazard multiplier" if endpoint_type == EndpointType.TIME_TO_EVENT else "adverse departure"
        return (
            f"Increase the {parameter} until the primary conclusion changes; report the smallest "
            "tipping-point value and compare it with clinically plausible departures."
        )

    @staticmethod
    def _is_missing(value: str | None) -> bool:
        if not value:
            return True
        normalized = value.strip().lower()
        return normalized.startswith("not specified") or normalized in {
            "待确认",
            "tbd",
            "unresolved",
        }
