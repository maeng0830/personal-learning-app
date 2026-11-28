import json
import logging
import sys

from personal_learning_app.logging import JsonFormatter


def test_exception_log_retains_stack_without_sensitive_values():
    secret = "private-password-and-knowledge"
    try:
        raise ValueError(secret)
    except ValueError:
        record = logging.LogRecord(
            "uvicorn.error",
            logging.ERROR,
            __file__,
            0,
            "Exception in ASGI application",
            (),
            sys.exc_info(),
        )

    encoded = JsonFormatter().format(record)
    fields = json.loads(encoded)
    assert fields["exception_type"] == "ValueError"
    assert fields["stack"][-1]["file"] == __file__
    assert fields["stack"][-1]["function"] == (
        "test_exception_log_retains_stack_without_sensitive_values"
    )
    assert fields["stack"][-1]["line"] > 0
    assert set(fields["stack"][-1]) == {"file", "line", "function"}
    assert secret not in encoded


def test_request_log_preserves_allowed_fields():
    record = logging.getLogger(__name__).makeRecord(
        __name__,
        logging.INFO,
        __file__,
        0,
        "request_completed",
        (),
        None,
        extra={
            "request_id": "test-id",
            "status_code": 200,
            "error_code": "CSRF_REJECTED",
            "authorization": "private-token",
        },
    )

    fields = json.loads(JsonFormatter().format(record))
    assert fields["event"] == "request_completed"
    assert fields["request_id"] == "test-id"
    assert fields["status_code"] == 200
    assert fields["error_code"] == "CSRF_REJECTED"
    assert "exception_type" not in fields
    assert "stack" not in fields
    assert "authorization" not in fields
