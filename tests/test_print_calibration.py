import json
from dataclasses import replace
from pathlib import Path

import pikepdf
import pytest
from reportlab.lib.pagesizes import A4 as A4_POINTS

from hub.printing.calibrate import configure_a4
from hub.printing.cups import CUPSAdapter
from hub.printing.profile import A4, MATCH_DEFAULTS, automatic_a4_combinations, read_verified_profile
from hub.printing.types import OutcomeUnknown, PrinterQueue


class FakeCUPS(CUPSAdapter):
    def __init__(self):
        self.queue = PrinterQueue(
            name="Brother_DCP_T735DW", uri="dnssd://Brother._ipp._tcp.local./", system_version="15.4",
            raw_options={}, accepting_jobs=True, queue_state="idle",
            ipp_attributes={
                "printer-make-and-model": ["Brother DCP-T735DW series"],
                "media-supported": [A4], "media-type-supported": ["stationery"],
                "sides-supported": ["one-sided", "two-sided-long-edge"],
                "print-scaling-supported": ["none", "fit"],
            },
        )
        self.submits = []
        self.attempt_lookups = []
        self.matched_spool_id = None
        self.lost_response = False
        self.change_during_test = False

    def discover(self):
        return [self.queue]

    def submit(self, queue: str, title: str, file_path: Path, options: dict[str, str]) -> str:
        with pikepdf.Pdf.open(file_path) as document:
            assert len(document.pages) == 2
            for page in document.pages:
                assert [float(value) for value in page.mediabox] == pytest.approx([0, 0, *A4_POINTS], abs=0.001)
        self.submits.append((queue, title, options))
        if self.lost_response:
            raise OutcomeUnknown("No local spool id")
        if self.change_during_test:
            self.queue = replace(self.queue, system_version="15.5")
        return f"{queue}-{len(self.submits)}"

    def find_attempt(self, queue: str, title: str, started_at: float) -> str | None:
        self.attempt_lookups.append((queue, title, started_at))
        return self.matched_spool_id


def answers(monkeypatch, *values):
    inputs = iter(values)
    monkeypatch.setattr("builtins.input", lambda prompt: next(inputs))


def test_automatic_a4_derives_only_supported_ordinary_ipp_modes():
    queue = replace(FakeCUPS().queue, raw_options={
        "Duplex": ["*None", "DuplexNoTumble", "DuplexTumble"],
    })
    combinations = automatic_a4_combinations(queue)
    assert combinations == [
        {
            "spec": {**MATCH_DEFAULTS, "orientation": orientation, "duplex": mode},
            "options": {"media": A4, "sides": sides, "media-type": "stationery", "print-scaling": "none"},
        }
        for mode, sides in (("simplex", "one-sided"), ("long", "two-sided-long-edge"))
        for orientation in ("portrait", "landscape")
    ]


def test_automatic_a4_prefers_advertised_standard_ipp_sides_over_generic_cups_options():
    queue = replace(FakeCUPS().queue, raw_options={"sides": ["*one-sided"]})
    matching = [
        item["options"] for item in automatic_a4_combinations(queue)
        if item["spec"]["duplex"] == "long"
    ]
    assert matching and all(item["sides"] == "two-sided-long-edge" for item in matching)


def test_automatic_a4_recognizes_mac_ppd_duplex_aliases_with_automatic_media():
    queue = replace(FakeCUPS().queue, ipp_attributes={}, raw_options={
        "PageSize": ["*A4"],
        "EFDuplexing": ["*False", "LongEdge", "Bottom"],
        "MediaType": ["*Auto", "Glossy"],
        "ColorModel": ["*RGB", "Gray"],
    })
    combos = automatic_a4_combinations(queue)
    short, = [item for item in combos if (
        item["spec"]["duplex"], item["spec"]["orientation"], item["spec"]["colorMode"],
    ) == ("short", "landscape", "mono")]
    assert short["options"] == {
        "PageSize": "A4", "EFDuplexing": "Bottom", "MediaType": "Auto",
        "ColorModel": "Gray", "scaling": "100",
    }


