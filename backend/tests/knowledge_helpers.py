import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

from personal_learning_app.knowledge import ExportScope

EXAMPLES = Path(__file__).resolve().parents[2] / "docs" / "examples" / "knowledge-sync"
NOW = datetime(2026, 11, 29, 1, tzinfo=UTC)
SCOPE = ExportScope(
    scope_key="knowledge",
    vault_id="vault:demo",
    scope_id="scope:demo:states",
    relative_dir="spring-tx",
)


def assert_error(response, status, code):
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]


def example_document(name="knowledge-r42"):
    return json.loads((EXAMPLES / f"{name}.json").read_bytes())


def encoded_export(document):
    raw = json.dumps(document, ensure_ascii=False).encode("utf-8")
    return raw, metadata_for(raw, document["manifest_id"])


def metadata_for(raw, manifest_id="knowledge-r42"):
    return json.dumps(
        {
            "metadata_schema_version": 1,
            "manifest_id": manifest_id,
            "manifest_sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    ).encode("utf-8")
