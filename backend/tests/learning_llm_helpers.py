import json
from uuid import UUID

from knowledge_helpers import example_document

from personal_learning_app.knowledge import Claim
from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_llm import (
    ClaimContext,
    GeneratedSubjective,
    GenerationSlot,
    QuizGenerationRequest,
    SubjectiveGradingRequest,
)


def context():
    document = example_document()
    return ClaimContext(
        vault_id=document["vault_id"],
        import_id=UUID(int=100),
        claim=Claim.model_validate(document["claims"][0]),
    )


def slot(number=1, *, subjective=False):
    evidence = context()
    objective = "UNDERSTAND" if subjective else "RECALL"
    return GenerationSlot(
        slot_no=number,
        unit=LearningUnitKey(
            vault_id=evidence.vault_id, concept_id=evidence.claim.concept_id, objective=objective
        ),
        recipe=RecipeKey(
            prior_version="recipe-prior-v1",
            format="SUBJECTIVE" if subjective else "MCQ",
            objective=objective,
            reasoning_depth=1,
            context_complexity=1,
        ),
        item_estimated_b=0.0,
        claims=(evidence,),
    )


def generation_request(*slots, request_id=None):
    return QuizGenerationRequest(
        schema_version=1,
        request_id=request_id if request_id is not None else UUID(int=1),
        purpose="QUIZ_GENERATION",
        prompt_version="quiz-v1",
        slots=slots or (slot(),),
    )


def generated_item(number=1, *, subjective=False, question=None):
    result = {
        "slot_no": number,
        "format": "SUBJECTIVE" if subjective else "MCQ",
        "question": "개발용 가상 질문입니다." if question is None else question,
        "explanation": "개발용 가상 해설입니다.",
        "claim_ids": [context().claim.claim_id],
        "self_check_passed": True,
    }
    if subjective:
        result["rubric"] = {
            "max_score": 3,
            "criteria": [
                {"criterion_id": f"point:{n}", "description": f"가상 핵심 항목 {n}", "points": 1}
                for n in range(1, 4)
            ],
            "example_answer": "개발용 가상 정답 예시입니다.",
        }
    else:
        result["choices"] = [{"choice_id": name, "text": f"개발용 보기 {name}"} for name in "ABCD"]
        result["correct_choice_id"] = "A"
    return result


def generation_response(*items):
    return json.dumps({"schema_version": 1, "items": list(items)}, ensure_ascii=False).encode()


def grading_request():
    item = generated_item(subjective=True)
    return SubjectiveGradingRequest(
        schema_version=1,
        request_id=UUID(int=2),
        purpose="SUBJECTIVE_GRADING",
        prompt_version="grading-v1",
        item_id=UUID(int=10),
        response_id=UUID(int=20),
        unit=slot(subjective=True).unit,
        question=GeneratedSubjective.model_validate(item),
        claims=(context(),),
        answer="개발용 가상 학습자 답변입니다.",
    )


def grading_response(*, uncertain=False):
    return json.dumps(
        {
            "schema_version": 1,
            "status": "UNCERTAIN" if uncertain else "GRADED",
            "score": None if uncertain else 2,
            "assessments": []
            if uncertain
            else [
                {
                    "criterion_id": f"point:{n}",
                    "awarded_points": 1 if n < 3 else 0,
                    "feedback": "개발용 가상 항목 피드백입니다.",
                }
                for n in range(1, 4)
            ],
            "feedback": "개발용 가상 피드백입니다.",
            "error_claims": [],
            "uncertainty_reason": "개발용 불확실 시나리오입니다." if uncertain else None,
        },
        ensure_ascii=False,
    ).encode()
