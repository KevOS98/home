from __future__ import annotations

import importlib
from pathlib import Path
import sys
import tempfile
from collections.abc import Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
COACH_MCP_DIR = REPO_ROOT / "services" / "coach-mcp"
SHARED_DIR = REPO_ROOT / "shared"

for path_entry in (str(COACH_MCP_DIR), str(SHARED_DIR)):
    if path_entry not in sys.path:
        sys.path.insert(0, path_entry)


@pytest.fixture
def temp_db_dir() -> Iterator[Path]:
    """Provide an isolated temporary directory under /tmp for SQLite test DBs."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="coach-test-") as tmpdir:
        yield Path(tmpdir)


@pytest.fixture
def temp_db_path(temp_db_dir: Path) -> Path:
    """Provide a temporary SQLite coach.db file path under /tmp."""
    return temp_db_dir / "coach.db"


@pytest.fixture
def coach_db(temp_db_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Initialize a fresh SQLite coach.db and return the db module."""
    import db

    monkeypatch.setattr(db, "DB_PATH", str(temp_db_path))
    db.init_db()
    return db


@pytest.fixture
def coach_server(temp_db_dir: Path, monkeypatch: pytest.MonkeyPatch):
    """Load coach-mcp server against isolated /tmp SQLite DBs for coach and OAuth."""
    coach_path = temp_db_dir / "coach.db"
    oauth_path = temp_db_dir / "oauth.db"

    monkeypatch.setenv("COACH_DB_PATH", str(coach_path))
    monkeypatch.setenv("OAUTH_DB_PATH", str(oauth_path))
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://coach.test")
    monkeypatch.setenv("OAUTH_ADMIN_PASSWORD", "test-pass")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-bearer")

    import db

    importlib.reload(db)
    if "server" in sys.modules:
        server = importlib.reload(sys.modules["server"])
    else:
        import server  # type: ignore[import-not-found]
    return server
