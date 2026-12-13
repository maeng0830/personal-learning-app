"""한 시도에 한 번만 전송합니다. 자동 재시도와 리다이렉트를 허용하지 않습니다."""

import asyncio
import os
import re
import ssl

import httpx2

from personal_learning_app.learning_llm import (
    LearningLlmError,
    QuizGenerationRequest,
    SubjectiveGradingRequest,
)
from personal_learning_app.openai_request import InputCount, OpenAICall, Request, prepare_call
from personal_learning_app.openai_response import (
    MAX_RESPONSE_BYTES,
    OpenAIAttempt,
    OpenAIError,
    OpenAIGeneration,
    OpenAIGrading,
    parse_response,
    response_error,
)


def openai_api_key() -> str | None:
    key = os.environ.get("OPENAI_API_KEY", "")
    return key if re.fullmatch(r"[!-~]+", key) else None


COUNT_TIMEOUT_SECONDS = 10


def execution_approved() -> bool:
    return os.environ.get("OPENAI_EXECUTION_APPROVAL") == "count-cost-risk-data-and-paid-approved"


def _client(timeout, transport=None):
    return httpx2.AsyncClient(
        transport=transport or httpx2.AsyncHTTPTransport(retries=0, trust_env=False),
        follow_redirects=False,
        trust_env=False,
        timeout=timeout,
    )


async def count_input(body: bytes) -> InputCount:
    key = openai_api_key()
    if not key or not execution_approved():
        raise LearningLlmError("NOT_CONFIGURED")
    try:
        async with asyncio.timeout(COUNT_TIMEOUT_SECONDS), _client(COUNT_TIMEOUT_SECONDS) as client:
            async with client.stream(
                "POST",
                "https://api.openai.com/v1/responses/input_tokens",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                content=body,
            ) as response:
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    raise LearningLlmError("INVALID_OUTPUT")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > 4096:
                        raise LearningLlmError("INVALID_OUTPUT")
                    raw.extend(chunk)
                return InputCount.from_response(body, bytes(raw))
    except TimeoutError, httpx2.HTTPError, OSError:
        pass
    raise LearningLlmError("TRANSIENT_ERROR")


class OpenAILearningLlmClient:
    def __init__(self, call: OpenAICall, *, transport: httpx2.AsyncBaseTransport | None = None):
        self._call = call
        self._transport = transport

    async def generate_quiz(self, request: QuizGenerationRequest) -> OpenAIGeneration:
        if not isinstance(request, QuizGenerationRequest):
            raise LearningLlmError("UNEXPECTED_REQUEST")
        return await self._execute(request)

    async def grade_subjective(self, request: SubjectiveGradingRequest) -> OpenAIGrading:
        if not isinstance(request, SubjectiveGradingRequest):
            raise LearningLlmError("UNEXPECTED_REQUEST")
        return await self._execute(request)

    async def _execute(self, request: Request):
        call, body = prepare_call(
            self._call.policy, request, input_token_bound=self._call.input_token_bound
        )
        if call != self._call:
            raise LearningLlmError("UNEXPECTED_REQUEST")
        key = openai_api_key()
        if key is None or (self._transport is None and not execution_approved()):
            raise LearningLlmError("NOT_CONFIGURED")
        attempt = OpenAIAttempt()
        headers = {}
        try:
            async with asyncio.timeout(call.policy.timeout_seconds), self._client() as client:
                async with client.stream(
                    "POST",
                    "https://api.openai.com/v1/responses",
                    headers={
                        "Authorization": f"Bearer {key}",
                        "Content-Type": "application/json",
                        "Accept-Encoding": "identity",
                    },
                    content=body,
                ) as response:
                    headers = response.headers
                    attempt = OpenAIAttempt.from_headers(response.status_code, headers)
                    if headers.get("content-encoding", "identity").lower() != "identity":
                        raise response_error(attempt, headers)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise response_error(attempt, headers, fallback="OUTPUT_TOO_LARGE")
                        raw.extend(chunk)
                    return parse_response(call, request, attempt, headers, bytes(raw))
        except TimeoutError, httpx2.TimeoutException:
            failure = "TIMEOUT"
        except (httpx2.NetworkError, httpx2.RemoteProtocolError, OSError) as exc:
            failure = (
                "PERMANENT_ERROR"
                if isinstance(exc, ssl.SSLError) or isinstance(exc.__cause__, ssl.SSLError)
                else "TRANSIENT_ERROR"
            )
        except httpx2.HTTPError:
            failure = "PERMANENT_ERROR"
        # 전송 예외에는 인증 헤더와 요청이 포함될 수 있어 예외 체인도 연결하지 않습니다.
        if attempt.http_status is not None:
            raise response_error(attempt, headers, fallback=failure)
        raise OpenAIError(failure, attempt)

    def _client(self) -> httpx2.AsyncClient:
        return _client(self._call.policy.timeout_seconds, self._transport)
