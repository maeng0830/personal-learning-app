import asyncio
import json

import httpx2
import pytest

from personal_learning_app import openai_client as client

KEY = "sk-fake-catalog"
ROW = dict(id="gpt-6-luna", object="model", created=100, owned_by="openai")


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [ROW, ROW],
        [ROW, {}],
        [ROW | {"shutdown_date": "yesterday"}],
        [ROW | {"created": True}],
        [ROW | {"id": " model"}],
    ],
)
def test_reject_invalid_or_partial_list(rows):
    with pytest.raises(ValueError):
        client.parse_models(json.dumps(dict(object="list", data=rows)).encode())


@pytest.mark.parametrize(
    "code,error",
    [
        (200, None),
        (401, "ACCESS_DENIED"),
        (403, "ACCESS_DENIED"),
        (302, "PROVIDER_ERROR"),
        (500, "PROVIDER_ERROR"),
    ],
)
def test_models_request_is_explicit_and_sends_no_learning_data(monkeypatch, code, error):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx2.Response(code, json=dict(object="list", data=[ROW]))

    make = client._client
    monkeypatch.setattr(
        client, "_client", lambda timeout: make(timeout, httpx2.MockTransport(handler))
    )
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.delenv("OPENAI_EXECUTION_APPROVAL", raising=False)
    assert asyncio.run(client.list_models(KEY)) == (None, "DISABLED")
    assert not calls
    monkeypatch.setenv("OPENAI_EXECUTION_APPROVAL", "count-cost-risk-data-and-paid-approved")
    assert asyncio.run(client.list_models(KEY)) == (None if error else {ROW["id"]: None}, error)
    (request,) = calls
    assert request.method == "GET" and str(request.url) == "https://api.openai.com/v1/models"
    assert not request.content and request.headers["Authorization"] == "Bearer " + KEY


def test_reject_partial_page_and_preserve_shutdown_date():
    listing = dict(object="list", data=[ROW | {"shutdown_date": "2030-04-05"}])
    assert client.parse_models(json.dumps(listing).encode()) == {ROW["id"]: "2030-04-05"}
    with pytest.raises(ValueError):
        client.parse_models(json.dumps(listing | {"has_more": True}).encode())
