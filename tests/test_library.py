from pathlib import Path
from uuid import uuid4

import pytest

from hub.errors import HubError
from hub.library import LibraryService
from hub.printing.service import PrintService
from hub.store import Store, now


@pytest.fixture
def library(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    with store.write() as db:
        for owner in ("owner", "other"):
            db.execute(
                "INSERT INTO paired_devices VALUES (?, ?, ?, ?, ?, NULL)",
                (owner, owner, owner, now(), now()),
            )
    return store, LibraryService(store)


def save(store, name, *, owner="owner", kind="original", library_kind=None, parent=None, mime="application/pdf"):
    temporary = store.temporary / uuid4().hex
    temporary.write_bytes(name.encode())
    with store.write() as db:
        return store.save_asset(
            db, owner, temporary, name=name, mime=mime, kind=kind, sensitive=False, page_count=1,
            warnings=[], parent=parent, library_kind=library_kind,
        )


def test_library_filters_private_assets_and_pages_stably(library):
    store, service = library
    original = save(store, "A.pdf")
    work = save(store, "B.pdf", kind="ready", library_kind="work")
    save(store, "A-preview.pdf", kind="canonical", parent=original)
    save(store, "Private.pdf", owner="other")
    service.update("owner", original, name="Überblick.pdf", category="學習")

    first = service.list("owner", limit=1)
    second = service.list("owner", limit=1, cursor=first["nextCursor"])
    assert first["nextCursor"] and second["nextCursor"] is None
    assert {item["assetId"] for item in first["items"] + second["items"]} == {original, work}
    assert service.list("owner", mode="works")["items"][0]["assetId"] == work
    assert service.list("owner", q="ÜBER", category="學習")["items"][0]["name"] == "Überblick.pdf"
    assert service.update("owner", original, category="")["category"] is None
    assert not service.list("owner", category="學習")["items"]
    with pytest.raises(HubError) as error:
        service.list("owner", cursor="corrupt")
    assert error.value.code == "INVALID_LIBRARY_CURSOR"
    with pytest.raises(HubError) as error:
        service.favorite("other", original, True)
    assert error.value.status == 404


def test_favorite_keeps_original_and_its_preview_until_unpinned(library):
    store, service = library
    original = save(store, "image.png", mime="image/png")
    backing = save(store, "image.pdf", kind="canonical", parent=original)
    unrelated_work = save(store, "layout.pdf", kind="ready", library_kind="work", parent=original)
    assert service.favorite("owner", original, True)["expiresAt"] is None
    with store.write() as db:
        db.execute("UPDATE assets SET expires_at=?", (now() - 1,))
    store = Store(store.directory)
    store.initialize()
    service = LibraryService(store)
    assert store.pdf_id("owner", store.asset("owner", original)) == backing
    assert not store.path(unrelated_work).exists()
    assert service.list("owner", mode="favorites")["items"][0]["assetId"] == original
    assert not service.favorite("owner", original, False)["favorite"]
    assert not service.list("owner")["items"]
    store.cleanup()
    assert not store.path(original).exists()
    assert not store.path(backing).exists()


def test_favorite_work_keeps_lineage_without_sibling_works(library):
    store, service = library
    ancestor = save(store, "photo.png", mime="image/png")
    work = save(store, "photo-edited.png", mime="image/png", parent=ancestor)
    backing = save(store, "photo-edited.pdf", kind="canonical", parent=work)
    sibling = save(store, "photo-layout.pdf", kind="ready", library_kind="work", parent=ancestor)
    service.favorite("owner", work, True)
    with store.write() as db:
        db.execute("UPDATE assets SET expires_at=?", (now() - 1,))
    store.cleanup()
    assert store.asset("owner", ancestor)["retained"]
    assert store.pdf_id("owner", store.asset("owner", work)) == backing
    assert not store.path(sibling).exists()


def test_delete_preserves_derived_work_and_active_multi_asset_task(library):
    store, service = library
    first = save(store, "first.pdf")
    second = save(store, "second.pdf")
    work = save(store, "second-version.pdf", kind="ready", library_kind="work", parent=second)
    with pytest.raises(HubError) as error:
        service.delete("owner", second)
    assert error.value.details["reason"] == "derived"
    assert service.delete("owner", work) == {"assetId": work, "deleted": True}

    task = uuid4().hex
    with store.write() as db:
        db.execute(
            "INSERT INTO asset_tasks (id, owner_id, source_asset_id, operation, state) VALUES (?, ?, ?, 'pdf', 'Running')",
            (task, "owner", first),
        )
        db.executemany("INSERT INTO asset_task_inputs VALUES (?, ?, ?)", [(task, 1, first), (task, 2, second)])
    with pytest.raises(HubError) as error:
        service.delete("owner", second)
    assert error.value.details["reason"] == "task"

    output = save(store, "merged.pdf", kind="ready", library_kind="work")
    with store.write() as db:
        db.execute("UPDATE asset_tasks SET state='Succeeded', result_asset_id=? WHERE id=?", (output, task))
        db.execute("INSERT INTO asset_task_outputs VALUES (?, ?, ?)", (task, 1, output))
    with pytest.raises(HubError) as error:
        service.delete("owner", second)
    assert error.value.details["reason"] == "task"
    service.delete("owner", output)
    service.delete("owner", second)
    assert store.path(first).is_file()


def test_delete_waits_for_print_job_and_removes_disposable_backings(library):
    store, service = library
    PrintService(store.database)
    original = save(store, "image.pdf")
    canonical = save(store, "canonical.pdf", kind="canonical", parent=original)
    ready = save(store, "PrintReady.pdf", kind="ready", parent=original)
    mask = save(store, "mask.png", kind="ready", parent=original, mime="image/png")
    preview, job = uuid4().hex, uuid4().hex
    with store.write() as db:
        db.execute(
            "INSERT INTO print_previews VALUES (?, ?, ?, ?, '{}', '{}', 'test', ?)",
            (preview, "owner", original, ready, now() + 30),
        )
    with pytest.raises(HubError) as error:
        service.delete("owner", original)
    assert error.value.details["reason"] == "preview"

    with store.write() as db:
        db.execute("UPDATE print_previews SET expires_at=? WHERE id=?", (now() - 1, preview))
        db.execute(
            """INSERT INTO print_jobs
               (id, device_id, key, payload_hash, preview_id, printer_id, queue_name, spec_json, options_json,
                cap_version, ready_sha256, state, created_at, updated_at)
               VALUES (?, 'owner', 'key', 'payload', ?, 'printer', 'queue', '{}', '{}', 'test', 'ready',
                       'Queued', 'now', 'now')""",
            (job, preview),
        )
    with pytest.raises(HubError) as error:
        service.delete("owner", original)
    assert error.value.details["reason"] == "print"

    with store.write() as db:
        db.execute("UPDATE print_jobs SET state='Completed' WHERE id=?", (job,))
    assert service.delete("owner", original)["deleted"]
    assert not any(store.path(asset_id).exists() for asset_id in (original, canonical, ready, mask))
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM print_jobs").fetchone()[0] == 1


def test_delete_prunes_owned_missing_file_metadata(library):
    store, service = library
    original = save(store, "missing.pdf")
    service.favorite("owner", original, True)
    store.path(original).unlink()
    assert service.delete("owner", original)["deleted"]
    assert service.list("owner", mode="favorites")["items"] == []


def test_migration_classifies_preexisting_assets_and_keeps_works(tmp_path):
    store = Store(tmp_path)
    migrations = Path(__file__).resolve().parents[1] / "hub" / "migrations"
    current = now()
    original, rendered, layout, canonical = [uuid4().hex for _ in range(4)]
    store.assets.mkdir()
    with store.connection() as db:
        for version in (1, 2, 3):
            db.executescript((migrations / f"{version:03}.sql").read_text())
        db.execute(
            "INSERT INTO paired_devices VALUES ('owner', 'hash', 'device', ?, ?, NULL)",
            (current, current),
        )
        for asset_id, name, kind, parent in (
            (original, "original.png", "original", None),
            (rendered, "rendered.png", "original", original),
            (layout, "layout.pdf", "ready", rendered),
            (canonical, "internal.pdf", "canonical", rendered),
        ):
            store.path(asset_id).write_bytes(b"test")
            db.execute(
                """INSERT INTO assets VALUES (
                    ?, 'owner', ?, 'hash', ?, 'application/pdf', 4, ?, 0, 1, '[]', ?
                )""",
                (asset_id, parent, name, kind, current + 86400),
            )
        db.execute(
            """INSERT INTO asset_tasks (id, owner_id, source_asset_id, result_asset_id, state, operation)
            VALUES (?, 'owner', ?, ?, 'Succeeded', 'layout')""",
            (uuid4().hex, rendered, layout),
        )
    store.initialize()
    service = LibraryService(store)
    assert {row["assetId"]: row["kind"] for row in service.list("owner")["items"]} == {
        original: "original", rendered: "work", layout: "work",
    }
    assert store.asset("owner", original)["created_at"] == current
