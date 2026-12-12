"""출제·채점의 불변 호출 계약과 구조 검증입니다. 출제 허가·비용 예약은 별도입니다."""

import json
from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self, get_args, runtime_checkable
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from personal_learning_app.json_input import JsonInputError, decode_json_object
from personal_learning_app.knowledge import Claim, Identifier, JsonArray
from personal_learning_app.learning import LearningUnitKey, RecipeKey

MAX_LLM_INPUT_BYTES = 1024 * 1024
MAX_LLM_OUTPUT_BYTES = 512 * 1024


def _safe_text(value: str) -> str:
    if not value.strip() or "\x00" in value:
        raise ValueError("Nonblank text without NUL required")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise ValueError("UTF-8 text required") from None
    return value


ShortText = Annotated[str, Field(min_length=1, max_length=1000), AfterValidator(_safe_text)]
QuestionText = Annotated[str, Field(min_length=1, max_length=4000), AfterValidator(_safe_text)]
LongText = Annotated[str, Field(min_length=1, max_length=8000), AfterValidator(_safe_text)]
SlotNumber = Annotated[int, Field(ge=1, le=2**31 - 1)]
FailureCode = Literal[
    "INVALID_OUTPUT",
    "OUTPUT_TOO_LARGE",
    "TRANSIENT_ERROR",
    "RATE_LIMITED",
    "TIMEOUT",
    "NOT_CONFIGURED",
    "PERMANENT_ERROR",
    "BUDGET_UNAVAILABLE",
    "SCRIPT_EXHAUSTED",
    "UNEXPECTED_REQUEST",
]
_FAILURE_CODES = frozenset(get_args(FailureCode))


class LearningLlmError(Exception):
    def __init__(self, code: FailureCode, *, retry_after_seconds: int | None = None):
        if code not in _FAILURE_CODES or (
            retry_after_seconds is not None
            and (type(retry_after_seconds) is not int or not 0 <= retry_after_seconds <= 2**31 - 1)
        ):
            raise ValueError("Invalid LLM error metadata")
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        super().__init__(code)


class LlmModel(BaseModel):
    model_config = ConfigDict(
        strict=True, extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False
    )


class ClaimContext(LlmModel):
    vault_id: Identifier
    import_id: UUID
    claim: Claim


def _check_claims(unit: LearningUnitKey, claims: tuple[ClaimContext, ...]) -> None:
    ids = [item.claim.claim_id for item in claims]
    if len(ids) != len(set(ids)) or any(
        item.vault_id != unit.vault_id or item.claim.concept_id != unit.concept_id
        for item in claims
    ):
        raise ValueError("Claim identity does not match learning unit")


