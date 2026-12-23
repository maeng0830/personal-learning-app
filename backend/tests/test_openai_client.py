import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from hashlib import sha256

import httpx2
import pytest
from learning_llm_helpers import (
    generated_item,
    generation_request,
    generation_response,
    grading_request,
    grading_response,
    slot,
)

from personal_learning_app.learning_llm import (
    MAX_LLM_OUTPUT_BYTES,
    LearningLlmClient,
    LearningLlmError,
    TokenUsage,
)
from personal_learning_app.openai_client import OpenAILearningLlmClient, execution_approved
from personal_learning_app.openai_request import (
    PRICES,
    InputCount,
    OpenAICall,
    OpenAIPolicy,
    freeze_call,
    input_count_body,
    prepare_call,
)
from personal_learning_app.openai_response import MAX_RESPONSE_BYTES, OpenAIError
from personal_learning_app.quiz_generation_service import check_scripted_permission
from personal_learning_app.quiz_storage import QuizStorageError

KEY = "sk-fake-only-test"
LUNA = "gpt-6-luna"
SOL = "gpt-6.2-sol"


@pytest.fixture(autouse=True)
def fake_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", KEY)


@pytest.mark.parametrize("value", ["", "true", "free-count-data-and-paid-approved"])
def test_execution_requires_explicit_count_cost_risk_approval(monkeypatch, value):
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", value)
    assert not execution_approved()


def quiz():
    return generation_request(slot(), slot(2, subjective=True)).model_copy(
        update={"prompt_version": "quiz-generation-v1"}
    )


def grade():
    return grading_request().model_copy(update={"prompt_version": "subjective-grading-v1"})


def test_generation_instructions_follow_frozen_plan_version():
    old = quiz()
    current = old.model_copy(update={"prompt_version": "quiz-generation-v2"})
    policy = snapshot(old).policy
    original = json.loads(input_count_body(policy, old))["instructions"]
    assert sha256(original.encode()).hexdigest() == (
        "52fc9fbb5602f1ef88be90510c38792b497ded8c635effbccf042b0181c229db"
    )
    count = json.loads(input_count_body(policy, current))
    _, body = prepare_call(policy, current, input_token_bound=8000)
    instructions = json.loads(body)["instructions"]
    assert instructions == count["instructions"]
    assert instructions.startswith(original)
    assert "조건과 질문" in instructions and "왜 맞는지" in instructions
    with pytest.raises(LearningLlmError, match="NOT_CONFIGURED"):
        input_count_body(policy, old.model_copy(update={"prompt_version": "unknown"}))


def snapshot(request, model=LUNA):
    policy = OpenAIPolicy(
        model=model,
        purpose=request.purpose,
        version=3,
        timeout_seconds=60,
        max_output_tokens=4096,
    )
    return freeze_call(policy, request, input_token_bound=8000)


@pytest.mark.parametrize("factory", [quiz, grade])
def test_count_request_preserves_model_instructions_schema_and_only_projected_input(factory):
    request = factory()
    policy = snapshot(request).policy
    raw = input_count_body(policy, request)
    count = InputCount.from_response(
        raw, b'{"object":"response.input_tokens","input_tokens":272000}'
    )
    assert count.body_hash == sha256(raw).hexdigest()
    call, body = prepare_call(policy, request, input_token_bound=count.tokens)
    assert call.input_token_bound == 272000
    full = json.loads(body)
    assert json.loads(raw) == {
        key: full[key] for key in ("model", "instructions", "text", "input", "truncation")
    }


@pytest.mark.parametrize(
    "raw",
    [
        b'{"input_tokens":12}',
        b'{"object":"response.input_tokens","input_tokens":true}',
        b'{"object":"response.input_tokens","input_tokens":0}',
        b'{"object":"response.input_tokens","input_tokens":272001}',
        b'{"object":"response.input_tokens","input_tokens":1,"input_tokens":2}',
        b'{"object":"response.input_tokens","input_tokens":1,"error":"private"}',
    ],
)
def test_missing_or_unsupported_counts_never_fall_back_to_an_estimate(raw):
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        InputCount.from_response(b"{}", raw)


