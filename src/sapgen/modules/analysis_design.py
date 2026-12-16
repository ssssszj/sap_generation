from __future__ import annotations

import re
from dataclasses import dataclass, replace

from sapgen.domain.models import (
    SAPIR,
    AnalysisMethodSpec,
    AnalysisPopulation,
    AnalysisRole,
    Endpoint,
    EndpointType,
    Estimand,
    EvidenceStatus,
    Provenance,
)
from sapgen.modules.common import add_clarification


@dataclass(frozen=True, slots=True)
class MethodCandidate:
    model: str
    effect_measure: str
    test_method: str
    assumptions: tuple[str, ...]


MULTI_ARM_CANDIDATES: dict[EndpointType, MethodCandidate] = {
    EndpointType.CONTINUOUS: MethodCandidate(
        model="ANCOVA with treatment as a fixed effect and baseline value as a covariate",
        effect_measure="adjusted mean difference with two-sided 95% confidence interval",
        test_method="two-sided Wald test at alpha 0.05",
        assumptions=("linearity", "approximately normal residuals", "homogeneous variance"),
    ),
    EndpointType.BINARY: MethodCandidate(
        model="logistic regression with treatment as a fixed effect",
        effect_measure="odds ratio with two-sided 95% confidence interval",
        test_method="two-sided Wald test at alpha 0.05",
        assumptions=("independent observations", "correct link function"),
    ),
    EndpointType.TIME_TO_EVENT: MethodCandidate(
        model="Cox proportional hazards regression with treatment as a covariate",
        effect_measure="hazard ratio with two-sided 95% confidence interval",
        test_method="stratified log-rank test at two-sided alpha 0.05",
        assumptions=("proportional hazards", "non-informative censoring"),
    ),
    EndpointType.COUNT: MethodCandidate(
        model="negative binomial regression with log exposure as an offset",
        effect_measure="rate ratio with two-sided 95% confidence interval",
        test_method="two-sided Wald test at alpha 0.05",
        assumptions=("conditional mean-variance relationship",),
    ),
    EndpointType.ORDINAL: MethodCandidate(
        model="proportional odds logistic regression",
        effect_measure="common odds ratio with two-sided 95% confidence interval",
        test_method="two-sided Wald test at alpha 0.05",
        assumptions=("proportional odds",),
    ),
    EndpointType.OTHER: MethodCandidate(
        model="descriptive analysis appropriate to the endpoint definition",
        effect_measure="endpoint-specific descriptive summary",
        test_method="no formal hypothesis test unless prespecified after review",
        assumptions=(),
    ),
}


MULTI_ARM_REPEATED_CANDIDATES: dict[EndpointType, MethodCandidate] = {
    EndpointType.CONTINUOUS: MethodCandidate(
        model=(
            "mixed model for repeated measures with treatment, categorical visit, "
            "treatment-by-visit interaction, baseline value, and within-participant covariance"
        ),
        effect_measure=(
            "treatment difference in model-estimated means at each prespecified visit "
            "with two-sided 95% confidence intervals"
        ),
        test_method="prespecified treatment contrast at the primary visit; two-sided test",
        assumptions=(
            "appropriate within-participant covariance",
            "missing at random conditional on observed data",
        ),
    ),
    EndpointType.BINARY: MethodCandidate(
        model=(
            "logistic generalized linear mixed model with treatment, categorical visit, "
            "treatment-by-visit interaction, and participant-specific random intercept"
        ),
        effect_measure=(
            "treatment odds ratio and response proportions at each prespecified visit "
            "with two-sided 95% confidence intervals"
        ),
        test_method="prespecified treatment contrast at the primary visit; two-sided test",
        assumptions=("correct logit link", "within-participant correlation"),
    ),
    EndpointType.COUNT: MethodCandidate(
        model=(
            "negative binomial mixed model with treatment, categorical visit, "
            "treatment-by-visit interaction, participant random intercept, and exposure offset"
        ),
        effect_measure="treatment rate ratio at each visit with 95% confidence interval",
        test_method="prespecified treatment contrast at the primary visit; two-sided test",
        assumptions=(
            "negative-binomial mean-variance relationship",
            "within-participant correlation",
        ),
    ),
    EndpointType.ORDINAL: MethodCandidate(
        model=(
            "cumulative-logit mixed model with treatment, categorical visit, "
            "treatment-by-visit interaction, and participant random intercept"
        ),
        effect_measure="common treatment odds ratio at each visit with 95% confidence interval",
        test_method="prespecified treatment contrast at the primary visit; two-sided test",
        assumptions=("proportional odds", "within-participant correlation"),
    ),
}


