"""
Shared fixtures for all tests.

Sets DATABASE_URL *before* any app module is imported so Settings() and
create_engine() both pick up the test value.
"""
import os
import threading

# Must happen before any app import
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import pytest
from pathlib import Path
from app.utils import utcnow
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from fastapi.testclient import TestClient

from app.database import Base, get_db
from app.main import app
from app.models import Creator, Model, STLFile, VariantGroup


# ---------------------------------------------------------------------------
# DB + client fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _isolate_data_dir_fallback(tmp_path_factory, monkeypatch):
    """Send write_lock's in-memory-DB fallback directory to a per-test temp dir.

    The test DB is in-memory, so ``write_lock.data_dir()`` falls back to the
    current working directory, and every test that wrote a reorganize undo log
    or apply marker left it in backend/ (3,053 files by STUDIO-466). This
    redirects only that fallback; a test that sets a file-backed
    ``database_url`` still gets the DB's own directory.

    A dedicated directory, not the test's ``tmp_path``: reorganize tests use
    ``tmp_path`` as a library root, and an undo log appearing there would
    change what they see. Created on first use only, so tests that never
    reach the fallback pay nothing. Locked because apply jobs can reach it
    from a background thread.
    """
    from app.services import write_lock

    created: list[Path] = []
    lock = threading.Lock()

    def per_test_fallback_dir() -> Path:
        with lock:
            if not created:
                created.append(tmp_path_factory.mktemp("data_dir_fallback"))
            return created[0]

    monkeypatch.setattr(write_lock, "_fallback_dir", per_test_fallback_dir)


@pytest.fixture()
def test_engine():
    # One in-memory connection shared by every thread (StaticPool), so a
    # background worker and the test or request thread see the same data.
    # The cost: that connection must never be used by two threads at the same
    # instant. Simultaneous reads corrupt each other (sqlite3.InterfaceError,
    # empty or garbled rows), the likely cause of the STUDIO-465 flake. A test that
    # hits the API while a worker is running should first wait on an Event set
    # once the worker has finished its DB reads (see
    # test_single_flight_409_while_running).
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture()
def db(test_engine, monkeypatch):
    Session = sessionmaker(bind=test_engine)

    # Patch every module that holds a direct reference to engine / SessionLocal,
    # so startup events (_migrate_schema, _seed_tag_index) use the test DB.
    import app.database as db_module
    import app.main as main_module
    import app.routers.imports as imports_module

    monkeypatch.setattr(db_module, "engine", test_engine)
    monkeypatch.setattr(db_module, "SessionLocal", Session)
    monkeypatch.setattr(main_module, "engine", test_engine)
    # app.main itself opens sessions via a module-level `from app.database
    # import SessionLocal` (_backfill_missing_variant_groups, _seed_tag_index,
    # _apply_persisted_log_level, _apply_persistent_diagnostics — all startup
    # lifespan steps) — that name was bound at import time, so patching
    # app.database.SessionLocal alone doesn't reach it. Without this, every
    # test using the `client` fixture silently ran those startup steps against
    # a stray, disconnected in-memory DB with no tables, swallowed by their own
    # try/except and logged as "Failed to backfill missing variant groups" /
    # "no such table" noise on every single test (STUDIO-377 follow-up).
    monkeypatch.setattr(main_module, "SessionLocal", Session)
    # import_apply's background job (app/routers/imports.py) opens its own
    # session via a module-level `from app.database import SessionLocal` —
    # that name was bound at import time, so patching app.database.SessionLocal
    # alone doesn't reach it; the job would otherwise run against a stray,
    # disconnected in-memory DB instead of this test's engine.
    monkeypatch.setattr(imports_module, "SessionLocal", Session)

    session = Session()
    yield session
    session.close()


@pytest.fixture()
def client(db):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    # base_url must look local: the CSRF middleware (#213) rejects writes
    # whose Host header isn't localhost (TestClient defaults to "testserver").
    with TestClient(app, base_url="http://localhost") as c:
        yield c
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------

def make_creator(db, name="Test Creator") -> Creator:
    c = Creator(name=name)
    db.add(c)
    db.flush()
    return c


def set_reorganize_enabled(db, enabled: bool) -> None:
    """Set the `reorganize_enabled` feature-flag app-setting for tests.

    Replaces the old `monkeypatch.setattr(settings, "reorganize_write_enabled")`
    now that the write gate reads the DB flag."""
    from app.models import AppSetting
    row = db.get(AppSetting, "reorganize_enabled")
    if row is None:
        db.add(AppSetting(key="reorganize_enabled", value=enabled))
    else:
        row.value = enabled
    db.commit()