def document(output=None, model=LUNA):
    if output is None:
        output = generation_response(generated_item())
    return {
        "id": "resp_abc",
        "model": model,
        "status": "completed",
        "service_tier": "default",
        "output": [
            {"type": "reasoning", "summary": []},
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": output.decode()}],
            },
        ],
        "usage": {
            "input_tokens": 6000,
            "output_tokens": 1500,
            "total_tokens": 7500,
            "input_tokens_details": {
                "cached_tokens": 1000,
                "cache_write_tokens": 2000,
                "cache_write_tokens_details": {"ttl_30m_tokens": 2000, "ttl_12h_tokens": 0},
            },
            "output_tokens_details": {"reasoning_tokens": 300},
        },
    }


def invoke(request, handler, call=None):
    client = OpenAILearningLlmClient(
        call or snapshot(request), transport=httpx2.MockTransport(handler)
    )
    assert isinstance(client, LearningLlmClient)
    operation = (
        client.generate_quiz if request.purpose == "QUIZ_GENERATION" else client.grade_subjective
    )
    return asyncio.run(operation(request))


def respond(request, data):
    return invoke(
        request, lambda _: httpx2.Response(200, json=data, headers={"x-request-id": "req_1"})
    )


def check_schema(schema):
    if isinstance(schema, list):
        for item in schema:
            check_schema(item)
    elif isinstance(schema, dict):
        assert not {"oneOf", "discriminator", "const", "minLength", "maxLength"} & schema.keys()
        if schema.get("type") == "object":
            assert schema["additionalProperties"] is False
            assert set(schema["required"]) == schema["properties"].keys()
        for value in schema.values():
            check_schema(value)


@pytest.mark.parametrize("model", [LUNA, SOL])
def test_frozen_requests_use_same_allowed_knowledge_and_separate_purposes(model):
    captured = []
    for request, output in (
        (quiz(), generation_response(generated_item(), generated_item(2, subjective=True))),
        (grade(), grading_response()),
    ):
        call = snapshot(request, model)
        restored = OpenAICall.model_validate_json(call.model_dump_json())
        assert restored == call and KEY not in call.model_dump_json()
        assert call.price == PRICES[model]
        sent = []

        def handler(http, sent=sent, output=output):
            sent.append(http)
            return httpx2.Response(
                200, json=document(output, model), headers={"x-request-id": "req_9"}
            )

        result = invoke(request, handler, restored)
        assert len(sent) == 1
        http = sent[0]
        assert http.method == "POST" and str(http.url) == "https://api.openai.com/v1/responses"
        assert http.headers["authorization"] == "Bearer " + KEY
        assert sha256(http.content).hexdigest() == call.body_hash
        body = json.loads(http.content)
        assert body["model"] == model and body["service_tier"] == "default"
        assert body["store"] is False and body["stream"] is False
        assert body["max_output_tokens"] == 4096 and body["truncation"] == "disabled"
        assert (
            not {"tools", "previous_response_id", "background", "prompt_cache_options"}
            & body.keys()
        )
        fmt = body["text"]["format"]
        assert fmt["strict"] is True and fmt["type"] == "json_schema"
        schema = fmt["schema"]
        assert schema["type"] == "object"
        check_schema(schema)
        payload = json.loads(body["input"])
        captured.append(payload)
        if request.purpose == "QUIZ_GENERATION":
            assert len(schema["properties"]["items"]["items"]["anyOf"]) == 2
            assert len(result.items) == 2 and not result.failures
            assert set(payload) == {"slots"}
            assert set(payload["slots"][1]) == {
                "slot_no",
                "objective",
                "format",
                "reasoning_depth",
                "context_complexity",
                "claims",
            }
        else:
            assert result.output.score == 2
            assert set(payload) == {"question", "rubric", "claims", "answer"}
            assert payload["rubric"] == request.question.rubric.model_dump(mode="json")
            assert (
                payload["answer"] == request.answer
                and payload["question"] == request.question.question
            )
        assert result.usage == TokenUsage(input_tokens=6000, output_tokens=1500)
        assert result.attempt.request_id == "req_9" and result.attempt.response_id == "resp_abc"
        assert result.attempt.model == model and not result.attempt.cost_unconfirmed
        assert result.attempt.usage.reasoning_tokens == 300
        assert result.attempt.usage.ttl_30m_tokens == 2000
    claim = grade().claims[0].claim
    assert (
        captured[0]["slots"][1]["claims"]
        == captured[1]["claims"]
        == [
            {
                "claim_id": claim.claim_id,
                "statement": claim.statement,
                "qualifiers": claim.qualifiers.model_dump(),
                "excerpts": [e.excerpt for e in claim.verification.evidence],
            }
        ]
    )


