from __future__ import annotations

from sapgen.domain.models import (
    AnalysisMethodSpec,
    AnalysisPopulation,
    Endpoint,
    EndpointType,
    Estimand,
    EvidenceRef,
    EvidenceStatus,
    MissingDataPlan,
    MissingnessMechanism,
    Provenance,
    RandomizationPlan,
)
from sapgen.domain.rules import RuleEngine
from sapgen.modules import (
    AnalysisDesignModule,
    ComplexDataModule,
    DerivationSupportModule,
    EstimandDecisionModule,
    MethodSpecificationModule,
    MultiplicityModule,
    RobustnessDecisionModule,
    SafetyAnalysisModule,
    SafetySpecificationModule,
    SamplePopulationSpecificationModule,
    TFLGenerationModule,
    TFLSpecificationModule,
)


def test_specialized_modules_enrich_shared_ir(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    for module in (
        AnalysisDesignModule(),
        ComplexDataModule(),
        MultiplicityModule(),
        SafetyAnalysisModule(),
        TFLGenerationModule(),
    ):
        module.enrich(ir)

    assert any(item.role.value == "primary" for item in ir.analysis_methods)
    assert ir.intercurrent_events
    assert ir.missing_data
    assert ir.safety is not None
    assert ir.tfl_specs
    clarification_ids = {item.id for item in ir.clarifications}
    assert "confirm-analysis-EST-PRIMARY" in clarification_ids
    assert any(item.startswith("confirm-ice-EST-PRIMARY-") for item in clarification_ids)
    assert "confirm-missing-EST-PRIMARY-general" in clarification_ids
    assert "confirm-safety-contract" in clarification_ids
    assert "confirm-multiplicity-policy" in clarification_ids


def test_rules_detect_unresolved_high_risk_fields(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    AnalysisDesignModule().enrich(ir)
    ComplexDataModule().enrich(ir)
    MultiplicityModule().enrich(ir)
    SafetyAnalysisModule().enrich(ir)
    TFLGenerationModule().enrich(ir)
    report = RuleEngine().validate(ir)
    codes = {item.code for item in report.issues}

    assert "ICE-PLAN-MISSING" not in codes
    assert "MISS-PLAN-MISSING" not in codes
    assert "SAFETY-MISSING" not in codes
    assert "MULTIPLICITY-MISSING" not in codes
    assert "TFL-MISSING" not in codes
    assert not report.has_errors


def test_single_arm_repeated_design_adds_labelled_executable_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.study.design = "Single-arm pre-post study with baseline, Week 2, and Month 3 assessments"
    ir.study.treatment_arms = []
    ir.study.randomization = "Not described - the protocol contains no randomization statement"
    ir.endpoints[0].timepoint = "Baseline, Week 2 and Month 3"
    ir.endpoints[0].priority = "exploratory"
    ir.estimands[0].treatment_condition = "One workshop; no comparator arm"
    ir.endpoints.append(
        Endpoint(
            id="EP-SECONDARY",
            name="Secondary score",
            endpoint_type=EndpointType.CONTINUOUS,
            definition="Secondary score at baseline, Week 2 and Month 3",
            timepoint="Baseline, Week 2 and Month 3",
            priority="secondary",
        )
    )
    ir.estimands.append(
        Estimand(
            id="EST-SECONDARY",
            objective="Describe secondary score change",
            population="Full Analysis Set",
            variable="Secondary score",
            treatment_condition="One workshop; no comparator arm",
            population_summary="Mean change from baseline",
            endpoint_id="EP-SECONDARY",
        )
    )

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods
    assert ir.endpoints[0].priority == "primary"
    assert ir.endpoints[1].priority == "secondary"
    assert any(item.id == "confirm-endpoint-hierarchy-proposal" for item in ir.clarifications)
    assert ir.analysis_methods[0].provenance.status.value == "inferred"
    assert "mixed-effects" in ir.analysis_methods[0].model


def test_single_arm_single_visit_uses_descriptive_method(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.study.design = "Single-arm study"
    ir.study.treatment_arms = ["A"]
    ir.study.randomization = "No randomization"
    ir.endpoints[0].timepoint = "Week 4"
    AnalysisDesignModule().enrich(ir)

    assert "single-cohort" in ir.analysis_methods[0].model
    assert "no between-group" in ir.analysis_methods[0].test_method


def test_multi_arm_repeated_binary_outcome_uses_longitudinal_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Baseline, Week 2, Week 8, and Week 24"
    ir.analysis_methods = []
    ir.randomization_plan = RandomizationPlan(
        stratification_factors=["baseline disease severity"]
    )

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "logistic generalized linear mixed model" in method.model
    assert "treatment-by-visit" in method.model
    assert "baseline disease severity" in method.covariates
    assert method.provenance.status.value == "inferred"


def test_inferred_independent_logistic_is_repaired_for_repeated_binary(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = (
        "Each scheduled follow-up; verified at 8, 10, 16 and 24 weeks"
    )
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-REPEATED", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=EndpointType.BINARY,
        analysis_population_id=ir.analysis_populations[0].id,
        model="logistic regression with treatment as a fixed effect",
        effect_measure="odds ratio", test_method="two-sided Wald test",
        covariates=["protocol-stated baseline risk factor"],
        provenance=Provenance(
            status=EvidenceStatus.INFERRED,
            evidence=[EvidenceRef(
                source_id="protocol", document_name="protocol.txt", locator="block 1",
                quote="The outcome is assessed at each scheduled follow-up.",
            )],
        ),
    )]

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "logistic generalized linear mixed model" in method.model
    assert "treatment-by-visit" in method.model
    assert "protocol-stated baseline risk factor" in method.covariates
    assert method.provenance.status == EvidenceStatus.INFERRED


def test_stratified_binary_primary_uses_stratified_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Week 4"
    ir.randomization_plan = RandomizationPlan(
        stratification_factors=["baseline disease severity"]
    )
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-STRATIFIED", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=EndpointType.BINARY,
        analysis_population_id=ir.analysis_populations[0].id,
        model="logistic regression with treatment as a fixed effect",
        effect_measure="odds ratio", test_method="two-sided Wald test",
        provenance=Provenance(status=EvidenceStatus.INFERRED),
    )]

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "Cochran-Mantel-Haenszel" in method.model
    assert method.covariates == ["baseline disease severity"]
    assert "Cochran-Mantel-Haenszel" in method.test_method
    assert method.provenance.status == EvidenceStatus.INFERRED


