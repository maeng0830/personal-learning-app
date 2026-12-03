from uuid import UUID

from learning_llm_helpers import context, slot

from personal_learning_app.learning import V1_PARAMETERS
from personal_learning_app.learning_llm import ClaimContext, GenerationSlot
from personal_learning_app.quiz import GenerationPlan


def generation_plan(now, *, count=1, import_id=None, claims=None, subjective=False):
    template = slot(subjective=subjective)
    original = context()
    slots = []
    for number in range(1, count + 1):
        vault = original.vault_id if number == 1 else f"vault:plan:{number}"
        slots.append(
            GenerationSlot(
                slot_no=number,
                unit=template.unit.model_copy(update={"vault_id": vault}),
                recipe=template.recipe,
                item_estimated_b=template.item_estimated_b,
                claims=tuple(
                    ClaimContext(
                        vault_id=vault,
                        import_id=import_id or UUID(int=100),
                        claim=claim,
                    )
                    for claim in (claims if claims is not None else (original.claim,))
                ),
            )
        )
    return GenerationPlan(
        schema_version=1,
        execution_backend="SCRIPTED",
        selected_at=now,
        prompt_version="quiz-v1",
        parameters=V1_PARAMETERS,
        slots=slots,
    )
