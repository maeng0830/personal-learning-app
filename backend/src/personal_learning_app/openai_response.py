"""응답 원문을 남기지 않고 시도별 과금 정보와 학습 결과를 분리합니다."""

import math
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from personal_learning_app.json_input import (
    JsonInputError,
    parse_json_object,
    validate_json_strings,
)
from personal_learning_app.learning_llm import (
    FailureCode,
    GenerationResult,
    GradingResult,
    LearningLlmError,
    LlmModel,
    QuizGenerationRequest,
    TokenUsage,
    validate_generation_output,
    validate_grading_output,
)
from personal_learning_app.openai_request import OpenAICall, Request

MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class OpenAIUsage(LlmModel):
    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    cache_write_tokens: int | None
    ttl_30m_tokens: int | None
    ttl_12h_tokens: int | None
    reasoning_tokens: int | None
    total_tokens: int | None
    consistent: bool

    @property
    def totals(self) -> TokenUsage | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return TokenUsage(input_tokens=self.input_tokens, output_tokens=self.output_tokens)


class OpenAIAttempt(LlmModel):
    request_id: str | None = None
    response_id: str | None = None
    model: str | None = None
    service_tier: str | None = None
    usage: OpenAIUsage | None = None
    http_status: int | None = None
    cost_unconfirmed: bool = True

    @classmethod
    def from_headers(cls, status: int, headers):
        return cls(http_status=status, request_id=_identifier(headers.get("x-request-id")))


class OpenAIError(LearningLlmError):
    def __init__(self, code: FailureCode, attempt: OpenAIAttempt, retry_after_seconds=None):
        self.attempt = attempt
        super().__init__(code, retry_after_seconds=retry_after_seconds)


class OpenAIGeneration(GenerationResult):
    attempt: OpenAIAttempt


class OpenAIGrading(GradingResult):
    attempt: OpenAIAttempt