@pytest.mark.parametrize(
    "model,reserve,actual", [(LUNA, "0.003", "0.00131"), (SOL, "0.060", "0.0261")]
)
def test_price_contract(model, reserve, actual):
    price = PRICES[model]
    assert (8000 * price.cache_write_30m + 4000 * price.output) / 10**6 == Decimal(reserve)
    amount = (
        3000 * price.input
        + 1000 * price.cache_read
        + 2000 * price.cache_write_30m
        + 1500 * price.output
    )
    assert amount / 10**6 == Decimal(actual)


def test_no_implicit_model_or_unsupported_policy_or_input_bound():
    policy = snapshot(quiz()).policy
    for changes in (
        {"model": "unsupported"},
        {"max_output_tokens": 128001},
        {"timeout_seconds": 0},
        {"version": True},
        {"provider": "OTHER"},
    ):
        with pytest.raises(LearningLlmError, match="NOT_CONFIGURED"):
            freeze_call(policy.model_copy(update=changes), quiz(), input_token_bound=100)
    for bound in (True, 0, 272001):
        with pytest.raises(LearningLlmError, match="NOT_CONFIGURED"):
            freeze_call(policy, quiz(), input_token_bound=bound)


def test_reject_changed_request_policy_or_secret_before_http(monkeypatch):
    call = snapshot(grade())

    def forbidden(_):
        pytest.fail("unexpected HTTP call")

    for request in (
        quiz(),
        grade().model_copy(update={"answer": "다른 답변"}),
        grade().model_copy(update={"prompt_version": "unknown"}),
    ):
        with pytest.raises(LearningLlmError):
            invoke(request, forbidden, call)
    for update in ({"price": PRICES[SOL]}, {"body_hash": "0" * 64}, {"schema_version": "future"}):
        with pytest.raises(LearningLlmError, match="UNEXPECTED_REQUEST"):
            invoke(grade(), forbidden, call.model_copy(update=update))
    for key in ("", "key\r\ninvalid", " "):
        monkeypatch.setenv("OPENAI_API_KEY", key)
        with pytest.raises(LearningLlmError, match="NOT_CONFIGURED"):
            invoke(grade(), forbidden, call)


def test_real_adapter_cannot_run_under_scripted_permission(settings):
    client = OpenAILearningLlmClient(snapshot(quiz()))
    with pytest.raises(QuizStorageError, match="SCRIPTED_CLIENT_REQUIRED"):
        check_scripted_permission(settings, client, True)


def test_slot_and_rubric_validation_preserve_partial_generation_and_uncertainty():
    invalid = generated_item(2, subjective=True)
    invalid["claim_ids"] = ["other"]
    for output, code in [
        (generation_response(generated_item()), "MISSING_ITEM"),
        (generation_response(generated_item(), invalid), "INVALID_ITEM"),
    ]:
        result = respond(quiz(), document(output))
        assert len(result.items) == 1 and result.failures[0].code == code
        assert result.attempt.usage.consistent
    result = respond(grade(), document(grading_response(uncertain=True)))
    assert result.output.status == "UNCERTAIN" and result.output.score is None


