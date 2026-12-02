"""명시적인 시나리오만 실행하는 개발·테스트 대역입니다. 자동 생성·재시도는 없습니다."""

import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from personal_learning_app.learning_llm import (
    GenerationResult,
    GradingResult,
    LearningLlmError,
    QuizGenerationRequest,
    SubjectiveGradingRequest,
    TokenUsage,
    validate_generation_output,
    validate_grading_output,
)


@dataclass(frozen=True)
class ScriptedStep:
    request_id: UUID
    purpose: Literal["QUIZ_GENERATION", "SUBJECTIVE_GRADING"]
    response: bytes | None = None
    error: LearningLlmError | None = None
    usage: TokenUsage | None = None
    release: asyncio.Event | None = None

    def __post_init__(self):
        if (
            not isinstance(self.request_id, UUID)
            or self.purpose not in {"QUIZ_GENERATION", "SUBJECTIVE_GRADING"}
            or (self.response is None) == (self.error is None)
        ):
            raise ValueError("Explicit response or error required")
        if self.response is not None and not isinstance(self.response, bytes):
            raise ValueError("Scripted response must be bytes")
        if self.error is not None and not isinstance(self.error, LearningLlmError):
            raise ValueError("Normalized LLM error required")
        if self.usage is not None and not isinstance(self.usage, TokenUsage):
            raise ValueError("Validated token usage required")
        if self.release is not None and not isinstance(self.release, asyncio.Event):
            raise ValueError("Explicit asyncio event required")


class ScriptedLearningLlmClient:
    def __init__(self, steps: Iterable[ScriptedStep]):
        self._steps = deque(steps)
        self._calls: list[tuple[str, UUID]] = []

    @property
    def calls(self) -> tuple[tuple[str, UUID], ...]:
        return tuple(self._calls)

    async def _step(
        self, request: QuizGenerationRequest | SubjectiveGradingRequest
    ) -> ScriptedStep:
        if not self._steps:
            raise LearningLlmError("SCRIPT_EXHAUSTED")
        step = self._steps[0]
        if step.request_id != request.request_id or step.purpose != request.purpose:
            raise LearningLlmError("UNEXPECTED_REQUEST")
        self._steps.popleft()
        self._calls.append((request.purpose, request.request_id))
        if step.release is not None:
            await step.release.wait()
        if step.error is not None:
            raise step.error
        return step

    async def generate_quiz(self, request: QuizGenerationRequest) -> GenerationResult:
        step = await self._step(request)
        return validate_generation_output(request, step.response, usage=step.usage)

    async def grade_subjective(self, request: SubjectiveGradingRequest) -> GradingResult:
        step = await self._step(request)
        return validate_grading_output(request, step.response, usage=step.usage)
