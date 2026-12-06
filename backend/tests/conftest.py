from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from personal_learning_app.main import create_app
from personal_learning_app.settings import Settings


@pytest.fixture
def frontend_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<html lang="ko"><div id="root"></div></html>')
    (dist / "assets" / "app.js").write_text("export {}")
    return dist


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        app_env="test",
        db_host="127.0.0.1",
        db_port=1,
        app_db_password="unit-test-password",
        knowledge_export_dir=tmp_path,
    )


@pytest.fixture
def client(settings: Settings, frontend_dist: Path):
    with TestClient(
        create_app(settings, frontend_dist, start_worker=False), base_url="http://localhost"
    ) as client:
        yield client
