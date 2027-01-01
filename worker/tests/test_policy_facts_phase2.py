"""Unit tests for Phase 2 policy additions: readability + contact grounding."""

from __future__ import annotations

import pytest

from app.policy.engine import PolicyEngine
from app.policy.facts import (
    evaluate_contact_grounding,
    evaluate_readability,
)


def test_readability_allows_concise_grounded_bullets() -> None:
    report = evaluate_readability(
        [
            "Built ROS 2 navigation nodes for autonomous robots.",
            "Wrote embedded C firmware for a robot controller.",
        ]
    )
    assert report.allowed is True
    assert report.overlong_bullets == ()
    assert report.word_count > 0
    assert report.sentence_count == 2
    assert report.flesch_reading_ease >= report.min_flesch


def test_readability_flags_overlong_bullet() -> None:
    long_bullet = "Built " + "very " * 41 + "ROS 2 robots."
    report = evaluate_readability([long_bullet])
    assert report.allowed is False
    assert 0 in report.overlong_bullets
    assert report.word_count > report.max_words_per_bullet


def test_readability_flags_dense_polysyllabic_prose() -> None:
    dense = (
        "Implementing comprehensive autonomous navigation methodologies necessitates "
        "substantial interdisciplinary experimentation and continuous verification."
    )
    report = evaluate_readability([dense])
    assert report.flesch_reading_ease < report.min_flesch
    assert report.allowed is False


def test_readability_rejects_empty_and_invalid_parameters() -> None:
    empty = evaluate_readability(["   ", ""])
    assert empty.allowed is False
    assert empty.word_count == 0
    with pytest.raises(ValueError):
        evaluate_readability(["ok"], max_words_per_bullet=0)
    with pytest.raises(ValueError):
        evaluate_readability(["ok"], min_flesch=-1)


def test_policy_engine_exposes_readability_and_contact_grounding() -> None:
    engine = PolicyEngine()
    readability = engine.evaluate_readability(["Built robot navigation nodes in C++."])
    assert readability.allowed is True
    decision = engine.evaluate_contact_grounding(
        "Email dinesh143code@gmail.com or visit https://github.com/Dinesh5300",
        ["dinesh143code@gmail.com", "https://github.com/Dinesh5300"],
    )
    assert decision.allowed is True


def test_contact_grounding_allows_known_contacts_and_source_refs() -> None:
    allowed = [
        "Dinesh Athiyannan",
        "dinesh143code@gmail.com",
        "https://github.com/Dinesh5300",
        "https://www.linkedin.com/in/dinesh-a-dev",
        "github.com/Dinesh5300/robot-nav",
        "+91 98765 43210",
    ]
    text = (
        "Contact me at dinesh143code@gmail.com or +91 98765 43210. "
        "Portfolio: https://github.com/Dinesh5300 and "
        "https://github.com/Dinesh5300/robot-nav ."
    )
    decision = evaluate_contact_grounding(text, allowed)
    assert decision.allowed is True
    assert decision.unexpected_emails == ()
    assert decision.unexpected_phones == ()
    assert decision.unexpected_urls == ()


def test_contact_grounding_rejects_invented_email_phone_and_link() -> None:
    decision = evaluate_contact_grounding(
        "Reach me at fake.person@example.com, +91 90000 00000, or https://evil.example/apply.",
        ["dinesh143code@gmail.com", "https://github.com/Dinesh5300"],
    )
    assert decision.allowed is False
    assert decision.unexpected_emails == ("fake.person@example.com",)
    assert len(decision.unexpected_phones) == 1
    assert decision.unexpected_urls == ("https://evil.example/apply",)
