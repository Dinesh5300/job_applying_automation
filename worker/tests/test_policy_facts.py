"""Fact gate (evidence, roadmap, numeric, entailment) and keyword policy tests."""

from __future__ import annotations

from app.policy import (
    BulletClaim,
    FactEvidence,
    FactKind,
    FactReasonCode,
    FactStatus,
    evaluate_bullet_grounding,
    evaluate_keywords,
)
from tests.factories import fact_evidence

FACTS = {"1": fact_evidence()}


def test_valid_grounded_bullet_passes() -> None:
    bullet = BulletClaim(
        text="Built ROS 2 Nav2 navigation stack for an autonomous robot with 3,000 lines.",
        cited_fact_ids=("1",),
    )
    decision = evaluate_bullet_grounding(bullet, FACTS, entailment_passed=True)
    assert decision.allowed is True
    assert decision.reasons == ()
    assert decision.numbers_in_bullet == ("2", "3000")
    assert decision.numbers_missing == ()


def test_bullet_without_citation_is_refused() -> None:
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Built robots.", cited_fact_ids=()), FACTS, entailment_passed=True
    )
    assert decision.allowed is False
    assert FactReasonCode.NO_FACT_CITED in decision.reasons


def test_unknown_fact_id_is_refused() -> None:
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Built ROS 2 nodes.", cited_fact_ids=("999",)),
        FACTS,
        entailment_passed=True,
    )
    assert decision.allowed is False
    assert FactReasonCode.UNKNOWN_FACT in decision.reasons


def test_unverified_and_rejected_facts_are_refused() -> None:
    facts = {
        "1": fact_evidence(fact_id="1", status=FactStatus.UNVERIFIED),
        "2": fact_evidence(fact_id="2", status=FactStatus.REJECTED),
    }
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Built ROS 2 nodes.", cited_fact_ids=("1", "2")),
        facts,
        entailment_passed=True,
    )
    assert decision.allowed is False
    assert FactReasonCode.FACT_NOT_VERIFIED in decision.reasons


def test_missing_evidence_or_source_is_refused() -> None:
    facts = {
        "1": FactEvidence(
            fact_id="1",
            kind=FactKind.PROVEN_SKILL,
            status=FactStatus.VERIFIED,
            evidence_quote="   ",
            source_ref="github.com/Dinesh5300/robot-nav",
        ),
        "2": FactEvidence(
            fact_id="2",
            kind=FactKind.PROVEN_SKILL,
            status=FactStatus.VERIFIED,
            evidence_quote="Built ROS 2 nodes",
            source_ref=" ",
        ),
    }
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Built ROS 2 nodes.", cited_fact_ids=("1", "2")),
        facts,
        entailment_passed=True,
    )
    assert decision.allowed is False
    assert FactReasonCode.EVIDENCE_MISSING in decision.reasons


def test_roadmap_fact_cannot_appear_as_proven_bullet() -> None:
    roadmap = fact_evidence(
        fact_id="7",
        kind=FactKind.ROADMAP_SKILL,
        name="Production STM32",
        statement="Learning STM32 in progress",
        evidence_quote="Planned learning path for STM32",
    )
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Learning STM32 in progress.", cited_fact_ids=("7",)),
        {"7": roadmap},
        entailment_passed=True,
    )
    assert decision.allowed is False
    assert FactReasonCode.ROADMAP_FACT_AS_PROVEN in decision.reasons


def test_number_not_in_evidence_is_refused() -> None:
    decision = evaluate_bullet_grounding(
        BulletClaim(
            text="Built ROS 2 Nav2 stack and improved latency by 45%.",
            cited_fact_ids=("1",),
        ),
        FACTS,
        entailment_passed=True,
    )
    assert decision.allowed is False
    assert decision.reasons == (FactReasonCode.NUMBER_NOT_IN_EVIDENCE,)
    assert decision.numbers_missing == ("45",)


