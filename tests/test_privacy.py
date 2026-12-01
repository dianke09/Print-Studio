from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from hub.errors import HubError
from hub.library import LibraryService
from hub.privacy import PrivacyService
from hub.printing.service import PrintService
from hub.store import Store, now


@pytest.fixture
def private_store(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    with store.write() as db:
        for owner in ("local", "other"):
            db.execute(
                "INSERT INTO paired_devices VALUES (?, ?, ?, ?, ?, NULL)",
                (owner, owner, owner, now(), now()),
            )
    return store, PrivacyService(store)


def add_asset(store, name, *, owner="local", kind="original", library_kind=None, parent=None, mime="application/pdf"):
    temporary = store.temporary / uuid4().hex
    temporary.write_bytes(name.encode())
    with store.write() as db:
        return store.save_asset(
            db, owner, temporary, name=name, mime=mime, kind=kind, sensitive=True, page_count=1,
            warnings=[], parent=parent, library_kind=library_kind,
        )


def add_job(db, *, owner="local", state="Completed", preview=None, source=None, age=0):
    identifier = uuid4().hex
    created = (datetime.now(timezone.utc) - timedelta(days=age)).isoformat()
    db.execute(
        """INSERT INTO print_jobs (
           id, device_id, key, payload_hash, preview_id, printer_id, queue_name, spec_json,
           options_json, cap_version, ready_sha256, state, created_at, updated_at
        ) VALUES (?, ?, ?, 'payload', ?, 'printer', 'queue', '{}', '{}', 'v1', 'sha', ?, ?, ?)""",
        (identifier, owner, identifier, preview or uuid4().hex, state, created, created),
    )
    if source:
        db.execute("INSERT INTO print_job_sources VALUES (?, ?, 'source.pdf')", (identifier, source))
    db.execute(
        "INSERT INTO job_events (job_id, to_state, timestamp) VALUES (?, ?, ?)",
        (identifier, state, created),
    )
    return identifier


def test_temporary_cleanup_keeps_favorite_backing_and_leased_input_family(private_store):
    store, privacy = private_store
    favorite = add_asset(store, "favorite.pdf")
    backing = add_asset(store, "favorite-preview.pdf", kind="canonical", parent=favorite)
    first = add_asset(store, "first.pdf")
    second = add_asset(store, "second.pdf")
    leased_backing = add_asset(store, "second-preview.pdf", kind="canonical", parent=second)
    disposable = add_asset(store, "scratch.pdf")
    disposable_backing = add_asset(store, "scratch-preview.pdf", kind="canonical", parent=disposable)
    foreign = add_asset(store, "other.pdf", owner="other")
    LibraryService(store).favorite("local", favorite, True)
    task = uuid4().hex
    with store.write() as db:
        db.execute(
            """INSERT INTO asset_tasks (id, owner_id, source_asset_id, operation, state)
               VALUES (?, 'local', ?, 'pdf', 'Queued')""",
            (task, first),
        )
        db.executemany("INSERT INTO asset_task_inputs VALUES (?, ?, ?)", ((task, 1, first), (task, 2, second)))

    expected_bytes = len("scratch.pdf") + len("scratch-preview.pdf")
    assert privacy.summary("local") == {
        "temporaryFiles": 2, "temporaryBytes": expected_bytes,
        "photoFiles": 0, "photoBytes": 0, "historyItems": 0,
    }
    preview = privacy.cleanup("local", "temporary", True)
    assert preview == {"files": 2, "bytes": expected_bytes, "historyItems": 0, "skipped": 5, "dryRun": True}
    assert store.path(disposable).exists()
    assert privacy.cleanup("local", "temporary", False) == {**preview, "dryRun": False}
    assert not store.path(disposable).exists()
    assert not store.path(disposable_backing).exists()
    assert all(store.path(asset).exists() for asset in (favorite, backing, first, second, leased_backing, foreign))


def test_photo_cleanup_keeps_separate_pdf_works_and_an_active_print(private_store):
    store, privacy = private_store
    PrintService(store.database)
    protected = add_asset(store, "portrait.png", mime="image/png")
    protected_preview = add_asset(store, "portrait.pdf", kind="canonical", parent=protected)
    work = add_asset(store, "layout.pdf", kind="ready", library_kind="work", parent=protected)
    active = add_asset(store, "active.jpg", mime="image/jpeg")
    ready = add_asset(store, "print-ready.pdf", kind="ready", parent=active)
    disposable = add_asset(store, "listed.png", mime="image/png")
    mask = add_asset(store, "mask.png", kind="ready", parent=disposable, mime="image/png")
    pdf = add_asset(store, "unrelated.pdf")
    preview = uuid4().hex
    with store.write() as db:
        db.execute(
            "INSERT INTO print_previews VALUES (?, 'local', ?, ?, '{}', '{}', 'v1', ?)",
            (preview, active, ready, now() - 1),
        )
        add_job(db, state="Dispatching", preview=preview, source=active)

    result = privacy.cleanup("local", "photos", False)
    assert result["files"] == 2 and result["skipped"] == 4
    assert not store.path(disposable).exists()
    assert not store.path(mask).exists()
    assert all(store.path(asset).exists() for asset in (protected, protected_preview, work, active, ready, pdf))


def test_retained_tool_output_protects_all_needed_inputs(private_store):
    store, privacy = private_store
    first = add_asset(store, "first.jpg", mime="image/jpeg")
    second = add_asset(store, "second.jpg", mime="image/jpeg")
    output = add_asset(store, "scan.pdf", kind="ready", library_kind="work")
    LibraryService(store).favorite("local", output, True)
    task = uuid4().hex
    with store.write() as db:
        db.execute(
            """INSERT INTO asset_tasks (id, owner_id, source_asset_id, operation, state, result_asset_id)
               VALUES (?, 'local', ?, 'scan', 'Succeeded', ?)""",
            (task, first, output),
        )
        db.executemany("INSERT INTO asset_task_inputs VALUES (?, ?, ?)", ((task, 1, first), (task, 2, second)))
        db.execute("INSERT INTO asset_task_outputs VALUES (?, 1, ?)", (task, output))
    assert privacy.cleanup("local", "temporary", False)["skipped"] == 3
    assert all(store.path(asset).exists() for asset in (first, second, output))


def test_history_privacy_hides_terminal_jobs_but_keeps_idempotency(private_store):
    store, privacy = private_store
    printing = PrintService(store.database)
    local = add_asset(store, "local.pdf")
    other = add_asset(store, "other.pdf", owner="other")
    with store.write() as db:
        cleared = add_job(db, source=local)
        active = add_job(db, state="Queued", source=local)
        older = add_job(db, age=31)
        foreign = add_job(db, owner="other", source=other)

    assert privacy.summary("local")["historyItems"] == 2
    dry = privacy.cleanup("local", "history", True)
    assert dry == {"files": 0, "bytes": 0, "historyItems": 1, "skipped": 1, "dryRun": True}
    assert len(printing.history("local", 20)["items"]) == 2
    assert privacy.cleanup("local", "history", False) == {**dry, "dryRun": False}
    assert [job["id"] for job in printing.history("local", 20)["items"]] == [active]
    assert [job["id"] for job in printing.history("other", 20)["items"]] == [foreign]
    assert printing.get("local", cleared)["state"] == "Completed"
    with store.connection() as db:
        assert {row["job_id"] for row in db.execute("SELECT job_id FROM job_events")} == {active, older, foreign}
        assert {row["job_id"] for row in db.execute("SELECT job_id FROM print_job_sources")} == {active, foreign}
        assert db.execute("SELECT key FROM print_jobs WHERE id=?", (cleared,)).fetchone()["key"] == cleared
    assert privacy.cleanup("local", "history", False)["historyItems"] == 0


def test_cleanup_scope_must_be_explicit(private_store):
    store, privacy = private_store
    disposable = add_asset(store, "document.pdf")
    with pytest.raises(HubError) as error:
        privacy.cleanup("local", "all", False)
    assert error.value.code == "INVALID_PRIVACY_SCOPE"
    assert store.path(disposable).is_file()