def _object(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _usage(raw) -> OpenAIUsage | None:
    if not isinstance(raw, dict):
        return None
    inputs = _count(raw.get("input_tokens"))
    outputs = _count(raw.get("output_tokens"))
    total = _count(raw.get("total_tokens"))
    details = _object(raw.get("input_tokens_details"))
    reads = _count(details.get("cached_tokens"))
    writes = _count(details.get("cache_write_tokens"))
    ttl = _object(details.get("cache_write_tokens_details"))
    short = _count(ttl.get("ttl_30m_tokens"))
    long = _count(ttl.get("ttl_12h_tokens"))
    output_details = _object(raw.get("output_tokens_details"))
    reasoning = _count(output_details.get("reasoning_tokens"))
    consistent = (
        inputs is not None
        and outputs is not None
        and reads is not None
        and writes is not None
        and reads + writes <= inputs
        and ("total_tokens" not in raw or total == inputs + outputs)
        and ("output_tokens_details" not in raw or isinstance(raw["output_tokens_details"], dict))
        and (
            "reasoning_tokens" not in output_details
            or reasoning is not None
            and reasoning <= outputs
        )
        and ("cache_write_tokens_details" not in details or (short == writes and long == 0))
    )
    return OpenAIUsage(
        input_tokens=inputs,
        output_tokens=outputs,
        cached_tokens=reads,
        cache_write_tokens=writes,
        ttl_30m_tokens=short,
        ttl_12h_tokens=long,
        reasoning_tokens=reasoning,
        total_tokens=total,
        consistent=consistent,
    )


def _identifier(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,256}", value):
        return value
    return None


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    value = value.strip()
    try:
        if re.fullmatch(r"[0-9]+", value):
            seconds = int(value)
        else:
            target = parsedate_to_datetime(value)
            seconds = math.ceil((target - datetime.now(UTC)).total_seconds())
    except TypeError, ValueError, OverflowError:
        return None
    return seconds if 0 <= seconds <= 2**31 - 1 else None


def _failure_code(status: int | None, error: dict) -> FailureCode:
    code = error.get("code")
    if error.get("type") in ("insufficient_quota", "billing_hard_limit_reached"):
        return "PERMANENT_ERROR"
    if status in (200, 429) and code in ("rate_limit_exceeded", "slow_down"):
        return "RATE_LIMITED"
    if status == 408:
        return "TIMEOUT"
    if status in (500, 502, 503, 504) or (status == 200 and code == "server_error"):
        return "TRANSIENT_ERROR"
    return "PERMANENT_ERROR"


def response_error(
    attempt: OpenAIAttempt, headers, *, error=None, fallback: FailureCode = "PERMANENT_ERROR"
) -> OpenAIError:
    # 본문을 끝까지 읽지 못해도 인증·서버 오류를 문항 품질 실패로 바꾸지 않습니다.
    code = fallback
    if attempt.http_status != 200 or error is not None:
        code = _failure_code(attempt.http_status, _object(error))
    wait = None
    if code in ("RATE_LIMITED", "TIMEOUT", "TRANSIENT_ERROR"):
        wait = _retry_after(headers.get("retry-after"))
    return OpenAIError(code, attempt, wait)


def _final_text(document: dict) -> bytes:
    output = document.get("output")
    if _object(document.get("incomplete_details")).get("reason") == "content_filter":
        raise LearningLlmError("PERMANENT_ERROR")
    if not isinstance(output, list):
        raise LearningLlmError("INVALID_OUTPUT")
    messages = [m for m in map(_object, output) if m.get("type") != "reasoning"]
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(
            _object(part).get("type") == "refusal" for part in content
        ):
            raise LearningLlmError("PERMANENT_ERROR")
    if document.get("status") != "completed" or document.get("incomplete_details") is not None:
        raise LearningLlmError("INVALID_OUTPUT")
    if not messages or any(
        message.get("type") != "message"
        or message.get("role") != "assistant"
        or message.get("status") != "completed"
        or not isinstance(message.get("content"), list)
        for message in messages
    ):
        raise LearningLlmError("INVALID_OUTPUT")
    # phase가 없는 기존 단일 메시지를 허용합니다. 여러 메시지는 최종 답변이 명시돼야 합니다.
    *updates, final = messages
    if any(m.get("phase") != "commentary" for m in updates):
        raise LearningLlmError("INVALID_OUTPUT")
    phase = final.get("phase")
    if phase != "final_answer" and (updates or phase is not None):
        raise LearningLlmError("INVALID_OUTPUT")
    content = final["content"]
    if len(content) != 1 or _object(content[0]).get("type") != "output_text":
        raise LearningLlmError("INVALID_OUTPUT")
    text = content[0].get("text")
    if not isinstance(text, str):
        raise LearningLlmError("INVALID_OUTPUT")
    try:
        validate_json_strings(document)
    except JsonInputError:
        raise LearningLlmError("INVALID_OUTPUT") from None
    return text.encode()


def parse_response(
    call: OpenAICall, request: Request, attempt: OpenAIAttempt, headers, raw: bytes
) -> OpenAIGeneration | OpenAIGrading:
    try:
        document = parse_json_object(raw, MAX_RESPONSE_BYTES, allow_floats=True)
    except JsonInputError:
        document = {}
    usage = _usage(document.get("usage"))
    totals = usage.totals if usage else None
    matches = (
        document.get("model") == call.policy.model and document.get("service_tier") == "default"
    )
    confirmed = (
        matches
        and usage is not None
        and usage.consistent
        and totals is not None
        and totals.input_tokens <= call.input_token_bound
        and totals.output_tokens <= call.policy.max_output_tokens
    )
    attempt = OpenAIAttempt(
        request_id=attempt.request_id,
        response_id=_identifier(document.get("id")),
        model=_identifier(document.get("model")),
        service_tier=_identifier(document.get("service_tier")),
        http_status=attempt.http_status,
        usage=usage,
        cost_unconfirmed=not confirmed,
    )
    if attempt.http_status != 200:
        raise response_error(attempt, headers, error=document.get("error"))
    if not document:
        raise OpenAIError("INVALID_OUTPUT", attempt)
    if document.get("error") is not None or document.get("status") == "failed":
        if ("model" in document and document["model"] != call.policy.model) or (
            "service_tier" in document and document["service_tier"] != "default"
        ):
            raise OpenAIError("PERMANENT_ERROR", attempt)
        raise response_error(attempt, headers, error=document.get("error"))
    if not matches:
        raise OpenAIError("PERMANENT_ERROR", attempt)
    try:
        text = _final_text(document)
        if isinstance(request, QuizGenerationRequest):
            result = validate_generation_output(request, text, usage=totals)
            return OpenAIGeneration(
                items=result.items, failures=result.failures, usage=totals, attempt=attempt
            )
        result = validate_grading_output(request, text, usage=totals)
        return OpenAIGrading(output=result.output, usage=totals, attempt=attempt)
    except LearningLlmError as exc:
        failure = exc.code
    raise OpenAIError(failure, attempt)