class GenerationSlot(LlmModel):
    slot_no: SlotNumber
    unit: LearningUnitKey
    recipe: RecipeKey
    item_estimated_b: Annotated[float, Field(ge=-3, le=3)]
    claims: Annotated[JsonArray[ClaimContext], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def consistent_input(self) -> Self:
        if self.recipe.objective != self.unit.objective:
            raise ValueError("Recipe objective does not match learning unit")
        _check_claims(self.unit, self.claims)
        return self


class LlmRequest(LlmModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    request_id: UUID
    prompt_version: Identifier

    @model_validator(mode="after")
    def bounded_snapshot(self) -> Self:
        try:
            size = len(self.model_dump_json().encode("utf-8"))
        except ValueError, UnicodeError:
            raise ValueError("Invalid request text") from None
        if size > MAX_LLM_INPUT_BYTES:
            raise ValueError("LLM input snapshot too large")
        return self


def request_hash(request: LlmRequest) -> str:
    return sha256(
        json.dumps(
            request.model_dump(mode="json"),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


class QuizGenerationRequest(LlmRequest):
    purpose: Literal["QUIZ_GENERATION"]
    slots: Annotated[JsonArray[GenerationSlot], Field(min_length=1, max_length=4)]

    @model_validator(mode="after")
    def unique_slots(self) -> Self:
        if len({slot.slot_no for slot in self.slots}) != len(self.slots) or len(
            {slot.unit for slot in self.slots}
        ) != len(self.slots):
            raise ValueError("Duplicate slot or learning unit")
        return self


class Choice(LlmModel):
    choice_id: Identifier
    text: ShortText


class RubricCriterion(LlmModel):
    criterion_id: Identifier
    description: ShortText
    points: Annotated[int, Field(ge=1, le=3)]


class SubjectiveRubric(LlmModel):
    max_score: Annotated[int, Field(ge=3, le=3)]
    criteria: Annotated[JsonArray[RubricCriterion], Field(min_length=1, max_length=3)]
    example_answer: LongText

    @model_validator(mode="after")
    def total_points(self) -> Self:
        if (
            sum(item.points for item in self.criteria) != self.max_score
            or len({item.criterion_id for item in self.criteria}) != len(self.criteria)
            or len(self.model_dump_json()) > 8000
        ):
            raise ValueError("Invalid rubric points, identity or size")
        return self


class GeneratedItem(LlmModel):
    slot_no: SlotNumber
    question: QuestionText
    explanation: LongText
    claim_ids: Annotated[JsonArray[Identifier], Field(min_length=1, max_length=8)]
    self_check_passed: bool

    @model_validator(mode="after")
    def checked_item(self) -> Self:
        if not self.self_check_passed or len(set(self.claim_ids)) != len(self.claim_ids):
            raise ValueError("Self-check or evidence references invalid")
        return self


class GeneratedMcq(GeneratedItem):
    format: Literal["MCQ"]
    choices: Annotated[JsonArray[Choice], Field(min_length=4, max_length=4)]
    correct_choice_id: Identifier

    @model_validator(mode="after")
    def single_answer(self) -> Self:
        ids = {choice.choice_id for choice in self.choices}
        texts = {" ".join(choice.text.split()) for choice in self.choices}
        if len(ids) != 4 or len(texts) != 4 or self.correct_choice_id not in ids:
            raise ValueError("Four distinct choices and one answer required")
        return self


class GeneratedSubjective(GeneratedItem):
    format: Literal["SUBJECTIVE"]
    rubric: SubjectiveRubric


Item = Annotated[GeneratedMcq | GeneratedSubjective, Field(discriminator="format")]
_ITEM_ADAPTER = TypeAdapter(Item)


def validate_slot_item(slot: GenerationSlot, value: object) -> Item:
    if isinstance(value, GeneratedItem):
        value = value.model_dump(mode="json")
    item = _ITEM_ADAPTER.validate_python(value)
    if (
        item.slot_no != slot.slot_no
        or item.format != slot.recipe.format
        or not set(item.claim_ids) <= {context.claim.claim_id for context in slot.claims}
    ):
        raise ValueError("Item does not match slot or allowed evidence")
    return item


class SubjectiveGradingRequest(LlmRequest):
    purpose: Literal["SUBJECTIVE_GRADING"]
    item_id: UUID
    response_id: UUID
    unit: LearningUnitKey
    question: GeneratedSubjective
    claims: Annotated[JsonArray[ClaimContext], Field(min_length=1, max_length=8)]
    answer: QuestionText

    @model_validator(mode="after")
    def original_context(self) -> Self:
        _check_claims(self.unit, self.claims)
        if not set(self.question.claim_ids) <= {item.claim.claim_id for item in self.claims}:
            raise ValueError("Question refers to unavailable evidence")
        if len(self.answer.encode("utf-8")) > 16 * 1024:
            raise ValueError("Answer too large")
        return self


class TokenUsage(LlmModel):
    model_config = ConfigDict(revalidate_instances="always")

    input_tokens: Annotated[int, Field(ge=0, le=2**63 - 1)]
    output_tokens: Annotated[int, Field(ge=0, le=2**63 - 1)]


class SlotFailure(LlmModel):
    slot_no: SlotNumber
    code: Literal["INVALID_ITEM", "MISSING_ITEM"]


class GenerationResult(LlmModel):
    items: JsonArray[Item]
    failures: JsonArray[SlotFailure]
    usage: TokenUsage | None


class _GenerationEnvelope(LlmModel):
    schema_version: Annotated[int, Field(ge=1, le=1)]
    items: Annotated[JsonArray[dict[str, object]], Field(max_length=4)]


class CriterionAssessment(LlmModel):
    model_config = ConfigDict(revalidate_instances="always")

    criterion_id: Identifier
    awarded_points: Annotated[int, Field(ge=0, le=3)]
    feedback: ShortText


class GradingOutput(LlmModel):
    model_config = ConfigDict(revalidate_instances="always")

    schema_version: Annotated[int, Field(ge=1, le=1)]
    status: Literal["GRADED", "UNCERTAIN"]
    score: Annotated[int, Field(ge=0, le=3)] | None
    assessments: Annotated[JsonArray[CriterionAssessment], Field(max_length=3)]
    feedback: LongText
    error_claims: Annotated[JsonArray[ShortText], Field(max_length=8)]
    uncertainty_reason: ShortText | None

    @model_validator(mode="after")
    def score_or_uncertainty(self) -> Self:
        if self.status == "GRADED":
            if self.score is None or self.uncertainty_reason is not None:
                raise ValueError("A graded result requires a score")
        elif self.score is not None or self.assessments or self.uncertainty_reason is None:
            raise ValueError("Uncertain grading must not award points")
        if len({item.criterion_id for item in self.assessments}) != len(self.assessments):
            raise ValueError("Duplicate rubric assessment")
        return self


class GradingResult(LlmModel):
    model_config = ConfigDict(revalidate_instances="always")

    output: GradingOutput
    usage: TokenUsage | None


def _output_document(raw: bytes) -> dict:
    if not isinstance(raw, bytes):
        raise LearningLlmError("INVALID_OUTPUT")
    try:
        return decode_json_object(raw, MAX_LLM_OUTPUT_BYTES, allow_floats=True)
    except JsonInputError as error:
        code = "OUTPUT_TOO_LARGE" if error.code == "INPUT_TOO_LARGE" else "INVALID_OUTPUT"
        raise LearningLlmError(code) from None


def validate_generation_output(
    request: QuizGenerationRequest, raw: bytes, *, usage: TokenUsage | None = None
) -> GenerationResult:
    try:
        envelope = _GenerationEnvelope.model_validate(_output_document(raw))
        requested = {slot.slot_no: slot for slot in request.slots}
        raw_items = {}
        for item in envelope.items:
            number = item.get("slot_no")
            if type(number) is not int or number not in requested or number in raw_items:
                raise ValueError("Ambiguous or unknown slot")
            raw_items[number] = item
    except ValidationError, ValueError:
        raise LearningLlmError("INVALID_OUTPUT") from None

    items = []
    failures = []
    for slot in request.slots:
        if slot.slot_no not in raw_items:
            failures.append(SlotFailure(slot_no=slot.slot_no, code="MISSING_ITEM"))
            continue
        try:
            item = validate_slot_item(slot, raw_items[slot.slot_no])
        except ValidationError, ValueError:
            failures.append(SlotFailure(slot_no=slot.slot_no, code="INVALID_ITEM"))
            continue
        items.append(item)
    return GenerationResult(items=items, failures=failures, usage=usage)


def validate_grading_output(
    request: SubjectiveGradingRequest, raw: bytes, *, usage: TokenUsage | None = None
) -> GradingResult:
    return validate_grading_result(request, {"output": _output_document(raw), "usage": usage})


def validate_grading_result(request: SubjectiveGradingRequest, value: object) -> GradingResult:
    try:
        result = GradingResult.model_validate(value)
        output = result.output
        if output.status == "GRADED":
            criteria = {item.criterion_id: item.points for item in request.question.rubric.criteria}
            if (
                set(criteria) != {item.criterion_id for item in output.assessments}
                or any(
                    item.awarded_points > criteria[item.criterion_id] for item in output.assessments
                )
                or sum(item.awarded_points for item in output.assessments) != output.score
            ):
                raise ValueError("Grade does not match original rubric")
    except ValidationError, ValueError:
        raise LearningLlmError("INVALID_OUTPUT") from None
    return result


@runtime_checkable
class LearningLlmClient(Protocol):
    async def generate_quiz(self, request: QuizGenerationRequest) -> GenerationResult: ...

    async def grade_subjective(self, request: SubjectiveGradingRequest) -> GradingResult: ...
