import json
from uuid import UUID

import pytest
from learning_llm_helpers import (
    context,
    generated_item,
    generation_request,
    generation_response,
    grading_request,
    grading_response,
    slot,
)
from pydantic import ValidationError

from personal_learning_app.learning_llm import (
    MAX_LLM_INPUT_BYTES,
    MAX_LLM_OUTPUT_BYTES,
    ClaimContext,
    GenerationSlot,
    LearningLlmError,
    QuizGenerationRequest,
    SubjectiveGradingRequest,
    TokenUsage,
    validate_generation_output,
    validate_grading_output,
)


def test_generation_accepts_both_formats_and_preserves_request_and_usage():
    request = generation_request(slot(1), slot(2, subjective=True))
    original = request.model_dump_json()
    usage = TokenUsage(input_tokens=100, output_tokens=60)
    result = validate_generation_output(
        request,
        generation_response(generated_item(2, subjective=True), generated_item()),
        usage=usage,
    )
    assert [item.slot_no for item in result.items] == [1, 2]
    assert result.items[0].correct_choice_id == "A"
    assert result.items[1].rubric.max_score == 3
    assert not result.failures
    assert result.usage == usage
    assert request.model_dump_json() == original
    assert QuizGenerationRequest.model_validate_json(original) == request


def test_partial_generation_preserves_valid_item_and_reports_invalid_and_missing_slots():
    third = slot(3)
    third = GenerationSlot(
        slot_no=3,
        claims=third.claims,
        item_estimated_b=0.0,
        unit=third.unit.model_copy(update={"objective": "COMPARE"}),
        recipe=third.recipe.model_copy(update={"objective": "COMPARE"}),
    )
    request = generation_request(slot(1), slot(2, subjective=True), third)
    invalid = generated_item(2, subjective=True)
    invalid["rubric"]["criteria"][0]["points"] = 3
    result = validate_generation_output(request, generation_response(generated_item(), invalid))
    assert [item.slot_no for item in result.items] == [1]
    assert [(failure.slot_no, failure.code) for failure in result.failures] == [
        (2, "INVALID_ITEM"),
        (3, "MISSING_ITEM"),
    ]
    assert result.usage is None
    empty = validate_generation_output(request, generation_response())
    assert not empty.items
    assert [failure.code for failure in empty.failures] == ["MISSING_ITEM"] * 3


@pytest.mark.parametrize("points", [1.0, 1.5, 1e200, 1e-200])
def test_float_rubric_points_reject_only_the_affected_slot(points):
    request = generation_request(slot(1), slot(2, subjective=True))
    invalid = generated_item(2, subjective=True)
    invalid["rubric"]["criteria"][0]["points"] = points
    usage = TokenUsage(input_tokens=100, output_tokens=60)
    result = validate_generation_output(
        request, generation_response(generated_item(), invalid), usage=usage
    )
    assert [item.slot_no for item in result.items] == [1]
    assert [(failure.slot_no, failure.code) for failure in result.failures] == [(2, "INVALID_ITEM")]
    assert result.usage == usage


def test_unexpected_float_field_does_not_discard_other_slots():
    request = generation_request(slot(1), slot(2, subjective=True))
    invalid = generated_item()
    invalid["difficulty"] = 0.5
    result = validate_generation_output(
        request, generation_response(invalid, generated_item(2, subjective=True))
    )
    assert [item.slot_no for item in result.items] == [2]
    assert [(failure.slot_no, failure.code) for failure in result.failures] == [(1, "INVALID_ITEM")]


@pytest.mark.parametrize(
    "change",
    [
        {"correct_choice_id": "missing"},
        {"claim_ids": ["claim:outside"]},
        {"claim_ids": []},
        {"claim_ids": [context().claim.claim_id] * 2},
        {"self_check_passed": False},
        {"self_check_passed": 1},
        {"question": " "},
        {"question": "x" * 4001},
        {"format": "SUBJECTIVE"},
        {"difficulty": 0},
    ],
)
def test_invalid_item_is_rejected_without_discarding_other_slots(change):
    item = generated_item()
    item.update(change)
    result = validate_generation_output(generation_request(), generation_response(item))
    assert not result.items
    assert result.failures[0].code == "INVALID_ITEM"


@pytest.mark.parametrize("duplicate", ["id", "text", "count"])
def test_mcq_requires_four_distinct_choices(duplicate):
    item = generated_item()
    if duplicate == "id":
        item["choices"][1]["choice_id"] = "A"
    elif duplicate == "text":
        item["choices"][1]["text"] = "  " + item["choices"][0]["text"] + "  "
    else:
        item["choices"].pop()
    assert validate_generation_output(generation_request(), generation_response(item)).failures