def set_installer_enabled(db, enabled: bool) -> None:
    """Set the `installer_enabled` feature-flag app-setting for tests
    (STUDIO-101/387)."""
    from app.models import AppSetting
    row = db.get(AppSetting, "installer_enabled")
    if row is None:
        db.add(AppSetting(key="installer_enabled", value=enabled))
    else:
        row.value = enabled
    db.commit()


def make_model(
    db,
    creator: Creator,
    name: str = "Test Model",
    character: str | None = None,
    thumbnail_path: str | None = None,
    needs_review: bool = False,
    tags: list | None = None,
    description: str | None = None,
) -> Model:
    m = Model(
        name=name,
        folder_path=f"/tmp/models/{creator.name}/{name}",
        creator_id=creator.id,
        character=character,
        thumbnail_path=thumbnail_path,
        needs_review=needs_review,
        description=description,
        tags=tags or [],
        auto_tags=[],
        created_at=utcnow(),
        updated_at=utcnow(),
    )
    db.add(m)
    db.flush()
    return m


def make_variant_group(
    db,
    creator: Creator,
    members: list[Model],
    label: str = "Group",
    source: str = "auto",
    rep: Model | None = None,
    heuristic_rep: bool = False,
) -> VariantGroup:
    """Durably group `members` (#678 Phase 3+: variant_group_id is the sole
    grouping key — a plain `character` value never collapses at the read path
    on its own). Mirrors what a scan's `grouping.regroup_creator` pass, or a
    manual merge, leaves behind.

    Defaults to `members[0]` as the designated rep; pass `heuristic_rep=True`
    to leave `rep_model_id` unset so `_rep_order`'s thumbnail/favorite/queued
    heuristic decides instead (for tests of that heuristic itself)."""
    g = VariantGroup(creator_id=creator.id, label=label, source=source)
    db.add(g)
    db.flush()
    for m in members:
        m.variant_group_id = g.id
    if not heuristic_rep:
        g.rep_model_id = (rep or members[0]).id
    db.flush()
    return g


def make_stl_file(
    db,
    model: Model,
    filename: str = "test.stl",
    part_type: str | None = None,
    path: str | None = None,
) -> STLFile:
    f = STLFile(
        model_id=model.id,
        path=path or f"/tmp/{filename}",
        filename=filename,
        size_bytes=1024,
        part_type=part_type,
    )
    db.add(f)
    db.flush()
    return f


# ---------------------------------------------------------------------------
# Host filesystem capability probes
# ---------------------------------------------------------------------------

def host_fs_is_case_sensitive(probe_dir: Path) -> bool:
    """Report whether `probe_dir`'s filesystem keeps case-distinct names apart.

    Probed rather than inferred from `sys.platform` (STUDIO-451). A platform
    branch gets two real hosts wrong in opposite directions: NTFS is
    case-insensitive by default but can be switched on per-directory, and macOS
    is case-insensitive by default despite being POSIX. So ask the filesystem
    the caller will actually write to, not the name of the operating system.

    Creates two case-variant directories under `probe_dir` and reports whether
    both survived. Idempotent, and it looks only for its own two names, so a
    `probe_dir` that already holds other entries still reads correctly.
    """
    upper = probe_dir / "CaseProbe"
    lower = probe_dir / "caseprobe"
    upper.mkdir(exist_ok=True)
    lower.mkdir(exist_ok=True)
    return {upper.name, lower.name} <= {p.name for p in probe_dir.iterdir()}


@pytest.fixture(scope="session")
def requires_case_sensitive_fs(tmp_path_factory):
    """Skip the requesting test unless pytest's temp tree is case-sensitive.

    For tests whose FIXTURE cannot be built on a case-insensitive host — two
    directories differing only by case collapse into one before the code under
    test ever runs, so the failure says nothing about the code.

    Anchored under `tmp_path_factory` because case-sensitivity is a
    per-directory flag on NTFS: probing anywhere else can disagree with the
    tree `tmp_path` actually hands the test. Session-scoped so the probe's
    filesystem I/O happens once per run rather than once per test.
    """
    if not host_fs_is_case_sensitive(tmp_path_factory.mktemp("case-probe")):
        pytest.skip(
            "host filesystem is case-insensitive: case-variant directory names "
            "collapse into one, so this test's fixture cannot be built here"
        )
