import hashlib
import json
import struct
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from uuid import uuid4

import pytest

from hub.printing import CUPSAdapter, MockPrinterAdapter, PrintError, PrintService, SpoolObservation
from hub.printing import cups
from hub.printing.ipp import decode_job_groups
from hub.printing.mock import mock_capability_profile
from hub.printing.profile import A4, read_verified_profile


@pytest.fixture
def printing(tmp_path):
    adapter = MockPrinterAdapter()
    profile = tmp_path / "capability-profile.json"
    profile.write_text(json.dumps(mock_capability_profile(adapter)), encoding="utf-8")
    service = PrintService(tmp_path / "test.sqlite3", profile, adapter=adapter)
    pdf = tmp_path / "preview.pdf"
    pdf.write_bytes(b"%PDF-1.7\nsynthetic print snapshot")
    details = {
        "preview_id": "preview-1",
        "printer_id": adapter.queue.id,
        "cap_version": service.capabilities(adapter.queue.id)["capVersion"],
        "spec": {},
        "ready_path": pdf,
        "ready_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(),
    }
    return service, adapter, details


def test_concurrent_confirmation_snapshots_once_and_isolates_owner(printing):
    service, adapter, details = printing
    key = str(uuid4())
    with ThreadPoolExecutor(4) as pool:
        jobs = list(pool.map(lambda _: service.submit("alice", key, **details), range(4)))
    job_id = jobs[0]["id"]
    assert {job["id"] for job in jobs} == {job_id}
    assert len(list(service.spool_dir.glob("*.pdf"))) == 1
    with pytest.raises(PrintError) as conflict:
        service.existing("alice", key, preview_id="preview-2")
    assert conflict.value.status == 409
    with pytest.raises(PrintError) as unowned:
        service.get("bob", job_id)
    assert unowned.value.status == 404
    original = details["ready_path"].read_bytes()
    details["ready_path"].unlink()
    assert service.process_next()
    assert adapter.submissions[0][2] == original
    submitted = service.get("alice", job_id)
    assert submitted["state"] == "Submitted"
    assert list(service.spool_dir.glob("*.pdf")) == []
    adapter.jobs[submitted["spoolId"]] = SpoolObservation("Completed")
    service.refresh()
    assert "出纸未验证" in service.get("alice", job_id)["message"]


def test_rejected_or_changed_capability_never_dispatches(printing):
    service, adapter, details = printing
    bad_parameters = {**details, "spec": {"paper": "A3"}}
    with pytest.raises(PrintError) as failed:
        service.submit("alice", str(uuid4()), **bad_parameters)
    assert failed.value.code == "UNSUPPORTED_MEDIA"
    queued = service.submit("alice", str(uuid4()), **details)
    adapter.queue = replace(adapter.queue, system_version="updated")
    assert service.capabilities(adapter.queue.id)["capVersion"] == "unverified"
    assert service.process_next()
    assert service.get("alice", queued["id"])["code"] == "CAPABILITY_CHANGED"
    assert adapter.submissions == []


def test_lost_confirmation_reconciles_across_restart_without_second_post(printing):
    service, adapter, details = printing
    key = str(uuid4())
    queued = service.submit("alice", key, **details)
    adapter.lose_next_response = True
    assert service.process_next()
    replacement = PrintService(service.database_path, service.profile_path, adapter=adapter)
    replacement.recover()
    assert replacement.submit("alice", key, **details)["state"] == "Submitted"
    assert not replacement.process_next()
    assert len(adapter.submissions) == 1
    assert replacement.get("alice", queued["id"])["spoolId"] is not None


def test_crash_between_acceptance_and_commit_reconciles_persisted_attempt(printing, monkeypatch):
    service, adapter, details = printing
    queued = service.submit("alice", str(uuid4()), **details)
    submit = adapter.submit

    def crash_after_acceptance(*args):
        submit(*args)
        raise SystemExit("simulated process interruption")

    monkeypatch.setattr(adapter, "submit", crash_after_acceptance)
    with pytest.raises(SystemExit):
        service.process_next()
    assert service.get("alice", queued["id"])["state"] == "Dispatching"
    replacement = PrintService(service.database_path, service.profile_path, adapter=adapter)
    replacement.recover()
    assert replacement.get("alice", queued["id"])["state"] == "Submitted"
    assert not replacement.process_next()
    assert len(adapter.submissions) == 1


def test_untraceable_submission_is_unknown_and_not_repeated(printing):
    service, adapter, details = printing
    key = str(uuid4())
    adapter.lose_next_attempt = True
    queued = service.submit("alice", key, **details)
    assert service.process_next()
    assert service.get("alice", queued["id"])["code"] == "PRINT_OUTCOME_UNKNOWN"
    assert service.submit("alice", key, **details)["state"] == "Unknown"
    assert not service.process_next()
    assert len(adapter.submissions) == 1


