import pytest
from learning_llm_helpers import generated_item, slot
from sqlalchemy.orm import Session

from personal_learning_app.learning_llm import GeneratedMcq, validate_slot_item
from personal_learning_app.learning_models import QuizSlot
from personal_learning_app.quiz_item_storage import ensure_generation_slots, store_generated_item


@pytest.mark.parametrize("value", ["raw", "model", "copied"])
def test_shared_item_validation_rejects_invalid_answer_even_from_copied_model(value):
    data = generated_item()
    if value == "raw":
        data["correct_choice_id"] = "Z"
    elif value == "model":
        data = GeneratedMcq.model_validate(data)
    else:
        data = GeneratedMcq.model_validate(data).model_copy(update={"correct_choice_id": "Z"})
    if value == "model":
        assert validate_slot_item(slot(), data) == data
    else:
        with pytest.raises(ValueError):
            validate_slot_item(slot(), data)


@pytest.mark.parametrize("operation", ["slots", "item"])
@pytest.mark.parametrize("autobegin", [False, True])
def test_artifact_writes_require_explicit_transaction_before_database_access(operation, autobegin):
    with Session() as session:
        if autobegin:
            session.add(QuizSlot())
        with pytest.raises(RuntimeError, match="explicit Session.begin"):
            if operation == "slots":
                ensure_generation_slots(session, None)
            else:
                store_generated_item(
                    session, None, 1, {}, execution_token=None, recovery_epoch=None
                )