def test_number_normalization_handles_commas_and_decimals() -> None:
    fact = fact_evidence(
        fact_id="3",
        evidence_quote="Measured output 3000 samples at 3.5 V using I2C and STM32.",
    )
    bullet = BulletClaim(
        text="Sampled 3,000 points at 3.50 V on STM32 over I2C.",
        cited_fact_ids=("3",),
    )
    decision = evaluate_bullet_grounding(bullet, {"3": fact}, entailment_passed=True)
    assert decision.allowed is True
    assert decision.numbers_in_bullet == ("3000", "3.5", "32", "2")


def test_failed_entailment_is_refused() -> None:
    decision = evaluate_bullet_grounding(
        BulletClaim(text="Built ROS 2 nodes.", cited_fact_ids=("1",)),
        FACTS,
        entailment_passed=False,
    )
    assert decision.allowed is False
    assert decision.reasons == (FactReasonCode.ENTAILMENT_FAILED,)


def test_empty_bullet_is_refused() -> None:
    decision = evaluate_bullet_grounding(
        BulletClaim(text="   ", cited_fact_ids=("1",)), FACTS, entailment_passed=True
    )
    assert decision.allowed is False
    assert FactReasonCode.EVIDENCE_MISSING in decision.reasons


def test_keyword_policy_splits_matched_missing_cannot_claim() -> None:
    report = evaluate_keywords(
        required_keywords=["ROS 2", "Nav2", "Kubernetes"],
        generated_text="Built a ROS 2 navigation stack with Nav2.",
        facts=[fact_evidence()],
        max_density_pct=50.0,
    )
    assert report.matched == ("ROS 2", "Nav2")
    assert report.missing == ()
    assert report.cannot_claim == ("Kubernetes",)
    assert report.allowed is False


def test_keyword_missing_only_does_not_block_but_is_reported() -> None:
    fact = fact_evidence(
        evidence_quote=(
            "Built ROS 2 Nav2 navigation stack and SLAM mapping for an autonomous robot."
        ),
    )
    report = evaluate_keywords(
        required_keywords=["ROS 2", "Nav2", "SLAM"],
        generated_text="Built a ROS 2 navigation stack.",
        facts=[fact],
        max_density_pct=50.0,
    )
    assert report.matched == ("ROS 2",)
    assert report.missing == ("Nav2", "SLAM")
    assert report.cannot_claim == ()
    assert report.allowed is True


def test_keyword_backed_only_by_roadmap_or_unverified_fact_is_cannot_claim() -> None:
    roadmap = fact_evidence(
        fact_id="9",
        kind=FactKind.ROADMAP_SKILL,
        name="STM32",
        statement="Planning to learn STM32",
        evidence_quote="Roadmap: STM32",
    )
    unverified = fact_evidence(fact_id="10", status=FactStatus.UNVERIFIED, evidence_quote="ESP32")
    report = evaluate_keywords(
        required_keywords=["STM32", "ESP32"],
        generated_text="Built STM32 firmware and ESP32 prototypes.",
        facts=[roadmap, unverified],
    )
    assert report.matched == ()
    assert report.cannot_claim == ("STM32", "ESP32")
    assert report.allowed is False


def test_keyword_stuffing_is_detected() -> None:
    report = evaluate_keywords(
        required_keywords=["ROS 2"],
        generated_text="ROS 2 ROS 2 ROS 2 ROS 2 ROS 2 ROS 2 ROS 2 ROS 2 robotics work.",
        facts=[fact_evidence()],
        max_density_pct=3.0,
    )
    assert report.stuffing_detected is True
    assert report.allowed is False
    assert report.density_pct > 3.0


def test_keyword_density_and_dedup_arguments() -> None:
    report = evaluate_keywords(
        required_keywords=["ROS 2", "ros 2", "ROS   2"],
        generated_text="Built ROS 2 robots with ROS 2 tools.",
        facts=[fact_evidence()],
        max_density_pct=50.0,
    )
    assert report.matched == ("ROS 2",)
    assert report.allowed is True
    assert report.density_pct == 25.0


def test_keyword_function_rejects_bad_density_cap() -> None:
    import pytest

    with pytest.raises(ValueError):
        evaluate_keywords(["ROS 2"], "ROS 2", [fact_evidence()], max_density_pct=0)