def test_fifty_confirmations_survive_restarts_without_duplicate_dispatch(printing):
    service, adapter, details = printing
    seen = set()
    for index in range(50):
        receipt = str(uuid4())
        adapter.lose_next_response = index % 3 == 0
        accepted = service.submit("alice", receipt, **details)
        assert accepted["jobId"] not in seen
        seen.add(accepted["jobId"])
        assert service.submit("alice", receipt, **details)["jobId"] == accepted["jobId"]
        assert service.process_next()
        if index % 5 == 0:
            service = PrintService(service.database_path, service.profile_path, adapter=adapter)
            service.recover()
        current = service.submit("alice", receipt, **details)
        assert current["state"] == "Submitted"
        adapter.jobs[current["spoolId"]] = SpoolObservation("Completed")
        service.refresh()
        assert service.get("alice", accepted["jobId"])["state"] == "Completed"
    assert len(adapter.submissions) == len(seen) == 50
    assert not service.process_next()
    assert not list(service.spool_dir.glob("*.pdf"))
    assert {job["jobId"] for job in service.history("alice", 50)["items"]} == seen


def test_queue_is_serial_and_spool_cancellation_is_distinguished(printing):
    service, adapter, details = printing
    first = service.submit("alice", str(uuid4()), **details)
    second = service.submit("alice", str(uuid4()), **details)
    assert service.process_next()
    assert not service.process_next()
    requested = service.cancel("alice", first["id"])
    assert requested["state"] == "Submitted"
    assert requested["cancelRequested"] is True
    service.refresh()
    assert service.get("alice", first["id"])["state"] == "Cancelled"
    assert service.cancel("alice", second["id"])["state"] == "Cancelled"
    assert not service.process_next()
    assert len(adapter.submissions) == 1


def test_unverified_profile_cannot_print(tmp_path):
    adapter = MockPrinterAdapter()
    service = PrintService(tmp_path / "test.sqlite3", adapter=adapter)
    assert service.list_printers()[0]["verifiedCombinations"] == []
    with pytest.raises(PrintError) as unsupported:
        service.prepare_options(adapter.queue.id, {}, "unverified")
    assert unsupported.value.code == "PRINT_CAPABILITY_UNVERIFIED"


def test_saved_single_side_can_use_device_reported_duplex_without_rewriting_profile(tmp_path, monkeypatch):
    mock = MockPrinterAdapter()
    mock.queue = replace(mock.queue, ipp_attributes={
        "media-supported": [A4],
        "sides-supported": ["one-sided"],
        "print-scaling-supported": ["none"],
    })
    adapter = CUPSAdapter()
    monkeypatch.setattr(adapter, "discover_status", lambda: ([mock.queue], "ready"))
    probed = []

    def read_device(uri):
        probed.append(uri)
        return {
            "media-supported": [A4],
            "media-type-supported": ["stationery"],
            "sides-supported": ["one-sided", "two-sided-long-edge", "two-sided-short-edge"],
            "print-color-mode-supported": ["monochrome", "color"],
        }

    monkeypatch.setattr("hub.printing.service.read_device_attributes", read_device)
    profile = mock_capability_profile(mock)
    verified = profile["verifiedCombinations"][0]
    verified["spec"]["orientation"] = "portrait"
    profile_path = tmp_path / "capability-profile.json"
    profile_contents = json.dumps(profile).encode()
    profile_path.write_bytes(profile_contents)
    version, _, _ = read_verified_profile(profile_path, mock.queue, require_airprint=True)

    service = PrintService(tmp_path / "test.sqlite3", profile_path, adapter=adapter)
    caps = service.capabilities(mock.queue.id)
    assert caps["capVersion"] == version != "unverified"
    assert caps["capabilityState"] == "verified"
    assert {item["spec"]["duplex"] for item in caps["automaticCombinations"]} == {"simplex", "long", "short"}
    assert not any(item["spec"] == verified["spec"] for item in caps["automaticCombinations"])
    assert service.prepare_options(mock.queue.id, verified["spec"], version) == verified["options"]
    long_edge = {**verified["spec"], "duplex": "long"}
    assert service.prepare_options(mock.queue.id, long_edge, version)["sides"] == "two-sided-long-edge"
    short_edge = {**verified["spec"], "duplex": "short", "orientation": "landscape", "colorMode": "mono"}
    options = service.prepare_options(mock.queue.id, short_edge, version)
    assert options["sides"] == "two-sided-short-edge"
    assert options["print-color-mode"] == "monochrome"
    assert probed == [mock.queue.uri]
    assert profile_path.read_bytes() == profile_contents