@pytest.mark.parametrize(
    "raw,code",
    [
        (b'{"schema_version":1,"schema_version":1,"items":[]}', "INVALID_OUTPUT"),
        (b'{"schema_version":1.0,"items":[]}', "INVALID_OUTPUT"),
        (b'{"schema_version":NaN,"items":[]}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[{"slot_no":1,"score":NaN}]}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[{"slot_no":1,"score":Infinity}]}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[{"slot_no":1,"score":-Infinity}]}', "INVALID_OUTPUT"),
        (b'{"schema_version":true,"items":[]}', "INVALID_OUTPUT"),
        (b'{"schema_version":2,"items":[]}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[],"private":"marker"}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[],"x":"\\u0000"}', "INVALID_OUTPUT"),
        (b'{"schema_version":1,"items":[],"x":"\\ud800"}', "INVALID_OUTPUT"),
        (b'[{"private":"marker"}]', "INVALID_OUTPUT"),
        (b"\xff", "INVALID_OUTPUT"),
        (b"[" * 2000, "INVALID_OUTPUT"),
        (b"x" * (MAX_LLM_OUTPUT_BYTES + 1), "OUTPUT_TOO_LARGE"),
    ],
)
def test_invalid_envelope_or_json_has_safe_error(raw, code):
    with pytest.raises(LearningLlmError) as error:
        validate_generation_output(generation_request(), raw)
    assert error.value.code == code
    assert str(error.value) == code
    assert error.value.__suppress_context__


@pytest.mark.parametrize("number", [True, "1", 99, None])
def test_unknown_or_ambiguous_slot_identity_rejects_envelope(number):
    item = generated_item()
    item["slot_no"] = number
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_generation_output(generation_request(), generation_response(item))


def test_duplicate_slot_identity_rejects_envelope():
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_generation_output(
            generation_request(), generation_response(generated_item(), generated_item())
        )


def test_grading_matches_original_rubric_and_uncertainty_keeps_null():
    request = grading_request()
    before = request.model_dump_json()
    result = validate_grading_output(request, grading_response())
    assert result.output.score == 2
    assert result.usage is None
    uncertain = validate_grading_output(request, grading_response(uncertain=True))
    assert uncertain.output.status == "UNCERTAIN"
    assert uncertain.output.score is None
    assert uncertain.output.assessments == ()
    assert request.model_dump_json() == before
    assert SubjectiveGradingRequest.model_validate_json(before) == request


@pytest.mark.parametrize(
    "change",
    [
        {"score": True},
        {"score": 1.5},
        {"score": "2"},
        {"score": 4},
        {"score": None},
        {"score": 1},
        {"assessments": []},
        {"uncertainty_reason": "unsupported reason"},
        {"feedback": " "},
        {"feedback": "x" * 8001},
        {"unknown": "private-marker"},
    ],
)
def test_invalid_grading_score_feedback_and_schema_are_rejected(change):
    payload = json.loads(grading_response())
    payload.update(change)
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_grading_output(grading_request(), json.dumps(payload).encode())


@pytest.mark.parametrize("change", ["duplicate", "unknown", "missing", "over_award"])
def test_assessments_cannot_change_original_rubric(change):
    payload = json.loads(grading_response())
    if change == "duplicate":
        payload["assessments"][1]["criterion_id"] = "point:1"
    elif change == "unknown":
        payload["assessments"][1]["criterion_id"] = "point:other"
    elif change == "missing":
        payload["assessments"].pop()
    else:
        payload["assessments"][0]["awarded_points"] = 2
        payload["score"] = 3
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_grading_output(grading_request(), json.dumps(payload).encode())


@pytest.mark.parametrize(
    "change",
    [
        {"score": 0},
        {"uncertainty_reason": None},
        {"assessments": json.loads(grading_response())["assessments"]},
    ],
)
def test_uncertainty_cannot_award_a_score(change):
    payload = json.loads(grading_response(uncertain=True))
    payload.update(change)
    with pytest.raises(LearningLlmError, match="INVALID_OUTPUT"):
        validate_grading_output(grading_request(), json.dumps(payload).encode())


