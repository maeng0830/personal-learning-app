"""크기와 JSON 객체의 구조를 검사하며 원문을 오류에 포함하지 않습니다."""

import json


class JsonInputError(ValueError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_number(value: str):
    raise ValueError("Non-integer JSON number")


def decode_json_object(raw: bytes, limit: int, *, allow_floats: bool = False) -> dict:
    if len(raw) > limit:
        raise JsonInputError("INPUT_TOO_LARGE")
    try:
        document = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_number,
            parse_float=float if allow_floats else _reject_number,
        )
        if not isinstance(document, dict):
            raise ValueError("JSON object required")
        pending = [document]
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                if "\x00" in value:
                    raise ValueError("NUL is forbidden")
                value.encode("utf-8")
            elif isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
    except ValueError, RecursionError:
        raise JsonInputError("INVALID_JSON") from None
    return document