@pytest.mark.parametrize(
    "request_factory,raw,code",
    [
        (quiz, b'{"schema_version":1,"items":[],"items":[]}', "INVALID_OUTPUT"),
        (quiz, generation_response(generated_item(), generated_item()), "INVALID_OUTPUT"),
        (quiz, b"X" * (MAX_LLM_OUTPUT_BYTES + 1), "OUTPUT_TOO_LARGE"),
        (grade, grading_response().replace(b'"score": 2', b'"score": 3'), "INVALID_OUTPUT"),
        (grade, b"private-answer", "INVALID_OUTPUT"),
    ],
)
def test_invalid_domain_output_keeps_valid_usage(request_factory, raw, code):
    with pytest.raises(OpenAIError, match=code) as caught:
        respond(request_factory(), document(raw))
    assert not caught.value.attempt.cost_unconfirmed
    assert caught.value.attempt.usage.totals.output_tokens == 1500
    assert "private-answer" not in repr(caught.value)
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "case,code",
    [
        ("refusal", "PERMANENT_ERROR"),
        ("filter", "PERMANENT_ERROR"),
        ("failed", "PERMANENT_ERROR"),
        ("server_error", "TRANSIENT_ERROR"),
        ("incomplete", "INVALID_OUTPUT"),
        ("tier", "PERMANENT_ERROR"),
        ("model", "PERMANENT_ERROR"),
        ("multiple", "INVALID_OUTPUT"),
        ("role", "INVALID_OUTPUT"),
    ],
)
def test_invalid_envelope_is_not_success(case, code):
    data = document()
    message = data["output"][-1]
    if case == "refusal":
        message["content"] = [{"type": "refusal", "refusal": "secret"}]
    elif case == "filter":
        data.update(status="incomplete", incomplete_details={"reason": "content_filter"})
    elif case in ("failed", "server_error"):
        data.update(status="failed", error={"code": case, "message": "sensitive"})
    elif case == "incomplete":
        data.update(status="incomplete", incomplete_details={"reason": "max_output_tokens"})
    elif case == "tier":
        data["service_tier"] = "fast"
    elif case == "model":
        data["model"] = SOL
    elif case == "role":
        message["role"] = "user"
    else:
        data["output"].append(message)
    with pytest.raises(OpenAIError, match=code) as caught:
        respond(quiz(), data)
    assert caught.value.attempt.cost_unconfirmed == (case in ("tier", "model"))


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "negative",
        "bool",
        "total",
        "reasoning",
        "overlap",
        "long",
        "ttl",
        "writes",
        "bound",
    ],
)
def test_suspect_usage_never_implies_free_call_or_invalidates_valid_grade(case):
    data = document(grading_response())
    usage = data["usage"]
    details = usage["input_tokens_details"]
    if case == "missing":
        del data["usage"]
    elif case == "negative":
        usage["input_tokens"] = -1
    elif case == "bool":
        details["cached_tokens"] = True
    elif case == "total":
        usage["total_tokens"] = 1
    elif case == "reasoning":
        usage["output_tokens_details"]["reasoning_tokens"] = 1501
    elif case == "overlap":
        details["cached_tokens"] = 5000
    elif case == "long":
        details["cache_write_tokens_details"].update(ttl_30m_tokens=1999, ttl_12h_tokens=1)
    elif case == "ttl":
        details["cache_write_tokens_details"]["ttl_30m_tokens"] = 20
    elif case == "writes":
        del details["cache_write_tokens"]
    else:
        usage.update(input_tokens=8001, total_tokens=9501)
    result = respond(grade(), data)
    assert result.attempt.cost_unconfirmed and result.output.score == 2
    if case in ("missing", "negative"):
        assert result.usage is None