@pytest.mark.parametrize(
    "change",
    [
        {"purpose": "OTHER"},
        {"schema_version": True},
        {"schema_version": 2},
        {"api_key": "private-marker"},
        {"slots": []},
        {"slots": (slot(),) * 2},
    ],
)
def test_request_is_strict_and_only_allows_generation_purpose(change):
    values = {
        "schema_version": 1,
        "request_id": UUID(int=1),
        "prompt_version": "quiz-v1",
        "purpose": "QUIZ_GENERATION",
        "slots": (slot(),),
    }
    values.update(change)
    with pytest.raises(ValidationError):
        QuizGenerationRequest(**values)


def test_slot_rejects_wrong_unit_duplicate_claim_or_wrong_vault():
    original = slot()
    evidence = context()
    other_vault = ClaimContext(
        vault_id="vault:other", import_id=evidence.import_id, claim=evidence.claim
    )
    for changes in [
        {"claims": (context(), context())},
        {"claims": (other_vault,)},
        {"unit": original.unit.model_copy(update={"objective": "APPLY"})},
        {"item_estimated_b": True},
    ]:
        with pytest.raises(ValidationError):
            GenerationSlot(
                **(
                    {
                        "slot_no": original.slot_no,
                        "unit": original.unit,
                        "recipe": original.recipe,
                        "claims": original.claims,
                        "item_estimated_b": original.item_estimated_b,
                    }
                    | changes
                )
            )


@pytest.mark.parametrize(
    "field,value",
    [
        ("input_tokens", True),
        ("output_tokens", -1),
        ("input_tokens", "10"),
        ("output_tokens", 2**63),
    ],
)
def test_usage_does_not_coerce_invalid_numbers(field, value):
    with pytest.raises(ValidationError):
        TokenUsage(**({"input_tokens": 10, "output_tokens": 20} | {field: value}))


def test_all_supplied_claim_dependencies_survive_a_subset_citation():
    original = context()
    second_claim = original.claim.model_copy(update={"claim_id": "claim:second"})
    second = ClaimContext(
        vault_id=original.vault_id, import_id=original.import_id, claim=second_claim
    )
    planned = slot().model_copy(update={"claims": (original, second)})
    request = generation_request(planned)
    result = validate_generation_output(request, generation_response(generated_item()))
    assert result.items[0].claim_ids == (original.claim.claim_id,)
    assert request.slots[0].claims == (original, second)
    restored = QuizGenerationRequest.model_validate_json(request.model_dump_json())
    assert restored.slots[0].claims == (original, second)
    with pytest.raises(ValidationError, match="frozen"):
        request.slots[0].claims = (original,)
    with pytest.raises(ValidationError, match="frozen"):
        request.slots[0].claims[0].claim.statement = "changed"


def test_snapshot_cap_counts_utf8_bytes_including_evidence():
    original = context()
    document = original.claim.model_dump(mode="json")
    evidence = document["verification"]["evidence"][0]
    document["verification"]["evidence"] = [
        evidence | {"evidence_id": f"evidence:{n}", "excerpt": "가" * 16384} for n in range(22)
    ]
    expanded = ClaimContext.model_validate(
        {"vault_id": original.vault_id, "import_id": original.import_id, "claim": document}
    )
    planned = slot().model_copy(update={"claims": (expanded,)})
    assert len(planned.model_dump_json().encode()) > MAX_LLM_INPUT_BYTES
    with pytest.raises(ValidationError, match="snapshot too large"):
        generation_request(planned)


@pytest.mark.parametrize("answer", [" ", "x" * 4001, "\x00", "\ud800"])
def test_grading_rejects_unsafe_or_oversized_original_answer(answer):
    values = grading_request().model_dump(mode="json")
    values["answer"] = answer
    with pytest.raises(ValidationError):
        SubjectiveGradingRequest.model_validate_json(json.dumps(values))


def test_grading_preserves_original_whitespace_and_accepts_four_byte_characters():
    values = grading_request().model_dump(mode="json")
    values["answer"] = " " + "😀" * 3998 + " "
    request = SubjectiveGradingRequest.model_validate_json(json.dumps(values))
    assert request.answer == values["answer"]
    assert len(request.answer.encode()) <= 16 * 1024
    validate_grading_output(request, grading_response())


@pytest.mark.parametrize("change", ["duplicate", "oversized", "missing_example"])
def test_subjective_rubric_is_bounded_and_has_identifiable_key_points(change):
    item = generated_item(subjective=True)
    if change == "duplicate":
        item["rubric"]["criteria"][1]["criterion_id"] = "point:1"
    elif change == "oversized":
        item["rubric"]["example_answer"] = "x" * 8000
    else:
        item["rubric"].pop("example_answer")
    request = generation_request(slot(subjective=True))
    assert validate_generation_output(request, generation_response(item)).failures
