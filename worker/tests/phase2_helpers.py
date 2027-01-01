"""Deterministic Phase 2 test helpers (fake LLM provider, fact seeding, drafts)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from job_db.models import VerifiedFact
from sqlalchemy.orm import Session

from app.llm.types import (
    LlmProviderResult,
    LlmRequest,
    LlmResponse,
    LlmTier,
)
from app.policy.budget import BudgetDecision, BudgetLevel
from tests.factories import verified_fact

ENTAILMENT_MARKER = "independent truthfulness auditor"


@dataclass
class RecordedCall:
    model: str
    system: str
    prompt: str
    response_schema: dict[str, Any] | None
    temperature: float
    max_output_tokens: int | None


def _ids_from_entailment_prompt(prompt: str) -> list[str]:
    return re.findall(r"Claim id=(\S+)", prompt)


def entailment_response_text(spec: Any, prompt: str) -> str:
    """Build a verdict JSON payload from a dict/callable/str test spec."""
    if callable(spec):
        result = spec(prompt)
        return str(result)
    if isinstance(spec, str):
        return spec
    ids = _ids_from_entailment_prompt(prompt)
    mapping: dict[str, bool] = {}
    if isinstance(spec, dict):
        mapping = {str(key): bool(value) for key, value in spec.items()}
    verdicts = [
        {
            "id": item_id,
            "entailed": mapping.get(item_id, True),
            "reason": "scripted verdict",
        }
        for item_id in ids
    ]
    return json.dumps({"verdicts": verdicts})


class FakeProvider:
    """Deterministic stand-in for GeminiProvider; never touches the network."""

    def __init__(
        self,
        draft_responses: Sequence[Any] | None = None,
        entailment_responses: Sequence[Any] | None = None,
        *,
        default_text: str | None = None,
        prompt_tokens: int = 200,
        completion_tokens: int = 120,
    ) -> None:
        self.draft_responses = list(draft_responses or [])
        self.entailment_responses = list(entailment_responses or [])
        self.default_text = default_text
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.calls: list[RecordedCall] = []
        self._draft_index = 0
        self._entail_index = 0

    def _pop(self, queue: list[Any], index: int) -> Any:
        if index < len(queue):
            return queue[index]
        return None

    def generate(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
    ) -> LlmProviderResult:
        call_index = len(self.calls)
        self.calls.append(
            RecordedCall(
                model=model,
                system=system,
                prompt=prompt,
                response_schema=response_schema,
                temperature=temperature,
                max_output_tokens=max_output_tokens,
            )
        )
        if ENTAILMENT_MARKER in system:
            spec = self._pop(self.entailment_responses, self._entail_index)
            self._entail_index += 1
            if isinstance(spec, BaseException):
                raise spec
            text = entailment_response_text(spec, prompt)
        else:
            spec = self._pop(self.draft_responses, self._draft_index)
            self._draft_index += 1
            if isinstance(spec, BaseException):
                raise spec
            if spec is None:
                if self.default_text is None:
                    raise AssertionError(
                        f"FakeProvider has no scripted draft response for call {call_index}"
                    )
                text = self.default_text
            elif callable(spec):
                text = str(spec(prompt))
            else:
                text = str(spec)
        return LlmProviderResult(
            text=text,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            request_id=f"fake-request-{call_index}",
        )


@dataclass
class StubLlmClient:
    """Standalone entailment stub for unit testing validate_draft (no DB/router)."""

    verdicts_spec: Any = None
    calls: list[LlmRequest] = field(default_factory=list)

    def generate(self, request: LlmRequest) -> LlmResponse:
        self.calls.append(request)
        spec = self.verdicts_spec
        if isinstance(spec, BaseException):
            raise spec
        text = entailment_response_text(spec, request.prompt)
        tier = LlmTier(request.tier)
        return LlmResponse(
            text=text,
            tier=tier,
            model="stub-strong",
            purpose=request.purpose,
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=Decimal("0"),
            request_id="stub-request",
            budget=BudgetDecision(
                level=BudgetLevel.OK,
                llm_call_allowed=True,
                alert_required=False,
                spent_usd=Decimal("0"),
                cap_usd=Decimal("2"),
                ratio=Decimal("0"),
                reason="stub",
            ),
        )


def build_draft_payload(
    bullets: Sequence[tuple[str, Sequence[str | int]]],
    cover_text: str,
    cover_fact_ids: Sequence[str | int],
) -> str:
    return json.dumps(
        {
            "bullets": [
                {"text": text, "fact_ids": [str(fact_id) for fact_id in fact_ids]}
                for text, fact_ids in bullets
            ],
            "cover_letter": {
                "text": cover_text,
                "fact_ids": [str(fact_id) for fact_id in cover_fact_ids],
            },
        }
    )


def seed_facts(session: Session) -> dict[str, VerifiedFact]:
    """Seed deterministic candidate facts (verified, roadmap, unverified)."""
    rows = [
        verified_fact(
            kind="proven_skill",
            name="ROS 2",
            statement="Built ROS 2 navigation nodes for a differential-drive robot.",
            evidence_quote=(
                "Developed ROS 2 Nav2 navigation stack for an autonomous robot, 3,000 lines of C++."
            ),
            source_ref="github.com/Dinesh5300/robot-nav",
            status="verified",
        ),
        verified_fact(
            kind="proven_skill",
            name="Embedded C",
            statement="Wrote embedded C firmware for an STM32 robot controller.",
            evidence_quote=(
                "Wrote embedded C firmware for an STM32 robot controller using CAN and I2C."
            ),
            source_ref="github.com/Dinesh5300/stm32-firmware",
            status="verified",
        ),
        verified_fact(
            kind="proven_skill",
            name="FreeRTOS",
            statement="Used FreeRTOS on an STM32 microcontroller.",
            evidence_quote="Used FreeRTOS task scheduling on an STM32 microcontroller.",
            source_ref="github.com/Dinesh5300/embedded-rtos",
            status="verified",
        ),
        verified_fact(
            kind="roadmap_skill",
            name="Rust",
            statement="Planning to learn Rust for embedded firmware.",
            evidence_quote="Planned to learn Rust for embedded firmware in progress.",
            source_ref="roadmap/notes.md",
            status="verified",
        ),
        verified_fact(
            kind="proven_skill",
            name="Python",
            statement="Unverified Python scripting.",
            evidence_quote="Wrote Python scripts for data parsing.",
            source_ref="local/notes.txt",
            status="unverified",
        ),
        verified_fact(
            kind="education",
            name="B.E. EEE",
            statement=(
                "B.E. Electrical and Electronics Engineering, Excel Engineering College, "
                "expected 2027."
            ),
            evidence_quote=(
                "Bachelor of Engineering in Electrical and Electronics Engineering, "
                "Excel Engineering College. Expected graduation: 2027."
            ),
            source_ref="resume/education.pdf",
            status="verified",
        ),
    ]
    session.add_all(rows)
    session.flush()
    return {
        "ros": rows[0],
        "fw": rows[1],
        "freertos": rows[2],
        "roadmap": rows[3],
        "unverified": rows[4],
        "education": rows[5],
    }


def valid_cover_text(
    *,
    company: str = "Acme Robotics",
    role_title: str = "Robotics Software Intern",
) -> str:
    return (
        f"I am excited to apply for the {role_title} role at {company}. "
        "I built the ROS 2 Nav2 navigation stack for an autonomous robot using "
        "3,000 lines of C++, and I wrote embedded C firmware for an STM32 robot "
        "controller using CAN and I2C. I am eager to bring this hands-on robotics "
        "and embedded systems experience to your team."
    )


def valid_draft_payload(
    facts: dict[str, VerifiedFact],
    *,
    company: str = "Acme Robotics",
    role_title: str = "Robotics Software Intern",
) -> str:
    ros_id = str(facts["ros"].id)
    fw_id = str(facts["fw"].id)
    bullets = [
        (
            "Built the ROS 2 Nav2 navigation stack for an autonomous robot using "
            "3,000 lines of C++.",
            [ros_id],
        ),
        (
            "Wrote embedded C firmware for an STM32 robot controller using CAN and I2C.",
            [fw_id],
        ),
    ]
    cover = valid_cover_text(company=company, role_title=role_title)
    return build_draft_payload(bullets, cover, [ros_id, fw_id])


def callable_text(func: Callable[[str], str]) -> Callable[[str], str]:
    return func
