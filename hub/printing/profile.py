from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from .cups import validate_option
from .types import PrintError, PrinterQueue


A4 = "iso_a4_210x297mm"
PHOTO_L = "oe_photo-l_3.5x5in"
PAPER_ALIASES = {
    "a4": A4,
    "a5": "iso_a5_148x210mm",
    "a6": "iso_a6_105x148mm",
    "b5(jis)": "jis_b5_182x257mm",
    "b6(jis)": "jis_b6_128x182mm",
    "letter": "na_letter_8.5x11in",
    "4r": "na_index-4x6_4x6in",
    "5r": "na_5x7_5x7in",
    "photo-l": PHOTO_L,
}
PHOTO_MEDIA = {
    PAPER_ALIASES["4r"], "om_photo-4r_102x152mm", PAPER_ALIASES["5r"], PHOTO_L,
}
SUPPORTED_PAPERS = {*PAPER_ALIASES.values(), *PHOTO_MEDIA}
PRINT_OPTION_KEYS = {
    "media", "pagesize", "media-type", "mediatype", "media-source", "inputslot",
    "sides", "duplex", "print-color-mode", "colormodel", "colormode",
    "print-quality", "cupsprintquality", "quality", "resolution", "print-scaling",
    "scaling", "fit-to-page", "fitplot",
}
MATCH_DEFAULTS = {
    "paper": A4,
    "mediaType": "plain",
    "tray": "auto",
    "colorMode": "auto",
    "duplex": "simplex",
    "quality": "normal",
    "scale": "fit",
    "borderless": False,
    "orientation": "auto",
}
ENUM_FIELDS = {
    "colorMode": {"auto", "mono", "color"},
    "duplex": {"simplex", "long", "short"},
    "quality": {"draft", "normal", "high"},
    "scale": {"fit", "actual", "custom"},
    "orientation": {"auto", "portrait", "landscape"},
}


def combine_spec(spec: dict) -> dict:
    values = {key: spec.get(key, default) for key, default in MATCH_DEFAULTS.items()}
    paper = values["paper"]
    if not isinstance(paper, str):
        raise ValueError("Invalid paper")
    values["paper"] = PAPER_ALIASES.get(paper.casefold(), paper)
    return values


def apply_conservative_rules(spec: dict) -> None:
    if spec["paper"] not in SUPPORTED_PAPERS:
        raise PrintError(422, "UNSUPPORTED_MEDIA", "该纸型未纳入 DCP-T735DW 打印组合。")
    if spec["duplex"] != "simplex" and (
        spec["paper"] != A4 or spec["mediaType"] not in {"plain", "recycled"}
        or spec["borderless"]
    ):
        raise PrintError(422, "UNSUPPORTED_MEDIA", "双面仅允许已实测的 A4 普通纸或再生纸组合。")
    if spec["paper"] == PHOTO_L and spec["tray"] != "manual":
        raise PrintError(422, "UNSUPPORTED_MEDIA", "Photo-L 必须使用手动进纸。")


def read_verified_profile(
    profile_path: Path | None, queue: PrinterQueue, *, require_airprint: bool,
) -> tuple[str, list[dict], str | None]:
    if profile_path is None:
        return "unverified", [], None
    try:
        with profile_path.open("rb") as profile:
            contents = profile.read(1024 * 1024 + 1)
        if len(contents) > 1024 * 1024:
            return "unverified", [], None
        data = json.loads(contents)
        if not isinstance(data, dict):
            return "unverified", [], None
        trusted_queue = (
            data.get("model") == "DCP-T735DW"
            and data.get("region") == "CN"
            and data.get("adapter") == "macos-airprint"
            and data.get("queueName") == queue.name
            and data.get("queueUri") == queue.uri
            and data.get("macOS") == queue.system_version
            and data.get("fingerprint") == queue.fingerprint
        )
        if require_airprint and (
            not queue.uri.startswith(("dnssd://", "ipp://", "ipps://"))
            or not (queue.raw_options or queue.ipp_attributes.get("media-supported"))
        ):
            return "unverified", [], None
        verified_at = data.get("verifiedAt")
        if not trusted_queue or not isinstance(verified_at, str):
            return "unverified", [], None
        if datetime.fromisoformat(verified_at).utcoffset() is None:
            return "unverified", [], None
        combinations = data.get("verifiedCombinations")
        if not isinstance(combinations, list):
            return "unverified", [], None
        verified = [_parse_combination(item, queue) for item in combinations]
        keys = [json.dumps(item["spec"], sort_keys=True) for item in verified]
        if not verified or len(keys) != len(set(keys)):
            return "unverified", [], None
        version = hashlib.sha256(contents + queue.fingerprint.encode("ascii")).hexdigest()
        return version, verified, verified_at
    except (OSError, UnicodeError, ValueError, TypeError, PrintError):
        return "unverified", [], None


