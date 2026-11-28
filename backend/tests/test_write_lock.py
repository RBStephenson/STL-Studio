"""
Tests for the app-wide library write lock (#324, Phase 2a).

Covers the safety properties Phase 2 apply depends on: mutual exclusion between
scan and apply/undo, the crash-visible persisted marker, and LibraryBusy on
contention.
"""
import json
from pathlib import Path

import pytest

from app.config import settings
from app.services import write_lock
from app.services.reorganize_apply import undo_log_path
from app.services.write_lock import LibraryBusy

# Bound at import time, before conftest's autouse fixture redirects
# write_lock._fallback_dir for each test, so the production fallback stays
# testable (STUDIO-466).
from app.services.write_lock import _fallback_dir as production_fallback_dir

A_MANIFEST_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """Point the lock's data dir at a temp file-backed DB url so marker writes
    land somewhere inspectable (the test DB is in-memory otherwise)."""
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/stl.db")
    return tmp_path


def test_marker_written_while_held_and_cleared_after(data_dir):
    marker = data_dir / "reorg.lock"
    assert not marker.exists()
    with write_lock.library_write("apply"):
        assert marker.exists()
        body = json.loads(marker.read_text())
        assert body["operation"] == "apply"
        assert "started_at" in body and "pid" in body
    # Released → marker gone, no stale recovery state.
    assert not marker.exists()
    assert write_lock.current_operation() is None


def test_scan_lock_blocks_apply(data_dir):
    assert write_lock.try_acquire_for_scan() is True
    try:
        # A scan holds the lock — apply must refuse rather than race it.
        with pytest.raises(LibraryBusy):
            with write_lock.library_write("apply"):
                pass
    finally:
        write_lock.release_scan()
    # Once the scan releases, apply can proceed.
    with write_lock.library_write("apply"):
        pass


def test_apply_blocks_scan(data_dir):
    with write_lock.library_write("apply"):
        assert write_lock.try_acquire_for_scan() is False
    # Lock freed after the apply block.
    assert write_lock.try_acquire_for_scan() is True
    write_lock.release_scan()


def test_stale_marker_detected_after_crash(data_dir):
    """A marker present while the lock is NOT held models a crashed apply — the
    persisted file outlives the in-memory lock, so recovery can detect it."""
    marker = data_dir / "reorg.lock"
    marker.write_text(json.dumps({"operation": "apply", "pid": 999, "started_at": "x"}))
    op = write_lock.current_operation()
    assert op is not None and op["operation"] == "apply"


def test_lock_released_on_exception(data_dir):
    with pytest.raises(ValueError):
        with write_lock.library_write("apply"):
            raise ValueError("boom")
    # Marker cleared and lock free despite the error.
    assert write_lock.current_operation() is None
    assert write_lock.try_acquire_for_scan() is True
    write_lock.release_scan()


# ---------------------------------------------------------------------------
# In-memory DB fallback directory (STUDIO-466)
# ---------------------------------------------------------------------------

@pytest.fixture
def in_memory_db_in_scratch_cwd(tmp_path, monkeypatch):
    """An in-memory DB url, run from a scratch working directory so a write
    that leaked to the cwd would be visible."""
    monkeypatch.setattr(settings, "database_url", "sqlite:///:memory:")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return cwd


def test_production_fallback_is_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert production_fallback_dir().resolve() == tmp_path.resolve()


def test_in_memory_db_keeps_undo_log_and_marker_out_of_the_cwd(
    in_memory_db_in_scratch_cwd, tmp_path
):
    cwd = in_memory_db_in_scratch_cwd

    log = undo_log_path(A_MANIFEST_ID)
    log.write_text("{}\n", encoding="utf-8")
    with write_lock.library_write("apply"):
        marker = write_lock.data_dir() / "reorg.lock"
        assert marker.exists()

    fallback = write_lock.data_dir().resolve()
    assert log.parent == fallback
    assert fallback != cwd.resolve()
    # Not the test's own tmp_path either: reorganize tests use that as a
    # library root, so an undo log must not appear inside it.
    assert not fallback.is_relative_to(tmp_path.resolve())
    assert list(cwd.iterdir()) == []


def test_file_backed_db_still_uses_the_db_directory(data_dir):
    assert write_lock.data_dir() == Path(data_dir)
    assert undo_log_path(A_MANIFEST_ID).parent == Path(data_dir).resolve()