def test_brother_airprint_ppd_treats_stationery_as_ordinary_a4_paper():
    queue = replace(FakeCUPS().queue, ipp_attributes={}, raw_options={
        "ColorModel": ["Gray", "*RGB"],
        "cupsPrintQuality": ["Draft", "*Normal", "High"],
        "Duplex": ["None", "*DuplexNoTumble", "DuplexTumble"],
        "PageSize": ["*A4", "A4.Fullbleed", "A5", "A6", "B5", "B6", "Letter"],
        "MediaType": ["stationery", "photographic-glossy", "stationery-inkjet", "com.brother-bp71", "*any"],
    })
    combinations = automatic_a4_combinations(queue)
    assert len(combinations) == 18
    assert all(item["spec"]["paper"] == A4 and item["options"]["MediaType"] == "stationery" for item in combinations)
    assert {item["spec"]["duplex"] for item in combinations} == {"simplex", "long", "short"}
    assert {item["spec"]["colorMode"] for item in combinations} == {"auto", "mono", "color"}
    black_white, = [item for item in combinations if (
        item["spec"]["duplex"], item["spec"]["orientation"], item["spec"]["colorMode"],
    ) == ("long", "landscape", "mono")]
    assert black_white["options"]["ColorModel"] == "Gray"
    assert black_white["options"]["Duplex"] == "DuplexNoTumble"


def test_automatic_a4_device_fallback_requires_an_a4_ordinary_media_signal():
    queue = FakeCUPS().queue
    attributes = {
        "sides-supported": ["two-sided-short-edge"],
        "media-supported": ["na_letter_8.5x11in"],
    }
    assert all(
        item["spec"]["duplex"] != "short" for item in automatic_a4_combinations(
            replace(queue, device_attributes=attributes),
        )
    )


@pytest.mark.parametrize("overrides", [
    {"uri": "usb://Brother/DCP-T735DW"},
    {"ipp_attributes": {"sides-supported": ["one-sided"]}},
    {"ipp_attributes": {"media-supported": [A4]}},
    {"ipp_attributes": {"media-supported": [A4], "sides-supported": ["one-sided"],
                        "media-type-supported": ["photographic-glossy"]}},
    {"ipp_attributes": {"media-supported": [A4], "sides-supported": ["one-sided"],
                        "print-scaling-supported": ["fit"]}},
    {"ipp_attributes": {"media-supported": ["na_letter_8.5x11in"]},
     "raw_options": {"PageSize": ["A4"], "Duplex": ["None"]}},
    {"raw_options": {"MediaType": ["*Glossy", "Photo"]}},
    {"raw_options": {"InputSlot": ["*ManualFeed"]}},
    {"raw_options": {"InputSlot": ["*Manual", "Tray1"]}},
    {"ipp_attributes": {"media-supported": [A4], "sides-supported": ["one-sided"],
                        "media-source-supported": ["manual"]},
     "raw_options": {"InputSlot": ["Auto"]}},
])
def test_automatic_a4_rejects_unsupported_queue_options(overrides):
    assert automatic_a4_combinations(replace(FakeCUPS().queue, **overrides)) == []


def test_automatic_a4_uses_proven_standard_default_tray_or_selects_auto():
    queue = FakeCUPS().queue
    for input_slots in (["*Tray1"], ["*Tray1", "ManualFeed"]):
        standard = replace(queue, raw_options={"InputSlot": input_slots})
        assert automatic_a4_combinations(standard)

    automatic = replace(queue, raw_options={"InputSlot": ["*ManualFeed", "Auto"]})
    assert {item["options"]["InputSlot"] for item in automatic_a4_combinations(automatic)} == {"Auto"}


def test_adds_only_physically_confirmed_a4_modes(tmp_path, monkeypatch, capsys):
    adapter = FakeCUPS()
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "PRINT", "PASS", "PRINT", "PASS")
    configure_a4(adapter, adapter.queue.name, profile, "all")

    assert [options["sides"] for _, _, options in adapter.submits] == ["one-sided", "two-sided-long-edge"]
    assert {options["print-scaling"] for _, _, options in adapter.submits} == {"none"}
    assert len({title for _, title, _ in adapter.submits}) == 2
    version, combinations, _ = read_verified_profile(profile, adapter.queue, require_airprint=True)
    assert version != "unverified"
    assert [(item["spec"]["duplex"], item["spec"]["orientation"]) for item in combinations] == [
        ("simplex", "portrait"), ("long", "portrait"),
    ]
    data = json.loads(profile.read_text())
    assert all("操作者核对" in item["evidence"] for item in data["verifiedCombinations"])
    assert "跳过短边双面" in capsys.readouterr().out


def test_preserves_matching_profile_and_refuses_other_queues(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "PRINT", "PASS", "PRINT", "PASS")
    configure_a4(adapter, adapter.queue.name, profile, "simplex")
    simplex = json.loads(profile.read_text())["verifiedCombinations"][0]
    configure_a4(adapter, adapter.queue.name, profile, "long")
    assert json.loads(profile.read_text())["verifiedCombinations"][0] == simplex
    original = profile.read_bytes()
    adapter.queue = replace(adapter.queue, name="Other")
    with pytest.raises(ValueError, match="其他队列"):
        configure_a4(adapter, adapter.queue.name, profile, "simplex")
    assert profile.read_bytes() == original and len(adapter.submits) == 2