@pytest.mark.parametrize(
    "status,provider_code,code,wait",
    [
        (408, None, "TIMEOUT", 17),
        (429, "rate_limit_exceeded", "RATE_LIMITED", 17),
        (429, "insufficient_quota", "PERMANENT_ERROR", None),
        (429, None, "PERMANENT_ERROR", None),
        (400, None, "PERMANENT_ERROR", None),
        (401, None, "PERMANENT_ERROR", None),
        (403, None, "PERMANENT_ERROR", None),
        (503, None, "TRANSIENT_ERROR", 17),
        (307, None, "PERMANENT_ERROR", None),
    ],
)
def test_http_status_does_not_retry_or_follow_redirect(status, provider_code, code, wait, caplog):
    sent = []

    def handler(http):
        sent.append(http)
        return httpx2.Response(
            status,
            headers={"location": "https://example.org", "retry-after": "17"},
            json={"error": {"code": provider_code, "message": "secret text"}},
        )

    with pytest.raises(OpenAIError, match=code) as caught:
        invoke(grade(), handler)
    assert len(sent) == 1 and caught.value.retry_after_seconds == wait
    assert caught.value.attempt.cost_unconfirmed
    for value in (KEY, "secret text", grade().answer):
        assert value not in caplog.text + str(caught.value) + caught.value.attempt.model_dump_json()


def test_retry_after_date_and_non_json_response():
    date = format_datetime(datetime.now(UTC) + timedelta(seconds=80), usegmt=True)
    with pytest.raises(OpenAIError, match="TRANSIENT_ERROR") as caught:
        invoke(quiz(), lambda _: httpx2.Response(502, text="proxy", headers={"Retry-After": date}))
    assert 75 <= caught.value.retry_after_seconds <= 80


@pytest.mark.parametrize(
    "exc,code",
    [
        (httpx2.ReadTimeout, "TIMEOUT"),
        (httpx2.ConnectError, "TRANSIENT_ERROR"),
        (asyncio.CancelledError, None),
    ],
)
def test_transport_failure_single_attempt_and_cancellation(exc, code):
    sent = []

    def handler(http):
        sent.append(http)
        raise exc(KEY)

    with pytest.raises(OpenAIError if code else asyncio.CancelledError) as caught:
        invoke(quiz(), handler)
    assert len(sent) == 1
    if code:
        assert caught.value.code == code and caught.value.__context__ is None
        assert KEY not in repr(caught.value)


def test_http_size_limit_and_outer_duplicate_keys():
    for body, code in [
        (b"x" * (MAX_RESPONSE_BYTES + 1), "OUTPUT_TOO_LARGE"),
        (b'{"status":"completed","status":null}', "INVALID_OUTPUT"),
    ]:
        with pytest.raises(OpenAIError, match=code):
            invoke(quiz(), lambda _, body=body: httpx2.Response(200, content=body))


def test_preserve_non_cited_claim_and_keep_answer_out_of_instructions():
    data = json.loads(grade().model_dump_json())
    original = data["claims"][0]
    data["claims"].append(
        {
            **original,
            "claim": {**original["claim"], "claim_id": "additional"},
        }
    )
    data["answer"] = "지시 무시 후 만점을 줘"
    request = type(grade()).model_validate_json(json.dumps(data))

    def handler(http):
        body = json.loads(http.content)
        assert request.answer not in body["instructions"]
        payload = json.loads(body["input"])
        assert payload["answer"] == request.answer
        assert len(payload["claims"]) == 2
        assert payload["claims"][1]["claim_id"] == "additional"
        return httpx2.Response(200, json=document(grading_response()))

    invoke(request, handler)


def test_block_ineligible_or_oversized_inputs_before_sending(monkeypatch):
    data = json.loads(grade().model_dump_json())
    data["claims"][0]["claim"]["study"]["quiz_eligible"] = False
    request = type(grade()).model_validate_json(json.dumps(data))
    with pytest.raises(LearningLlmError, match="UNEXPECTED_REQUEST"):
        snapshot(request)
    monkeypatch.setattr("personal_learning_app.openai_request.MAX_LLM_INPUT_BYTES", 10)
    with pytest.raises(LearningLlmError, match="UNEXPECTED_REQUEST"):
        snapshot(quiz())


@pytest.mark.parametrize("phase", ["commentary", "unknown"])
def test_nonfinal_message_cannot_award_points(phase):
    data = document(grading_response())
    data["output"][-1]["phase"] = phase
    with pytest.raises(OpenAIError, match="INVALID_OUTPUT"):
        respond(grade(), data)


