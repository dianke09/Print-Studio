import struct
import subprocess
from types import SimpleNamespace

import pytest

from hub.printing import CUPSAdapter, PrintService
from hub.printing import cups, ipp


def result(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.fixture
def adapter(monkeypatch):
    monkeypatch.setattr(CUPSAdapter, "available", True)
    instance = CUPSAdapter()
    monkeypatch.setattr(instance, "_get_options", lambda queue, **kwargs: {})
    monkeypatch.setattr(ipp, "read_printer", lambda queue, **kwargs: {})
    return instance


def test_discovery_keeps_airprint_when_optional_queries_fail(adapter, monkeypatch, tmp_path):
    def run(command, args, **kwargs):
        if args == ["-v"]:
            return result("device for _Brother: dnssd://Brother._ipp._tcp.local./\n")
        if args == ["-p", "-d"]:
            raise subprocess.TimeoutExpired(command, 5)
        return result(stderr="redacted system failure", returncode=1)

    monkeypatch.setattr(adapter, "_run", run)
    monkeypatch.setattr(ipp, "read_printer", lambda queue, **kwargs: {
        "printer-info": ["  Brother DCP-T735DW\n"], "printer-state": [3],
        "printer-is-accepting-jobs": [True],
    })
    inventory = PrintService(tmp_path / "hub.sqlite3", adapter=adapter).printer_inventory()
    assert inventory["discovery"] == {"state": "ready", "code": None}
    printer, = inventory["printers"]
    assert printer["id"] == "cups-_Brother"
    assert printer["queueName"] == "_Brother"
    assert printer["displayName"] == "Brother DCP-T735DW"
    assert printer["queueStatus"] == "idle" and printer["acceptingJobs"] is True
    assert printer["capVersion"] == "unverified"


def test_discovery_falls_back_to_local_ipp(adapter, monkeypatch):
    monkeypatch.setattr(adapter, "_run", lambda *args, **kwargs: result("unrecognized inventory", returncode=1))
    monkeypatch.setattr(ipp, "read_printers", lambda user, **kwargs: [{
        "printer-name": ["Brother"], "device-uri": ["ipp://example.local/ipp/print"],
        "printer-info": ["Brother DCP-T735DW"], "printer-state": [4], "printer-is-accepting-jobs": [True],
    }])
    queues, state = adapter.discover_status()
    assert state == "ready"
    queue, = queues
    assert queue.name == "Brother" and queue.uri == "ipp://example.local/ipp/print"
    assert queue.queue_state == "processing" and queue.accepting_jobs is True


def test_status_only_queue_is_visible_without_inventing_device_uri(adapter, monkeypatch):
    results = {
        ("-v",): result(returncode=1),
        ("-p", "-d"): result("printer Brother is idle. enabled since now\n"
                             "system default destination: Brother/custom\n", returncode=1),
        ("-a",): result("Brother accepting requests since now\n"),
    }

    def failed_ipp(user, **kwargs):
        raise OSError("cannot reach socket")

    monkeypatch.setattr(adapter, "_run", lambda command, args, **kwargs: results[tuple(args)])
    monkeypatch.setattr(ipp, "read_printers", failed_ipp)
    queues, state = adapter.discover_status()
    assert state == "ready"
    queue, = queues
    assert (queue.name, queue.uri, queue.queue_state) == ("Brother", "", "idle")
    assert queue.default is True and queue.accepting_jobs is True


@pytest.mark.parametrize(("message", "state", "code"), [
    ("lpstat: No destinations added.", "empty", "CUPS_NO_QUEUES"),
    ("lpstat: Permission denied", "error", "CUPS_QUERY_FAILED"),
])
def test_printer_inventory_distinguishes_empty_and_failed_search(adapter, monkeypatch, tmp_path, message, state, code):
    def failed_ipp(user, **kwargs):
        raise OSError("cannot reach socket")

    monkeypatch.setattr(adapter, "_run", lambda *args, **kwargs: result(stderr=message, returncode=1))
    monkeypatch.setattr(ipp, "read_printers", failed_ipp)
    assert PrintService(tmp_path / "hub.sqlite3", adapter=adapter).printer_inventory() == {
        "printers": [], "discovery": {"state": state, "code": code},
    }


def test_ipp_only_inventory_treats_not_found_as_an_empty_queue_list(monkeypatch):
    observed = []

    def request(path, operation, attributes, group_tag, *, empty_on_not_found, timeout):
        observed.append((path, operation, attributes, group_tag, empty_on_not_found))
        return ipp.decode_job_groups(struct.pack(">BBHI", 1, 1, ipp.NOT_FOUND, 1) + b"\x03", group_tag,
                                     empty_on_not_found=empty_on_not_found)

    monkeypatch.setattr(ipp, "_request", request)
    assert ipp.read_printers("operator") == []
    path, operation, attributes, group_tag, empty = observed[0]
    assert (path, operation, group_tag, empty) == ("/", 0x4002, 0x04, True)
    assert (ipp.NAME_TAG, "requesting-user-name", "operator") in attributes
    with pytest.raises(ValueError):
        ipp.decode_job_groups(struct.pack(">BBHI", 1, 1, ipp.NOT_FOUND, 1) + b"\x03")


def test_lpstat_does_not_depend_on_other_executables(monkeypatch, tmp_path):
    lpstat = tmp_path / "lpstat"
    lpstat.touch(mode=0o755)
    monkeypatch.setitem(cups.SYSTEM_CUPS_PATHS, "lpstat", str(lpstat))
    monkeypatch.setitem(cups.SYSTEM_CUPS_PATHS, "lpoptions", str(tmp_path / "missing-lpoptions"))
    monkeypatch.setattr(cups.platform, "system", lambda: "Darwin")
    monkeypatch.setenv("CUPS_SERVER", "untrusted.example")

    def run(argv, **options):
        assert argv == [str(lpstat), "-h", "/var/run/cupsd", "-v"]
        assert "CUPS_SERVER" not in options["env"]
        assert options["shell"] is False
        return result("device for Brother: ipp://example.local/ipp/print\n")

    monkeypatch.setattr(cups.subprocess, "run", run)
    instance = CUPSAdapter()
    assert instance._run("lpstat", ["-v"]).returncode == 0
    assert instance._get_options("Brother") == {}


def test_unresponsive_discovery_sources_share_one_timeout_budget(adapter, monkeypatch):
    elapsed = 0.0

    def deadline_probe(_command, *args, timeout):
        nonlocal elapsed
        elapsed += timeout
        raise OSError("simulated local spooler timeout")

    monkeypatch.setattr(cups, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(adapter, "_run", deadline_probe)
    monkeypatch.setattr(ipp, "read_printers", deadline_probe)
    assert adapter.discover_status() == ([], "error")
    assert elapsed == pytest.approx(cups.DISCOVERY_BUDGET)