SINGLE_ARM_REPEATED_CANDIDATES: dict[EndpointType, MethodCandidate] = {
    EndpointType.CONTINUOUS: MethodCandidate(
        model=(
            "linear mixed-effects model with categorical time as a fixed effect and a "
            "participant-specific random intercept"
        ),
        effect_measure=(
            "estimated mean change from baseline at each post-baseline timepoint with "
            "two-sided 95% confidence intervals"
        ),
        test_method=(
            "two-sided Wald tests of prespecified baseline-to-follow-up contrasts at alpha 0.05"
        ),
        assumptions=(
            "approximately normal conditional residuals",
            "correct within-participant covariance structure",
            "missing at random conditional on observed data",
        ),
    ),
    EndpointType.BINARY: MethodCandidate(
        model=(
            "logistic generalized linear mixed model with categorical time as a fixed effect "
            "and a participant-specific random intercept"
        ),
        effect_measure="odds ratio at each follow-up versus baseline with 95% confidence interval",
        test_method="two-sided Wald tests of time contrasts at alpha 0.05",
        assumptions=("correct logit link", "adequate within-participant correlation model"),
    ),
    EndpointType.COUNT: MethodCandidate(
        model=(
            "negative binomial generalized linear mixed model with categorical time as a fixed "
            "effect and a participant-specific random intercept"
        ),
        effect_measure="rate ratio at each follow-up versus baseline with 95% confidence interval",
        test_method="two-sided Wald tests of time contrasts at alpha 0.05",
        assumptions=("negative-binomial mean-variance relationship", "correct exposure offset"),
    ),
    EndpointType.ORDINAL: MethodCandidate(
        model=(
            "cumulative-logit mixed model with categorical time as a fixed effect and a "
            "participant-specific random intercept"
        ),
        effect_measure="common odds ratio at each follow-up versus baseline with 95% CI",
        test_method="two-sided Wald tests of time contrasts at alpha 0.05",
        assumptions=("proportional odds", "adequate within-participant correlation model"),
    ),
    EndpointType.TIME_TO_EVENT: MethodCandidate(
        model="Kaplan-Meier analysis for the single study cohort",
        effect_measure=(
            "median time-to-event and event-free probability with 95% confidence intervals"
        ),
        test_method="descriptive inference; no between-group test for a single cohort",
        assumptions=("non-informative censoring",),
    ),
    EndpointType.OTHER: MethodCandidate(
        model="descriptive or qualitative thematic analysis appropriate to the endpoint",
        effect_measure="theme frequencies and structured descriptive summaries",
        test_method="no formal hypothesis test",
        assumptions=("prespecified coding framework",),
    ),
}


SINGLE_ARM_DESCRIPTIVE_CANDIDATES: dict[EndpointType, MethodCandidate] = {
    EndpointType.CONTINUOUS: MethodCandidate(
        model="single-cohort descriptive summary at each scheduled analysis visit",
        effect_measure="mean and standard deviation with a 95% confidence interval for the mean",
        test_method="descriptive estimation; no between-group hypothesis test",
        assumptions=(),
    ),
    EndpointType.BINARY: MethodCandidate(
        model="single-cohort response proportion at each scheduled analysis visit",
        effect_measure="number and proportion with an exact binomial 95% confidence interval",
        test_method="descriptive estimation; no between-group hypothesis test",
        assumptions=("independent participants",),
    ),
    EndpointType.TIME_TO_EVENT: SINGLE_ARM_REPEATED_CANDIDATES[EndpointType.TIME_TO_EVENT],
    EndpointType.COUNT: MethodCandidate(
        model="single-cohort event-count and exposure summary",
        effect_measure="event count and crude rate per protocol-defined exposure unit",
        test_method="descriptive estimation; no between-group hypothesis test",
        assumptions=("consistent exposure definition",),
    ),
    EndpointType.ORDINAL: MethodCandidate(
        model="single-cohort ordered-category frequency summary",
        effect_measure="number and proportion in each ordered category",
        test_method="descriptive estimation; no between-group hypothesis test",
        assumptions=(),
    ),
    EndpointType.OTHER: SINGLE_ARM_REPEATED_CANDIDATES[EndpointType.OTHER],
}