def _parse_combination(item: dict, queue: PrinterQueue) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Invalid verified combination")
    spec, options, evidence = item.get("spec"), item.get("options"), item.get("evidence")
    if not isinstance(spec, dict) or set(spec) != set(MATCH_DEFAULTS):
        raise ValueError("A verified combination must describe every capability field")
    if type(spec["borderless"]) is not bool or any(
        not isinstance(value, str) or not value
        for key, value in spec.items() if key != "borderless"
    ):
        raise ValueError("Invalid combination spec values")
    if any(spec[key] not in options for key, options in ENUM_FIELDS.items()):
        raise ValueError("Invalid combination enum")
    if not isinstance(options, dict) or not options or not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("Missing measured options or evidence")
    spec = combine_spec(spec)
    apply_conservative_rules(spec)
    normalized: dict[str, str] = {}
    discovered = {key.casefold(): values for key, values in queue.raw_options.items()}
    for key, value in options.items():
        if (
            not isinstance(key, str) or not isinstance(value, str)
            or key.casefold() not in PRINT_OPTION_KEYS or key.casefold() in normalized
        ):
            raise ValueError("Invalid measured CUPS option")
        validate_option(key, value)
        choices = discovered.get(key.casefold())
        if choices is not None and value not in {choice.lstrip("*") for choice in choices}:
            raise ValueError("Measured CUPS value is no longer present in the queue")
        ipp_choices = queue.ipp_attributes.get(f"{key.casefold()}-supported", [])
        if key.casefold() == "media":
            ipp_value = PAPER_ALIASES.get(value.casefold(), value)
        else:
            ipp_value = value
        if ipp_choices and choices is None and ipp_value not in {str(choice) for choice in ipp_choices}:
            raise ValueError("Measured IPP value is no longer present in the queue")
        normalized[key.casefold()] = value
    if not (
        normalized.get("print-scaling") == "none"
        or normalized.get("scaling") == "100"
    ):
        raise ValueError("A measured option must disable additional driver scaling")
    if (
        normalized.get("print-scaling", "none") != "none"
        or normalized.get("scaling", "100") != "100"
        or any(normalized.get(key, "false") not in {"false", "off", "0"}
               for key in ("fit-to-page", "fitplot"))
    ):
        raise ValueError("Conflicting printer-side scaling options")
    if not {"media", "pagesize"}.intersection(normalized):
        raise ValueError("A measured option must specify queue paper")
    if not {"sides", "duplex"}.intersection(normalized):
        raise ValueError("A measured option must specify queue sides")
    option_formats = {
        "sides": {"simplex": "one-sided", "long": "two-sided-long-edge", "short": "two-sided-short-edge"},
        "print-color-mode": {"mono": "monochrome", "color": "color", "auto": "auto"},
    }
    for key, field in (("sides", "duplex"), ("print-color-mode", "colorMode")):
        expected = option_formats[key].get(spec[field])
        if key in normalized and (expected is None or normalized[key] != expected):
            raise ValueError("Standard IPP option conflicts with combination")
    if spec["colorMode"] in {"color", "mono"} and not {
        "colormodel", "colormode", "print-color-mode",
    }.intersection(normalized):
        raise ValueError("Color mode must map to an effective option")
    if spec["mediaType"] != "plain" and not {"media-type", "mediatype"}.intersection(normalized):
        raise ValueError("Non-default media type must map to an effective option")
    if spec["tray"] != "auto" and not {"media-source", "inputslot"}.intersection(normalized):
        raise ValueError("Non-default tray must map to an effective option")
    if spec["quality"] != "normal" and not {
        "print-quality", "cupsprintquality", "quality", "resolution",
    }.intersection(normalized):
        raise ValueError("Non-default quality must map to an effective option")
    return {"spec": spec, "options": options}