def test_invalid_profile_cannot_advertise_scaled_or_unknown_options(printing):
    service, adapter, _ = printing
    profile = mock_capability_profile(adapter)
    combo = profile["verifiedCombinations"][0]
    combo["spec"]["quality"] = "invalid"
    service.profile_path.write_text(json.dumps(profile), encoding="utf-8")
    assert service.capabilities(adapter.queue.id)["capVersion"] == "unverified"
    combo["spec"]["quality"] = "normal"
    combo["options"]["fit-to-page"] = "true"
    service.profile_path.write_text(json.dumps(profile), encoding="utf-8")
    assert service.capabilities(adapter.queue.id)["capVersion"] == "unverified"


def test_spooled_paper_issue_keeps_original_job_and_queue_serial(printing):
    service, adapter, details = printing
    first = service.submit("alice", str(uuid4()), **details)
    service.submit("alice", str(uuid4()), **details)
    service.process_next()
    spool_id = service.get("alice", first["id"])["spoolId"]
    adapter.jobs[spool_id] = SpoolObservation("NeedsAttention", ("media-empty-error",))
    service.refresh()
    assert service.get("alice", first["id"])["code"] == "PRINTER_NO_PAPER"
    assert not service.process_next()
    assert len(adapter.submissions) == 1


@pytest.mark.parametrize("acknowledgement", [
    "request id is AirPrint-11 (1 file(s))\n",
    "请求 ID 为 AirPrint-11（1 个文件）\n",
])
def test_cups_submission_passes_only_frozen_device_options(monkeypatch, tmp_path, acknowledgement):
    adapter = CUPSAdapter()
    observed = []

    def run(command, arguments, *, timeout):
        observed.append((command, arguments))
        return subprocess.CompletedProcess([], 0, acknowledgement, "")

    monkeypatch.setattr(adapter, "_run", run)
    source = tmp_path / "syntax test.pdf"
    title = f"PrintStudio-{uuid4().hex}"
    assert adapter.submit("AirPrint", title, source, {
        "media": "A4", "sides": "one-sided", "print-scaling": "none",
    }) == "AirPrint-11"
    assert observed == [("lp", [
        "-d", "AirPrint", "-n", "1", "-t", title, "-o", "number-up=1", "-o", "outputorder=normal",
        "-o", "media=A4", "-o", "print-scaling=none", "-o", "sides=one-sided", "--", str(source),
    ])]
    with pytest.raises(ValueError):
        adapter.submit("AirPrint", title, source, {"page-ranges": "1-3"})
    assert len(observed) == 1


@pytest.mark.parametrize(("returncode", "stdout", "stderr", "message"), [
    (1, "request id is AirPrint-11 (1 file(s))", "lp: printer paused", "printer paused"),
    (0, "请求 ID 为 OtherAirPrint-11（1 个文件）", "", "唯一的队列任务编号"),
    (0, "AirPrint-11 AirPrint-12", "", "唯一的队列任务编号"),
])
def test_cups_submission_needs_one_valid_queue_id(monkeypatch, tmp_path, returncode, stdout, stderr, message):
    adapter = CUPSAdapter()
    result = subprocess.CompletedProcess([], returncode, stdout, stderr)
    monkeypatch.setattr(adapter, "_run", lambda *args, **kwargs: result)
    with pytest.raises(cups.OutcomeUnknown, match=message):
        adapter.submit("AirPrint", f"PrintStudio-{uuid4().hex}", tmp_path / "sample.pdf", {})


def test_cups_status_does_not_trust_reused_job_id(monkeypatch):
    monkeypatch.setattr(CUPSAdapter, "available", True)
    monkeypatch.setattr(cups.ipp, "read_jobs", lambda *args, **kwargs: [{
        "job-id": [19],
        "job-printer-uri": ["ipp://localhost/printers/AirPrint"],
        "job-name": ["Somebody else's job"],
        "job-state": [9],
    }])
    adapter = CUPSAdapter()
    with pytest.raises(cups.OutcomeUnknown):
        adapter.cancel("AirPrint", "AirPrint-19", expected_title=f"PrintStudio-{uuid4().hex}")


def test_ipp_job_decoding_treats_state_as_spool_state():
    def tag(value_type, name, value):
        return bytes([value_type]) + struct.pack(">H", len(name)) + name + struct.pack(">H", len(value)) + value

    response = struct.pack(">BBHI", 1, 1, 0, 1)
    response += b"\x02"
    response += tag(0x21, b"job-id", struct.pack(">i", 27))
    response += tag(0x23, b"job-state", struct.pack(">i", 9))
    response += tag(0x44, b"job-state-reasons", b"job-completed-with-warnings")
    response += tag(0x44, b"", b"job-completed-successfully")
    response += b"\x03"
    assert decode_job_groups(response) == [{
        "job-id": [27],
        "job-state": [9],
        "job-state-reasons": ["job-completed-with-warnings", "job-completed-successfully"],
    }]
    with pytest.raises(ValueError):
        decode_job_groups(response[:-1])