def is_single_arm(ir: SAPIR) -> bool:
    """Return true only when extraction supports a within-cohort interpretation."""

    if len(ir.study.treatment_arms) > 1:
        return False
    randomization = (ir.study.randomization or "").strip().lower()
    no_randomization_terms = (
        "none",
        "not specified",
        "not described",
        "no randomization",
        "no randomisation",
        "non-randomized",
        "non-randomised",
        "n/a",
    )
    if randomization and not any(term in randomization for term in no_randomization_terms):
        return False
    design_text = " ".join(
        [
            ir.study.design or "",
            ir.study.provenance.note or "",
            *(item.treatment_condition for item in ir.estimands),
        ]
    ).lower()
    signals = (
        "single-arm",
        "single arm",
        "single-group",
        "single group",
        "no comparator",
        "within-participant",
        "within participant",
        "pre-post",
        "pre post",
    )
    return len(ir.study.treatment_arms) == 1 or any(signal in design_text for signal in signals)


def has_repeated_measurements(ir: SAPIR, endpoint: Endpoint) -> bool:
    """Detect a repeated endpoint, rather than a longitudinal study alone."""

    timepoint = (endpoint.timepoint or "").lower()
    fields = tuple(
        value.lower() for value in (endpoint.timepoint, endpoint.definition, endpoint.derivation)
        if value
    )
    explicit = (
        "daily", "weekly", "monthly", "repeated", "longitudinal", "each visit",
        "each follow-up", "each scheduled follow-up", "each assessment",
        "each scheduled assessment", "multiple visits", "all visits",
        "at visits", "throughout treatment", "ecological momentary assessment",
        "random prompts", "每周", "每月", "每天", "多次访视",
    )
    if any(term in timepoint for term in explicit):
        return True

    def visit_count(value: str) -> int:
        # A parenthetical day/week/month is often a second label for one visit.
        aliases = re.sub(
            r"\b(?:week|month|day)\s*-?\d+\s*\(\s*(?:week|month|day)\s*-?\d+\s*\)",
            " visit_alias ",
            value,
        )
        tokens = set(re.findall(
            r"\b(?:week|month|day)\s*-?\d+\b|\b\d+\s*(?:weeks|months|days)\b",
            aliases,
        ))
        return len(tokens) + aliases.count("visit_alias")

    named_change = any(
        term in f"{endpoint.name} {endpoint.definition}".lower()
        for term in ("change from baseline", "change in", "difference from baseline", "基线变化")
    )
    if visit_count(timepoint) == 1:
        if "baseline" not in timepoint and "基线" not in timepoint:
            return False
        if named_change:
            return False
    if any(term in field for field in fields for term in explicit):
        return True
    for field in fields:
        if visit_count(field) >= 2:
            return True
        if field == timepoint and visit_count(field) and (
            "baseline" in field or "基线" in field
        ) and re.search(r"[,，;；]|\band\b|\bto\b|至|、", field):
            return True
        if ("baseline" in field or "基线" in field) and any(
            term in field
            for term in ("follow-up assessments", "follow-up visits", "post-baseline visits", "随访访视")
        ):
            return True
    return False


def has_baseline_measurement(endpoint: Endpoint) -> bool:
    """Require an endpoint-level baseline before proposing baseline adjustment."""

    text = " ".join(
        value for value in (endpoint.timepoint, endpoint.definition, endpoint.derivation) if value
    ).lower()
    if re.search(r"\b(?:no|without|unavailable) baseline\b", text):
        return False
    return "baseline" in text or "基线" in text


def has_exposure_denominator(endpoint: Endpoint) -> bool:
    text = " ".join(
        value for value in (endpoint.name, endpoint.definition, endpoint.derivation) if value
    ).lower()
    return any(
        term in text
        for term in ("person-time", "person-years", "patient-years", "exposure time", "per year")
    )


