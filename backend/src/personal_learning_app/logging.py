import json
import logging
import logging.config
import traceback
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        fields = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        for name in ("request_id", "path", "status_code", "duration_ms", "error_code"):
            if hasattr(record, name):
                fields[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0] is not None:
            fields["exception_type"] = record.exc_info[0].__name__
            fields["stack"] = (
                [
                    {
                        "file": frame.f_code.co_filename,
                        "line": line,
                        "function": frame.f_code.co_name,
                    }
                    for frame, line in traceback.walk_tb(record.exc_info[2])
                ]
                if record.exc_info[2] is not None
                else []
            )
        # 예외 메시지·지역변수·소스 본문·요청 body·헤더는 직렬화하지 않습니다.
        return json.dumps(fields, ensure_ascii=False)


def configure_logging() -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"json": {"()": JsonFormatter}},
            "handlers": {
                "stdout": {
                    "class": "logging.StreamHandler",
                    "formatter": "json",
                    "stream": "ext://sys.stdout",
                }
            },
            "root": {"level": "INFO", "handlers": ["stdout"]},
            "loggers": {
                "uvicorn": {"handlers": ["stdout"], "propagate": False},
                "uvicorn.error": {"handlers": ["stdout"], "propagate": False},
                "uvicorn.access": {"handlers": [], "propagate": False},
            },
        }
    )
