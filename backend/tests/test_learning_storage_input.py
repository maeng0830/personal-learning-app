import pytest
from sqlalchemy.orm import Session

from personal_learning_app.learning import LearningUnitKey, RecipeKey
from personal_learning_app.learning_models import LearningUnit
from personal_learning_app.learning_storage import ensure_generation_recipe, ensure_learning_unit


@pytest.mark.parametrize("autobegin", [False, True])
@pytest.mark.parametrize("operation", ["unit", "recipe"])
def test_registration_requires_explicit_caller_transaction_before_query(autobegin, operation):
    with Session() as session:
        if autobegin:
            session.add(LearningUnit(vault_id="vault:test", concept_id="concept:test"))
        with pytest.raises(RuntimeError, match="explicit Session.begin"):
            if operation == "unit":
                ensure_learning_unit(
                    session,
                    LearningUnitKey(
                        vault_id="vault:test", concept_id="concept:test", objective="RECALL"
                    ),
                )
            else:
                ensure_generation_recipe(
                    session,
                    RecipeKey(
                        prior_version="recipe-prior-v1",
                        format="MCQ",
                        objective="RECALL",
                        reasoning_depth=1,
                        context_complexity=1,
                    ),
                )
