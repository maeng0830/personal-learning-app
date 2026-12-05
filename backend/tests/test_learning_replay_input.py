from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from personal_learning_app.learning_replay_storage import (
    _request_learning_replay,
    _require_learning_replay,
    claim_learning_replay,
    prepare_replay_restore,
    release_learning_replay,
    renew_learning_replay,
)


@pytest.mark.parametrize(
    "operation", ["request", "require", "restore", "claim", "renew", "release"]
)
def test_replay_writes_require_explicit_root_transaction(operation):
    with Session(create_engine("sqlite://")) as session:
        with pytest.raises(RuntimeError, match="explicit"):
            if operation == "request":
                _request_learning_replay(session)
            elif operation == "require":
                _require_learning_replay(session, 1)
            elif operation == "restore":
                prepare_replay_restore(session)
            elif operation == "claim":
                claim_learning_replay(session, uuid4())
            elif operation == "renew":
                renew_learning_replay(session, None)
            else:
                release_learning_replay(session, None)