def test_source_named_method_is_not_replaced_by_design_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Each follow-up at Weeks 8, 10, and 16"
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-SOURCED", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=EndpointType.BINARY,
        analysis_population_id=ir.analysis_populations[0].id,
        model="logistic regression with treatment as a fixed effect",
        effect_measure="odds ratio", test_method="two-sided Wald test",
        provenance=Provenance(
            status=EvidenceStatus.INFERRED,
            evidence=[EvidenceRef(
                source_id="protocol", document_name="protocol.txt", locator="block 2",
                quote="The primary endpoint will use logistic regression.",
            )],
        ),
    )]

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods[0].model == "logistic regression with treatment as a fixed effect"


def test_source_named_cmh_with_damaged_dash_is_preserved(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Week 8"
    ir.randomization_plan = RandomizationPlan(stratification_factors=["study site"])
    source_model = "Cochran-Mantel�CHaenszel test stratified by site"
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-CMH", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=EndpointType.BINARY,
        analysis_population_id=ir.analysis_populations[0].id,
        model=source_model, effect_measure="response proportion difference",
        test_method="two-sided test",
        provenance=Provenance(
            status=EvidenceStatus.INFERRED,
            evidence=[EvidenceRef(
                source_id="protocol", document_name="protocol.txt", locator="block 3",
                quote="The primary endpoint will use a Cochran-Mantel�CHaenszel test.",
            )],
        ),
    )]

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods[0].model == source_model


