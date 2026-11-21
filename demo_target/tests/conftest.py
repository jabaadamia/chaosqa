from __future__ import annotations

from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

DEMO_TARGET_DIR = Path(__file__).resolve().parents[1]
if str(DEMO_TARGET_DIR) not in sys.path:
    sys.path.insert(0, str(DEMO_TARGET_DIR))

import app as demo_app  # noqa: E402


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_file = tmp_path / "test_storefront.db"
    monkeypatch.setenv("DEMO_TARGET_DB_PATH", str(db_file))
    demo_app.reset_database()
    with TestClient(demo_app.app) as test_client:
        yield test_client