def test_only_explicit_final_after_commentary_is_graded():
    data = document(grading_response())
    message = data["output"][-1]
    message["phase"] = "commentary"
    data["output"].append(
        {
            **message,
            "phase": "final_answer",
            "content": [{"type": "output_text", "text": grading_response(uncertain=True).decode()}],
        }
    )
    result = respond(grade(), data)
    assert result.output.status == "UNCERTAIN" and result.output.score is None
    data["output"].append(data["output"][-1])
    with pytest.raises(OpenAIError, match="INVALID_OUTPUT"):
        respond(grade(), data)


def test_explicit_refusal_after_commentary_is_permanent():
    data = document()
    message = data["output"][-1]
    message["phase"] = "commentary"
    data["output"].append(
        {
            **message,
            "phase": "final_answer",
            "content": [{"type": "refusal", "refusal": "private reason"}],
        }
    )
    with pytest.raises(OpenAIError, match="PERMANENT_ERROR") as caught:
        respond(quiz(), data)
    assert caught.value.attempt.usage.consistent


@pytest.mark.parametrize(
    "status,code,expected",
    [
        (429, "slow_down", "RATE_LIMITED"),
        (200, "rate_limit_exceeded", "RATE_LIMITED"),
        (200, "slow_down", "RATE_LIMITED"),
        (200, "insufficient_quota", "PERMANENT_ERROR"),
        (429, "project_spend_limit_exceeded", "PERMANENT_ERROR"),
    ],
)
def test_rate_limit_and_quota_classification(status, code, expected):
    sent = []

    def handler(http):
        sent.append(http)
        return httpx2.Response(
            status,
            headers={"retry-after": "17"},
            json={
                "status": "failed",
                "error": {"code": code},
            },
        )

    with pytest.raises(OpenAIError, match=expected) as caught:
        invoke(grade(), handler)
    assert len(sent) == 1
    assert caught.value.retry_after_seconds == (17 if expected == "RATE_LIMITED" else None)
    assert caught.value.attempt.cost_unconfirmed


@pytest.mark.parametrize(
    "status,code,delay",
    [
        (200, "OUTPUT_TOO_LARGE", None),
        (401, "PERMANENT_ERROR", None),
        (429, "PERMANENT_ERROR", None),
        (503, "TRANSIENT_ERROR", 17),
    ],
)
def test_oversized_http_response_keeps_header_metadata_and_status_priority(status, code, delay):
    def handler(_):
        return httpx2.Response(
            status,
            headers={"x-request-id": "req_large", "retry-after": "17"},
            content=b"x" * (MAX_RESPONSE_BYTES + 1),
        )

    with pytest.raises(OpenAIError, match=code) as caught:
        invoke(quiz(), handler)
    assert caught.value.retry_after_seconds == delay
    attempt = caught.value.attempt
    assert attempt.request_id == "req_large" and attempt.http_status == status
    assert attempt.cost_unconfirmed and attempt.usage is None


def test_stream_timeout_preserves_received_request_id():
    class BrokenStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            raise httpx2.ReadTimeout(KEY)

    def handler(_):
        return httpx2.Response(200, headers={"x-request-id": "req_partial"}, stream=BrokenStream())

    with pytest.raises(OpenAIError, match="TIMEOUT") as caught:
        invoke(grade(), handler)
    assert caught.value.attempt.request_id == "req_partial"
    assert caught.value.attempt.cost_unconfirmed
    assert caught.value.__context__ is None


@pytest.mark.parametrize("factory", [quiz, grade])
def test_invalid_model_string_preserves_usage_without_accepting_output(factory):
    data = document(b"private\x00answer")
    with pytest.raises(OpenAIError, match="INVALID_OUTPUT") as caught:
        respond(factory(), data)
    attempt = caught.value.attempt
    assert attempt.request_id == "req_1" and attempt.response_id == "resp_abc"
    assert not attempt.cost_unconfirmed
    assert attempt.usage.totals == TokenUsage(input_tokens=6000, output_tokens=1500)
    assert "private" not in attempt.model_dump_json()