def test_multi_arm_single_visit_keeps_single_timepoint_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Week 4"
    ir.analysis_methods = []

    AnalysisDesignModule().enrich(ir)

    assert "logistic regression" in ir.analysis_methods[0].model
    assert "mixed model" not in ir.analysis_methods[0].model


def test_week_and_day_alias_is_one_primary_visit(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.endpoint_type = EndpointType.BINARY
    endpoint.name = "Response at Week 4"
    endpoint.definition = "Response at Week 4; the scale is measured at each visit"
    endpoint.timepoint = "Week 4 (Day 29)"
    endpoint.derivation = "Response at Week 4"

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods[0].model == "logistic regression with treatment as a fixed effect"


def test_change_from_baseline_is_not_a_longitudinal_endpoint(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.name = "Change in symptom score from baseline to 6 months"
    endpoint.definition = "Change in symptom score from baseline to 6 months"
    endpoint.timepoint = "Baseline to 6 months"
    endpoint.derivation = "Month 6 value minus baseline value"

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods[0].model.startswith("ANCOVA")


def test_procedure_time_without_baseline_does_not_propose_ancova(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.study.design = "Prospective multicenter randomized trial"
    endpoint = ir.endpoints[0]
    endpoint.name = "Total procedure time"
    endpoint.definition = "Time from procedure start to completion"
    endpoint.timepoint = "During the procedure"
    endpoint.derivation = "Procedure time plus preparation time"

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert method.model == "linear regression with treatment as a fixed effect"
    assert "baseline value of the endpoint" not in method.covariates
    assert "study site" in method.covariates


def test_missing_fas_and_estimand_summary_receive_labelled_proposals(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.study.randomization = "Randomized: yes, using sealed envelopes"
    ir.endpoints[0].definition = "Total procedure time"
    ir.endpoints[0].timepoint = "During the procedure"
    ir.estimands[0].population_summary = "MISSING - no summary measure stated"
    ir.estimands[0].provenance = Provenance(status=EvidenceStatus.MISSING)
    ir.analysis_populations = [AnalysisPopulation(
        id="FAS", name="Full Analysis Set",
        definition="Not defined in the supplied materials",
        provenance=Provenance(status=EvidenceStatus.MISSING),
    )]

    AnalysisDesignModule().enrich(ir)

    population = ir.analysis_populations[0]
    assert "All randomized participants" in population.definition
    assert "Missing outcomes remain in the denominator" in population.definition
    assert population.denominator_rule == "All randomized participants by assigned group."
    assert population.provenance.status == EvidenceStatus.INFERRED
    assert ir.analysis_methods[0].analysis_population_id == "FAS"
    assert "mean difference" in ir.estimands[0].population_summary
    assert ir.estimands[0].provenance.status == EvidenceStatus.INFERRED
    assert {"confirm-population-FAS", "confirm-estimand-summary-EST-PRIMARY"}.issubset(
        {item.id for item in ir.clarifications}
    )


def test_confirmed_population_and_estimand_summary_are_preserved(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.analysis_populations[0].provenance = Provenance(status=EvidenceStatus.USER_CONFIRMED)
    ir.estimands[0].population_summary = "Protocol-specific median contrast"
    ir.estimands[0].provenance = Provenance(status=EvidenceStatus.USER_CONFIRMED)
    before_population = ir.analysis_populations[0].model_copy(deep=True)

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_populations[0] == before_population
    assert ir.estimands[0].population_summary == "Protocol-specific median contrast"
    assert ir.estimands[0].provenance.status == EvidenceStatus.USER_CONFIRMED


def test_confirmed_estimand_with_missing_summary_becomes_labelled_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.estimands[0].population_summary = "Not specified in the supplied materials"
    ir.estimands[0].provenance = Provenance(status=EvidenceStatus.CONFIRMED)

    AnalysisDesignModule().enrich(ir)

    assert "mean difference" in ir.estimands[0].population_summary
    assert ir.estimands[0].provenance.status == EvidenceStatus.INFERRED
    assert "proposal requiring confirmation" in ir.estimands[0].provenance.note


def test_intensive_longitudinal_endpoint_uses_repeated_model_without_baseline(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.definition = "Daily symptom score collected by ecological momentary assessment"
    endpoint.timepoint = "Random prompts during the three-week intervention"
    endpoint.derivation = None

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "repeated measures" in method.model
    assert "baseline value" not in method.model
    assert method.covariates == []


def test_count_per_procedure_has_no_exposure_offset(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.endpoint_type = EndpointType.COUNT
    endpoint.name = "Number of attempts"
    endpoint.definition = "Count of attempts to complete the procedure"
    endpoint.timepoint = "During the procedure"
    endpoint.derivation = None

    AnalysisDesignModule().enrich(ir)

    assert "offset" not in ir.analysis_methods[0].model


def test_single_arm_count_without_exposure_is_a_count_summary(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.study.design = "Single-arm study"
    ir.study.treatment_arms = ["A"]
    ir.study.randomization = "No randomization"
    endpoint = ir.endpoints[0]
    endpoint.endpoint_type = EndpointType.COUNT
    endpoint.name = "Number of events"
    endpoint.definition = "Count of events per participant"
    endpoint.timepoint = "Final visit"
    endpoint.derivation = None

    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "exposure" not in method.effect_measure
    assert "count distribution" in method.effect_measure


def test_missing_data_proposal_matches_single_visit_method(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.definition = "Time from procedure start to completion"
    endpoint.timepoint = "During the procedure"
    endpoint.derivation = None
    AnalysisDesignModule().enrich(ir)

    ComplexDataModule().enrich(ir)

    assert "longitudinal" not in ir.missing_data[0].primary_method
    assert "single-timepoint" in ir.missing_data[0].primary_method
    assert "baseline" not in ir.missing_data[0].primary_method


def test_stratified_binary_response_missing_plan_matches_primary_test(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    endpoint = ir.endpoints[0]
    endpoint.name = "Week 4 responder"
    endpoint.definition = "Response at Week 4"
    endpoint.endpoint_type = EndpointType.BINARY
    endpoint.timepoint = "Week 4"
    ir.randomization_plan = RandomizationPlan(
        stratification_factors=["baseline disease severity"]
    )
    ir.analysis_methods = []

    AnalysisDesignModule().enrich(ir)
    ComplexDataModule().enrich(ir)

    primary = next(item for item in ir.analysis_methods if item.role.value == "primary")
    sensitivity = next(item for item in ir.analysis_methods if item.role.value == "sensitivity")
    plan = ir.missing_data[0]
    assert "Cochran-Mantel-Haenszel" in primary.model
    assert "non-response" in plan.primary_method
    assert plan.mechanism == MissingnessMechanism.UNRESOLVED
    assert primary.missing_data_strategy == plan.primary_method
    assert sensitivity.model == primary.model
    assert "arm-specific assignments" in sensitivity.missing_data_strategy
    death = next(item for item in ir.intercurrent_events if "death" in item.event)
    assert death.strategy.value == "composite"
    assert "non-response" in death.operational_rule


def test_source_missing_rule_survives_unresolved_mechanism(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints[0].name = "Week 4 responder"
    ir.endpoints[0].endpoint_type = EndpointType.BINARY
    ir.endpoints[0].timepoint = "Week 4"
    ir.randomization_plan = RandomizationPlan(stratification_factors=["severity"])
    ir.missing_data = [MissingDataPlan(
        id="MD-SOURCE", estimand_id=ir.estimands[0].id, reason="Missed visit",
        mechanism=MissingnessMechanism.UNRESOLVED,
        primary_method="Protocol specifies observed-case analysis",
        provenance=Provenance(status=EvidenceStatus.CONFIRMED),
    )]
    AnalysisDesignModule().enrich(ir)

    ComplexDataModule().enrich(ir)

    assert ir.missing_data[0].primary_method == "Protocol specifies observed-case analysis"
    assert ir.missing_data[0].provenance.status == EvidenceStatus.CONFIRMED


def test_confirmed_missing_data_plan_is_preserved(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.missing_data = [MissingDataPlan(
        id="MD-1", estimand_id=ir.estimands[0].id, reason="Missed assessment",
        mechanism=MissingnessMechanism.MNAR,
        primary_method="Protocol-specified MNAR analysis",
        provenance=Provenance(status=EvidenceStatus.USER_CONFIRMED),
    )]
    AnalysisDesignModule().enrich(ir)

    ComplexDataModule().enrich(ir)

    plan = ir.missing_data[0]
    assert plan.primary_method == "Protocol-specified MNAR analysis"
    assert plan.sensitivity_method is None
    assert plan.provenance.status == EvidenceStatus.USER_CONFIRMED
    assert not any(method.role.value == "sensitivity" for method in ir.analysis_methods)


def test_secondary_endpoint_gets_supportive_proposed_analysis(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.endpoints.append(
        Endpoint(
            id="EP-SECONDARY", name="Secondary response", endpoint_type=EndpointType.BINARY,
            definition="Response at Week 4", timepoint="Week 4", priority="secondary",
        )
    )
    AnalysisDesignModule().enrich(ir)

    supportive = next(
        item for item in ir.analysis_methods if item.role.value == "supportive"
    )
    assert "secondary hypothesis test" in supportive.test_method
    assert supportive.provenance.status.value == "inferred"


def test_primary_placeholder_method_is_completed_as_proposal(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-1", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=ir.endpoints[0].endpoint_type,
        analysis_population_id=ir.analysis_populations[0].id,
        model="Not specified in the supplied materials",
        effect_measure="Not provided in the source",
        test_method="Requires confirmation",
    )]
    AnalysisDesignModule().enrich(ir)

    method = ir.analysis_methods[0]
    assert "not specified" not in method.model.lower()
    assert "not provided" not in method.effect_measure.lower()
    assert "requires confirmation" not in method.test_method.lower()
    assert method.provenance.status.value == "inferred"


def test_confirmed_method_does_not_gain_unconfirmed_covariates(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    ir.randomization_plan = RandomizationPlan(
        stratification_factors=["baseline disease severity"]
    )
    ir.analysis_methods = [AnalysisMethodSpec(
        id="AM-1", estimand_id=ir.estimands[0].id, role="primary",
        endpoint_type=ir.endpoints[0].endpoint_type,
        analysis_population_id=ir.analysis_populations[0].id,
        model="protocol-specified analysis", effect_measure="mean difference",
        test_method="two-sided test", covariates=[],
        provenance=Provenance(status=EvidenceStatus.USER_CONFIRMED),
    )]

    AnalysisDesignModule().enrich(ir)

    assert ir.analysis_methods[0].covariates == []
    assert ir.analysis_methods[0].provenance.status == EvidenceStatus.USER_CONFIRMED


def test_quality_support_targets_native_gaps_without_inventing_decisions(demo_ir) -> None:
    ir = demo_ir.model_copy(deep=True)
    for module in (
        EstimandDecisionModule(),
        SamplePopulationSpecificationModule(),
        MethodSpecificationModule(),
        RobustnessDecisionModule(),
        SafetySpecificationModule(),
        DerivationSupportModule(),
        TFLSpecificationModule(),
    ):
        module.enrich(ir)

    domains = {item.domain for item in ir.decision_support}
    assert {
        "estimand",
        "sample_size",
        "population",
        "method",
        "intercurrent_event",
        "missing_data",
        "sensitivity",
        "safety",
    }.issubset(domains)
    assert ir.analysis_methods == []
    assert ir.safety is None
    assert len(ir.derivation_rules) == 1
    assert len(ir.tfl_specs) == 1
    shell = ir.tfl_specs[0]
    assert shell.population_id == "FAS"
    assert "p-value" not in shell.statistics
    assert shell.provenance.status.value == "inferred"
