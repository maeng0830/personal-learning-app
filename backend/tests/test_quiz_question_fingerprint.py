from copy import deepcopy

import pytest
from learning_llm_helpers import generated_item

from personal_learning_app.quiz_generation_finalization import question_fingerprint


@pytest.mark.parametrize("change", ["whitespace", "unicode", "choices", "metadata"])
def test_fingerprint_ignores_presentation_and_answer_metadata(change):
    original = generated_item()
    original["question"] = "API 동작을 설명하세요"
    value = deepcopy(original)
    if change == "whitespace":
        value["question"] = "  api\n동작을\t설명하세요  "
    elif change == "unicode":
        value["question"] = "ＡＰＩ 동작을 설명하세요"
    elif change == "choices":
        value["choices"].reverse()
        for n, choice in enumerate(value["choices"]):
            choice["choice_id"] = f"new:{n}"
    else:
        value.update(slot_no=2, correct_choice_id="B", explanation="다른 해설", claim_ids=[])
    assert question_fingerprint(value) == question_fingerprint(original)


@pytest.mark.parametrize("change", ["question", "choices", "subjective"])
def test_fingerprint_distinguishes_question_and_choice_content(change):
    original = generated_item()
    value = deepcopy(original)
    if change == "question":
        value["question"] += " 추가 조건"
    elif change == "choices":
        value["choices"][0]["text"] += " 다른 보기"
    else:
        value = generated_item(subjective=True)
    assert question_fingerprint(value) != question_fingerprint(original)