class AnalysisDesignModule:
    """Preserve supported decisions and add explicitly labelled executable fallbacks."""

    def enrich(self, ir: SAPIR) -> SAPIR:
        self._ensure_endpoint_hierarchy(ir)
        self._ensure_analysis_population(ir)
        self._ensure_primary_estimands(ir)
        endpoints = {endpoint.id: endpoint for endpoint in ir.endpoints}
        estimands = {estimand.id: estimand for estimand in ir.estimands}
        self._complete_missing_summaries(ir, endpoints)
        self._repair_inferred_roles(ir, estimands, endpoints)
        population_id = self._default_population(ir)
        for estimand in ir.estimands:
            endpoint = endpoints.get(estimand.endpoint_id)
            if endpoint is None:
                continue
            expected_role = (
                AnalysisRole.PRIMARY if endpoint.priority == "primary" else AnalysisRole.SUPPORTIVE
            )
            candidate = self._candidate(ir, endpoint)
            if expected_role == AnalysisRole.SUPPORTIVE:
                candidate = MethodCandidate(
                    model=candidate.model,
                    effect_measure=candidate.effect_measure,
                    test_method=(
                        "supportive estimation; no formal secondary hypothesis test "
                        "unless prespecified"
                    ),
                    assumptions=candidate.assumptions,
                )
            existing = next(
                (
                    method
                    for method in ir.analysis_methods
                    if method.estimand_id == estimand.id and method.role == expected_role
                ),
                None,
            )
            if existing is not None:
                self._repair_inferred_incompatible_method(ir, existing, candidate, endpoint)
                self._complete_placeholder_method(ir, existing, candidate, endpoint)
                continue
            if population_id is not None:
                method = AnalysisMethodSpec(
                    id=f"analysis-proposed-{estimand.id}",
                    estimand_id=estimand.id,
                    role=expected_role,
                    endpoint_type=endpoint.endpoint_type,
                    analysis_population_id=population_id,
                    model=candidate.model,
                    effect_measure=candidate.effect_measure,
                    test_method=candidate.test_method,
                    covariates=self._candidate_covariates(ir, candidate, endpoint),
                    assumptions=list(candidate.assumptions),
                    rationale=(
                        "Executable design-aware fallback selected from arm structure, endpoint "
                        "scale and visit schedule. It is a proposed SAP decision requiring review, "
                        "not a claim about the protocol."
                    ),
                    provenance=Provenance(
                        status=EvidenceStatus.INFERRED,
                        note="System-proposed executable analysis; confirm before SAP finalization.",
                    ),
                )
                ir.analysis_methods.append(method)
            add_clarification(
                ir,
                item_id=f"confirm-analysis-{estimand.id}",
                module="analysis_design",
                question=(
                    f"请确认估计目标 {estimand.id} 的系统建议分析，包括人群、模型、效应量、"
                    "协变量/分层因素、不确定性区间和判定规则。"
                ),
                paths=["analysis_methods"],
            )
        ir.touch()
        return ir

    @staticmethod
    def _ensure_analysis_population(ir: SAPIR) -> None:
        if not ir.endpoints:
            return
        randomization = (ir.study.randomization or "").lower()
        randomized = any(
            term in randomization for term in ("randomized", "randomised", "randomly")
        ) and not any(
            term in randomization
            for term in ("not randomized", "not randomised", "non-random", "no random")
        )
        definition = (
            "All randomized participants, analyzed according to randomized treatment assignment, "
            "including participants who discontinue, switch treatment, or have no observed primary "
            "endpoint. Missing outcomes remain in the denominator and follow the missing-data plan."
            if randomized
            else (
                "All enrolled eligible participants, retained in the analysis regardless of "
                "intervention completion. Missing outcomes remain in the denominator and follow "
                "the missing-data plan."
            )
        )
        preferred = next(
            (
                item for item in ir.analysis_populations
                if AnalysisDesignModule._is_full_analysis_population(item)
            ),
            None,
        )
        if preferred is not None:
            if (
                preferred.provenance.status in {EvidenceStatus.INFERRED, EvidenceStatus.MISSING}
                and AnalysisDesignModule._is_missing(preferred.definition)
            ):
                preferred.definition = definition
                preferred.denominator_rule = (
                    "All randomized participants by assigned group."
                    if randomized else "All enrolled eligible participants."
                )
                preferred.provenance = Provenance(
                    status=EvidenceStatus.INFERRED,
                    evidence=list(preferred.provenance.evidence),
                    note=(
                        "The source did not define this analysis set. This executable membership "
                        "and denominator rule is a system proposal requiring confirmation."
                    ),
                )
                add_clarification(
                    ir,
                    item_id=f"confirm-population-{preferred.id}",
                    module="analysis_design",
                    question=(
                        f"请确认分析人群 {preferred.id} 的入组、退出或转换治疗后的归组规则，"
                        "以及缺失结局在分母中的处理。"
                    ),
                    paths=["analysis_populations"],
                )
            return
        if any(
            not AnalysisDesignModule._is_safety_population(item)
            and not AnalysisDesignModule._is_missing(item.definition)
            for item in ir.analysis_populations
        ):
            return
        ir.analysis_populations.append(
            AnalysisPopulation(
                id="FAS-PROPOSED",
                name="Proposed Full Analysis Set",
                definition=definition,
                denominator_rule=(
                    "All randomized participants by assigned group."
                    if randomized else "All enrolled eligible participants."
                ),
                provenance=Provenance(
                    status=EvidenceStatus.INFERRED,
                    note="System-proposed analysis population; confirmation required.",
                ),
            )
        )

    @classmethod
    def _ensure_primary_estimands(cls, ir: SAPIR) -> None:
        existing = {item.endpoint_id for item in ir.estimands}
        population = cls._default_population(ir)
        population_name = next(
            (item.name for item in ir.analysis_populations if item.id == population),
            "Proposed target population",
        )
        treatment = (
            " versus ".join(ir.study.treatment_arms)
            if len(ir.study.treatment_arms) > 1
            else (ir.study.treatment_arms[0] if ir.study.treatment_arms else "Study intervention")
        )
        for endpoint in ir.endpoints:
            if endpoint.priority not in {"primary", "secondary"} or endpoint.id in existing:
                continue
            ir.estimands.append(
                Estimand(
                    id=f"estimand-proposed-{endpoint.id}",
                    objective=(
                        f"Estimate the treatment effect for {endpoint.name}"
                        if endpoint.priority == "primary"
                        else f"Describe the supportive treatment result for {endpoint.name}"
                    ),
                    population=population_name,
                    variable=endpoint.definition,
                    treatment_condition=treatment,
                    population_summary=cls._population_summary(endpoint.endpoint_type),
                    endpoint_id=endpoint.id,
                    provenance=Provenance(
                        status=EvidenceStatus.INFERRED,
                        note="System-proposed estimand frame; confirmation required.",
                    ),
                )
            )

    @classmethod
    def _complete_missing_summaries(
        cls, ir: SAPIR, endpoints: dict[str, Endpoint]
    ) -> None:
        for estimand in ir.estimands:
            endpoint = endpoints.get(estimand.endpoint_id)
            if endpoint is None or not cls._is_missing(estimand.population_summary):
                continue
            if estimand.provenance.status == EvidenceStatus.USER_CONFIRMED:
                continue
            method = next(
                (
                    item for item in ir.analysis_methods
                    if item.estimand_id == estimand.id
                    and not cls._is_missing(item.effect_measure)
                ),
                None,
            )
            estimand.population_summary = (
                method.effect_measure if method is not None
                else cls._candidate(ir, endpoint).effect_measure
            )
            estimand.provenance = Provenance(
                status=EvidenceStatus.INFERRED,
                evidence=list(estimand.provenance.evidence),
                note=(
                    "Source-supported estimand attributes were retained. The population-level "
                    "summary is a method-compatible proposal requiring confirmation."
                ),
            )
            add_clarification(
                ir,
                item_id=f"confirm-estimand-summary-{estimand.id}",
                module="analysis_design",
                question=(
                    f"请确认估计目标 {estimand.id} 的总体汇总量是否与所选分析方法和临床问题一致。"
                ),
                paths=["estimands"],
            )

    @staticmethod
    def _population_summary(endpoint_type: EndpointType) -> str:
        return {
            EndpointType.CONTINUOUS: "adjusted mean difference or mean change, with 95% CI",
            EndpointType.BINARY: "odds ratio and response proportions, with 95% CIs",
            EndpointType.TIME_TO_EVENT: "hazard ratio and event-free probabilities, with 95% CIs",
            EndpointType.COUNT: "rate ratio with 95% CI",
            EndpointType.ORDINAL: "common odds ratio with 95% CI",
            EndpointType.OTHER: "structured descriptive summary",
        }[endpoint_type]

    @staticmethod
    def _ensure_endpoint_hierarchy(ir: SAPIR) -> None:
        if not ir.endpoints or any(endpoint.priority == "primary" for endpoint in ir.endpoints):
            return
        title_tokens = {
            token for token in ir.study.title.lower().replace("-", " ").split() if len(token) >= 4
        }

        def relevance(endpoint: Endpoint) -> tuple[int, int]:
            value = f"{endpoint.name} {endpoint.definition}".lower()
            overlap = sum(token in value for token in title_tokens)
            quantitative = int(endpoint.endpoint_type != EndpointType.OTHER)
            return overlap, quantitative

        proposed_primary = max(ir.endpoints, key=relevance)
        proposed_primary.priority = "primary"
        proposed_primary.provenance = Provenance(
            status=EvidenceStatus.INFERRED,
            evidence=list(proposed_primary.provenance.evidence),
            note=(
                "The protocol did not declare a formal endpoint hierarchy. This endpoint is a "
                "proposed primary because it most directly matches the study title/objective; "
                "confirmation is required."
            ),
        )
        for endpoint in ir.endpoints:
            if endpoint.id == proposed_primary.id or endpoint.priority != "exploratory":
                continue
            if endpoint.endpoint_type != EndpointType.OTHER:
                endpoint.priority = "secondary"
                endpoint.provenance = Provenance(
                    status=EvidenceStatus.INFERRED,
                    evidence=list(endpoint.provenance.evidence),
                    note=(
                        "The protocol did not declare a formal hierarchy; this quantitative "
                        "outcome is proposed as secondary and requires confirmation."
                    ),
                )
        add_clarification(
            ir,
            item_id="confirm-endpoint-hierarchy-proposal",
            module="analysis_design",
            question=(
                f"方案未声明正式终点层级。请确认将 {proposed_primary.name} 作为 proposed "
                "primary、其他定量结局作为 secondary、定性结局作为 exploratory。"
            ),
            paths=["endpoints"],
        )

    @classmethod
    def _repair_inferred_incompatible_method(
        cls,
        ir: SAPIR,
        method: AnalysisMethodSpec,
        candidate: MethodCandidate,
        endpoint: Endpoint,
    ) -> bool:
        """Replace an unsupported model guess when the endpoint design contradicts it."""
        if method.provenance.status not in {EvidenceStatus.INFERRED, EvidenceStatus.MISSING}:
            return False
        if cls._method_named_in_evidence(method):
            return False
        model = (method.model or "").lower()
        repeated = has_repeated_measurements(ir, endpoint)
        longitudinal = any(
            term in model
            for term in (
                "mixed model", "mixed-effects", "mixed effects", "multilevel",
                "generalized estimating", "gee", "repeated measures", "longitudinal",
            )
        )
        needs_longitudinal = (
            repeated
            and endpoint.endpoint_type in MULTI_ARM_REPEATED_CANDIDATES
            and not longitudinal
            and not is_single_arm(ir)
        )
        needs_stratified_binary = (
            endpoint.priority == "primary"
            and endpoint.endpoint_type == EndpointType.BINARY
            and "Cochran-Mantel-Haenszel" in candidate.model
            and "cochran-mantel-haenszel" not in model
            and "cmh" not in model
        )
        if not (needs_longitudinal or needs_stratified_binary):
            return False
        method.model = candidate.model
        method.effect_measure = candidate.effect_measure
        method.test_method = candidate.test_method
        method.assumptions = list(candidate.assumptions)
        candidate_covariates = cls._candidate_covariates(ir, candidate, endpoint)
        method.covariates = list(dict.fromkeys([*method.covariates, *candidate_covariates]))
        method.rationale = (
            "Design-compatibility repair of an inferred, source-unsupported model: "
            "the endpoint's repeated assessments or protocol-stated randomization strata "
            "require a corresponding analysis structure. Confirm this proposal before use."
        )
        method.provenance = Provenance(
            status=EvidenceStatus.INFERRED,
            evidence=list(method.provenance.evidence),
            note="Design-compatible analysis proposal; source-stated decisions remain unchanged.",
        )
        add_clarification(
            ir,
            item_id=f"confirm-design-compatible-method-{method.id}",
            module="analysis_design",
            question=(
                f"请确认分析方法 {method.id} 对结局 {endpoint.id} 的重复测量或随机分层"
                "处理、效应量及检验规则。"
            ),
            paths=["analysis_methods", "endpoints"],
        )
        return True

    @staticmethod
    def _method_named_in_evidence(method: AnalysisMethodSpec) -> bool:
        named_method = re.compile(
            r"\b(?:ancova|analysis of covariance|logistic regression|"
            r"mantel.{0,4}haenszel|\bcmh\b|fisher(?:'s)? exact|"
            r"mixed[ -]effects?|mixed model|generalized estimating|"
            r"cox(?: regression)?|proportional hazards|kaplan[ -]meier|"
            r"paired t[ -]?test|negative binomial|decision guideline)\b",
            re.IGNORECASE,
        )
        return any(named_method.search(item.quote) for item in method.provenance.evidence)

    @classmethod
    def _complete_placeholder_method(
        cls,
        ir: SAPIR,
        method: AnalysisMethodSpec,
        candidate: MethodCandidate,
        endpoint: Endpoint,
    ) -> bool:
        changed = False
        if cls._is_missing(method.model):
            method.model = candidate.model
            changed = True
        if cls._is_missing(method.effect_measure):
            method.effect_measure = candidate.effect_measure
            changed = True
        if cls._is_missing(method.test_method):
            method.test_method = candidate.test_method
            changed = True
        may_complete_empty = method.provenance.status in {
            EvidenceStatus.INFERRED, EvidenceStatus.MISSING
        }
        if (may_complete_empty and not method.assumptions) or (
            method.assumptions and all(cls._is_missing(item) for item in method.assumptions)
        ):
            method.assumptions = list(candidate.assumptions)
            changed = True
        if (
            (may_complete_empty and not method.covariates)
            or (method.covariates and all(cls._is_missing(item) for item in method.covariates))
        ):
            method.covariates = cls._candidate_covariates(ir, candidate, endpoint)
            changed = True
        if changed:
            method.rationale = (
                "The protocol did not specify an analysis. This design-aware proposal uses the "
                "extracted arm structure, schedule, endpoint type, and hierarchy and requires "
                "statistical confirmation."
            )
            method.provenance = Provenance(
                status=EvidenceStatus.INFERRED,
                evidence=list(method.provenance.evidence),
                note=(
                    "Source-specified method fields were retained; missing components were "
                    "completed by design-aware proposals requiring confirmation."
                ),
            )
        return changed

    @staticmethod
    def _repair_inferred_roles(
        ir: SAPIR,
        estimands: dict[str, object],
        endpoints: dict[str, Endpoint],
    ) -> None:
        for method in ir.analysis_methods:
            estimand = estimands.get(method.estimand_id)
            endpoint = endpoints.get(getattr(estimand, "endpoint_id", ""))
            if (
                endpoint is not None
                and endpoint.priority != "primary"
                and method.role == AnalysisRole.PRIMARY
                and method.provenance.status in {EvidenceStatus.INFERRED, EvidenceStatus.MISSING}
            ):
                method.role = AnalysisRole.SUPPORTIVE

    @staticmethod
    def _candidate(ir: SAPIR, endpoint: Endpoint) -> MethodCandidate:
        baseline = has_baseline_measurement(endpoint)
        exposure = has_exposure_denominator(endpoint)
        if is_single_arm(ir):
            if has_repeated_measurements(ir, endpoint):
                candidate = SINGLE_ARM_REPEATED_CANDIDATES[endpoint.endpoint_type]
                if endpoint.endpoint_type == EndpointType.CONTINUOUS and not baseline:
                    return replace(
                        candidate,
                        effect_measure="estimated mean at each visit with two-sided 95% confidence intervals",
                        test_method="two-sided Wald tests of prespecified follow-up time contrasts",
                    )
                if endpoint.endpoint_type == EndpointType.COUNT and not exposure:
                    return replace(
                        candidate,
                        assumptions=tuple(
                            item for item in candidate.assumptions if "exposure offset" not in item
                        ),
                    )
                return candidate
            candidate = SINGLE_ARM_DESCRIPTIVE_CANDIDATES[endpoint.endpoint_type]
            if endpoint.endpoint_type == EndpointType.COUNT and not exposure:
                return replace(
                    candidate,
                    model="single-cohort participant-level count summary",
                    effect_measure="mean count and participant-level count distribution",
                    assumptions=(),
                )
            return candidate
        if has_repeated_measurements(ir, endpoint):
            repeated = MULTI_ARM_REPEATED_CANDIDATES.get(endpoint.endpoint_type)
            if repeated is not None:
                if endpoint.endpoint_type == EndpointType.CONTINUOUS and not baseline:
                    return replace(
                        repeated,
                        model=repeated.model.replace("baseline value, and ", ""),
                    )
                if endpoint.endpoint_type == EndpointType.COUNT and not exposure:
                    return replace(
                        repeated,
                        model=repeated.model.replace(", and exposure offset", ""),
                    )
                return repeated
        if (
            endpoint.priority == "primary"
            and endpoint.endpoint_type == EndpointType.BINARY
            and ir.randomization_plan is not None
            and ir.randomization_plan.stratification_factors
        ):
            return MethodCandidate(
                model=(
                    "Cochran-Mantel-Haenszel analysis stratified by the protocol-stated "
                    "randomization factors for each prespecified treatment contrast"
                ),
                effect_measure=(
                    "stratum-adjusted common odds ratio and arm response proportions "
                    "with two-sided 95% confidence intervals"
                ),
                test_method=(
                    "two-sided stratified Cochran-Mantel-Haenszel test at alpha 0.05 "
                    "for each prespecified contrast; account for multiple contrasts separately"
                ),
                assumptions=("adequate stratum-specific counts", "consistent effect across strata"),
            )
        candidate = MULTI_ARM_CANDIDATES[endpoint.endpoint_type]
        if endpoint.endpoint_type == EndpointType.CONTINUOUS and not baseline:
            return replace(
                candidate,
                model="linear regression with treatment as a fixed effect",
                effect_measure="treatment mean difference with two-sided 95% confidence interval",
            )
        if endpoint.endpoint_type == EndpointType.COUNT and not exposure:
            return replace(
                candidate,
                model="negative binomial regression with treatment as a fixed effect",
            )
        if (
            endpoint.endpoint_type == EndpointType.TIME_TO_EVENT
            and not (ir.randomization_plan and ir.randomization_plan.stratification_factors)
        ):
            return replace(candidate, test_method="two-sided log-rank test at alpha 0.05")
        return candidate

    @staticmethod
    def _default_population(ir: SAPIR) -> str | None:
        preferred = ("full analysis", "intent-to-treat", "itt", "fas", "eligible")
        efficacy = [
            item for item in ir.analysis_populations
            if not AnalysisDesignModule._is_safety_population(item)
        ]
        for population in efficacy:
            value = f"{population.id} {population.name}".lower()
            if any(term in value for term in preferred):
                return population.id
        return efficacy[0].id if efficacy else None

    @staticmethod
    def _is_safety_population(population: AnalysisPopulation) -> bool:
        value = f"{population.id} {population.name}".lower()
        return any(term in value for term in ("safety", "saf", "安全"))

    @staticmethod
    def _is_full_analysis_population(population: AnalysisPopulation) -> bool:
        value = f"{population.id} {population.name}".lower()
        return any(
            term in value
            for term in ("full analysis", "intent-to-treat", "intention-to-treat", "itt", "fas")
        )

    @staticmethod
    def _candidate_covariates(
        ir: SAPIR, candidate: MethodCandidate, endpoint: Endpoint
    ) -> list[str]:
        if "Cochran-Mantel-Haenszel" in candidate.model:
            return list(ir.randomization_plan.stratification_factors) if ir.randomization_plan else []
        covariates = []
        if endpoint.endpoint_type == EndpointType.CONTINUOUS and (
            "ANCOVA" in candidate.model or "baseline value" in candidate.model
        ):
            covariates.append("baseline value of the endpoint")
        if not is_single_arm(ir) and ir.randomization_plan is not None:
            covariates.extend(ir.randomization_plan.stratification_factors)
        if re.search(
            r"\bmulti[ -]?cent(?:er|re)\b|\bmultiple sites\b",
            ir.study.design or "",
            re.IGNORECASE,
        ):
            covariates.append("study site")
        return list(dict.fromkeys(covariates))

    @staticmethod
    def _is_missing(value: str | None) -> bool:
        if not value:
            return True
        normalized = value.strip().lower().rstrip(".;:")
        return normalized in {"待确认", "tbd", "tbc", "unresolved", "unknown", "未说明"} or bool(
            re.match(r"^missing(?:\s*[-:;]|$)", normalized)
        ) or any(
            normalized.startswith(prefix)
            for prefix in (
                "not specified",
                "not stated",
                "not supplied",
                "not provided",
                "not defined",
                "not described",
                "requires confirmation",
                "pending confirmation",
            )
        )
