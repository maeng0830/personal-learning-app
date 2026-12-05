import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from personal_learning_app.learning_replay_storage import (
    _request_learning_replay,
    _require_learning_replay,
    prepare_replay_restore,
)


@pytest.mark.parametrize("operation", ["request", "require", "restore"])
def test_replay_writes_require_explicit_root_transaction(operation):
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            if operation == "request":
                _request_learning_replay(session)
            elif operation == "require":
                _require_learning_replay(session, 1)
            else:
                prepare_replay_restore(session)
