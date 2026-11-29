import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from personal_learning_app.api.auth import read_json, require_origin
from personal_learning_app.auth import AuthError


def request_with_body(chunks, headers):
    messages = iter(
        [
            {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
            for index, chunk in enumerate(chunks)
        ]
    )

    async def receive():
        return next(messages)

    app = SimpleNamespace(
        state=SimpleNamespace(settings=SimpleNamespace(app_origin="http://localhost:18080"))
    )
    return Request({"type": "http", "headers": headers, "app": app}, receive)


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"content-type", b"text/plain")],
        [(b"content-type", b"application/x-www-form-urlencoded")],
    ],
)
def test_auth_requires_json_content_type(headers):
    with pytest.raises(AuthError) as error:
        asyncio.run(read_json(request_with_body([b"{}"], headers)))
    assert error.value.status == 415


@pytest.mark.parametrize("length", [None, b"1", b"4096"])
def test_stream_limit_does_not_trust_missing_or_incorrect_content_length(length):
    headers = [(b"content-type", b"application/json")]
    if length is not None:
        headers.append((b"content-length", length))
    with pytest.raises(AuthError) as error:
        asyncio.run(read_json(request_with_body([b" " * 4000, b" " * 97], headers)))
    assert error.value.status == 413


@pytest.mark.parametrize(
    "body",
    [
        b"[]",
        b"null",
        b"{",
        b"\xff",
        b"[" * 2000,
        b'{"password":"private-first","password":"private-second"}',
        b'{"nested":{"enabled":true,"enabled":false}}',
    ],
)
def test_invalid_json_errors_do_not_include_body(body):
    with pytest.raises(AuthError) as error:
        asyncio.run(read_json(request_with_body([body], [(b"content-type", b"application/json")])))
    assert error.value.status == 422
    assert error.value.code == "INVALID_INPUT"


def test_limit_accepts_exactly_4096_bytes():
    body = b"{}" + b" " * 4094
    assert (
        asyncio.run(read_json(request_with_body([body], [(b"content-type", b"application/json")])))
        == {}
    )


@pytest.mark.parametrize(
    "origins",
    [
        [],
        [b"null"],
        [b"http://127.0.0.1:18080"],
        [b"http://localhost:18081"],
        [b"https://localhost:18080"],
        [b"http://localhost:18080", b"http://localhost:18080"],
    ],
)
def test_origin_is_required_exactly_once_and_must_match(origins):
    request = request_with_body([b"{}"], [(b"origin", origin) for origin in origins])
    with pytest.raises(AuthError) as error:
        require_origin(request)
    assert error.value.status == 403