def test_each_dispatch_and_each_save_require_separate_confirmation(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "yes", "PRINT", "")
    configure_a4(adapter, adapter.queue.name, profile, "all")
    assert len(adapter.submits) == 1 and adapter.submits[0][2]["sides"] == "two-sided-long-edge"
    assert not profile.exists()


def test_unknown_submission_stops_without_second_test_or_profile(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    adapter.lost_response = True
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "PRINT")
    with pytest.raises(ValueError, match="未收到任务 .*确认") as error:
        configure_a4(adapter, adapter.queue.name, profile, "all")
    assert len(adapter.submits) == 1 and not profile.exists()
    assert "No local spool id" in str(error.value)
    queue, title, _ = adapter.submits[0]
    (lookup_queue, lookup_title, started_at), = adapter.attempt_lookups
    assert (lookup_queue, lookup_title) == (queue, title)
    assert started_at > 0


@pytest.mark.parametrize("confirmation", ["PASS", ""])
def test_unknown_submission_with_matching_attempt_still_requires_physical_pass(
    tmp_path, monkeypatch, confirmation,
):
    adapter = FakeCUPS()
    adapter.lost_response = True
    adapter.matched_spool_id = f"{adapter.queue.name}-27"
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "PRINT", confirmation)

    configure_a4(adapter, adapter.queue.name, profile, "simplex")

    (queue, title, _), = adapter.submits
    (lookup_queue, lookup_title, started_at), = adapter.attempt_lookups
    assert (lookup_queue, lookup_title) == (queue, title)
    assert started_at > 0
    assert profile.exists() == (confirmation == "PASS")
    if confirmation == "PASS":
        (combination,) = json.loads(profile.read_text())["verifiedCombinations"]
        assert combination["spec"]["duplex"] == "simplex"
        assert adapter.matched_spool_id in combination["evidence"]


def test_changed_printer_fingerprint_cannot_be_registered(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    adapter.change_during_test = True
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch, "PRINT", "PASS")
    with pytest.raises(ValueError, match="能力在验证期间有变化"):
        configure_a4(adapter, adapter.queue.name, profile, "long")
    assert len(adapter.submits) == 1 and not profile.exists()


def test_advertised_ppd_paper_and_edge_can_be_tested_with_legacy_scaling(tmp_path, monkeypatch, capsys):
    adapter = FakeCUPS()
    adapter.queue = replace(adapter.queue, ipp_attributes={}, raw_options={
        "PageSize": ["*A4", "Letter"], "Duplex": ["*None", "DuplexTumble"], "MediaType": ["*Plain"],
    })
    profile = tmp_path / "capability-profile.json"
    profile.write_text(json.dumps({
        "model": "DCP-T735DW", "region": "CN", "adapter": "macos-airprint", "verifiedCombinations": [],
    }))
    answers(monkeypatch, "PRINT", "PASS")
    configure_a4(adapter, adapter.queue.name, profile, "short")
    assert adapter.submits[0][2] == {"PageSize": "A4", "Duplex": "DuplexTumble", "scaling": "100", "MediaType": "Plain"}
    assert "100 mm 参考线" in capsys.readouterr().out
    assert read_verified_profile(profile, adapter.queue, require_airprint=True)[0] != "unverified"
    automatic = automatic_a4_combinations(adapter.queue)
    assert {item["spec"]["duplex"] for item in automatic} == {"simplex", "short"}
    assert all(item["spec"]["scale"] == "fit" for item in automatic)
    assert automatic[-1]["options"] == adapter.submits[0][2]


def test_never_prints_with_explicitly_incompatible_scaling_or_duplex(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    profile = tmp_path / "capability-profile.json"
    answers(monkeypatch)
    with pytest.raises(ValueError, match="未报告支持这种出纸方式"):
        configure_a4(adapter, adapter.queue.name, profile, "short")
    adapter.queue = replace(adapter.queue, ipp_attributes={
        **adapter.queue.ipp_attributes, "print-scaling-supported": ["fit"],
    })
    with pytest.raises(ValueError, match="无法关闭二次缩放"):
        configure_a4(adapter, adapter.queue.name, profile, "simplex")
    assert adapter.submits == [] and not profile.exists()


def test_offline_device_does_not_receive_a_test(tmp_path, monkeypatch):
    adapter = FakeCUPS()
    adapter.queue = replace(adapter.queue, ipp_attributes={
        **adapter.queue.ipp_attributes, "printer-state-reasons": ["unable-to-connect-to-device"],
    })
    answers(monkeypatch, "PRINT")
    with pytest.raises(ValueError, match="没有确认接受任务"):
        configure_a4(adapter, adapter.queue.name, tmp_path / "profile.json", "simplex")
    assert adapter.submits == []
