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
PPD_DUPLEX_KEYS = ("Duplex", "JCLDuplex", "EFDuplex", "EFDuplexing", "KD03Duplex")
SIDE_OPTION_KEYS = {"sides", *(key.casefold() for key in PPD_DUPLEX_KEYS)}
PRINT_OPTION_KEYS.update(SIDE_OPTION_KEYS)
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
_A4_SIDES = {
    "simplex": ("one-sided", ("None", "False", "Off")),
    "long": ("two-sided-long-edge", ("DuplexNoTumble", "LongEdge", "Top")),
    "short": ("two-sided-short-edge", ("DuplexTumble", "ShortEdge", "Bottom")),
}
PLAIN_MEDIA_VALUES = ("stationery", "plain", "plainpaper")
ORDINARY_MEDIA_VALUES = {*PLAIN_MEDIA_VALUES, "auto", "automatic"}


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
        raise PrintError(422, "UNSUPPORTED_MEDIA", "双面仅适用于支持的 A4 普通纸或再生纸组合。")
    if spec["paper"] == PHOTO_L and spec["tray"] != "manual":
        raise PrintError(422, "UNSUPPORTED_MEDIA", "Photo-L 必须使用手动进纸。")


def _raw_option(queue: PrinterQueue, name: str, *allowed: str) -> tuple[str, str] | None:
    for key, choices in queue.raw_options.items():
        if key.casefold() == name.casefold():
            values = {choice.lstrip("*").casefold(): choice.lstrip("*") for choice in choices}
            return next(((key, values[value.casefold()]) for value in allowed if value.casefold() in values), None)
    return None


def _choices(attributes: dict, key: str) -> set[str]:
    return {str(value).casefold() for value in attributes.get(key, [])}


def _option(queue: PrinterQueue, name: str, *allowed: str) -> tuple[str, str] | None:
    return _raw_option(queue, name, *allowed) or next(
        ((name, value) for value in allowed
         if value.casefold() in _choices(queue.ipp_attributes, f"{name.casefold()}-supported")),
        None,
    )


def _device_supports_a4(queue: PrinterQueue) -> bool:
    papers = _choices(queue.device_attributes, "media-supported")
    media = _choices(queue.device_attributes, "media-type-supported")
    return bool({A4, "a4"} & papers) and (not media or bool(ORDINARY_MEDIA_VALUES & media))


def _a4_sides(queue: PrinterQueue, mode: str, *, automatic: bool) -> tuple[str, str] | None:
    standard, legacy = _A4_SIDES[mode]
    local = _choices(queue.ipp_attributes, "sides-supported")
    if standard in local:
        return "sides", standard
    device_support = automatic and _device_supports_a4(queue) and standard in _choices(
        queue.device_attributes, "sides-supported",
    )
    if local and not device_support:
        return None
    for key in ("sides", *PPD_DUPLEX_KEYS):
        option = _raw_option(queue, key, standard, *legacy) if key != "sides" else _raw_option(queue, key, standard)
        if option:
            return option
    return ("sides", standard) if device_support else None


def a4_driver_options(queue: PrinterQueue, mode: str, *, automatic: bool = False) -> dict[str, str]:
    advertised_paper = _choices(queue.ipp_attributes, "media-supported")
    if advertised_paper and not ({A4, "a4"} & advertised_paper):
        raise ValueError("系统队列未报告支持普通 A4 纸。")
    paper = _option(queue, "media", A4, "A4") or _option(queue, "PageSize", "A4")
    if paper is None and automatic and _device_supports_a4(queue):
        paper = ("media", A4)
    if paper is None:
        raise ValueError("无法从当前队列确认普通 A4 纸的选项。")

    sides = _a4_sides(queue, mode, automatic=automatic)
    if sides is None:
        if queue.ipp_attributes.get("sides-supported"):
            raise ValueError("系统队列未报告支持这种出纸方式。")
        raise ValueError("无法从当前队列确认这种出纸方式的选项。")

    scaling = _option(queue, "print-scaling", "none") or _option(queue, "scaling", "100")
    raw_keys = {key.casefold() for key in queue.raw_options}
    if scaling is None:
        if any(queue.ipp_attributes.get(f"{key}-supported") or key in raw_keys
               for key in ("print-scaling", "scaling")):
            raise ValueError("系统队列报告的缩放选项无法关闭二次缩放。")
        # Some queues omit scaling capabilities but accept this legacy option.
        # The automatic combination is limited to fit; precision requires physical verification.
        scaling = ("scaling", "100")

    options = dict((paper, sides, scaling))
    # AirPrint PPDs can use the IPP name "stationery" in the MediaType field.
    plain = _option(queue, "media-type", *PLAIN_MEDIA_VALUES) or _option(queue, "MediaType", *PLAIN_MEDIA_VALUES)
    if plain is None and automatic:
        plain = _option(queue, "media-type", "auto") or _option(queue, "MediaType", "Auto", "Automatic")
    if plain is not None:
        options[plain[0]] = plain[1]
    elif queue.ipp_attributes.get("media-type-supported"):
        raise ValueError("系统队列未报告普通纸介质选项。")
    tray = _option(queue, "media-source", "auto") or _option(queue, "InputSlot", "Auto", "AutoSelect", "Automatic")
    if tray is not None:
        options[tray[0]] = tray[1]
    for fit_option in ("fit-to-page", "fitplot"):
        if fit_option in raw_keys:
            disabled = _option(queue, fit_option, "false", "off", "0")
            if disabled is None:
                raise ValueError("系统队列的自动缩放选项无法关闭。")
            options[disabled[0]] = disabled[1]
    return options


def _manual_tray(value: str) -> bool:
    key = value.lstrip("*").casefold().replace("-", "").replace("_", "")
    return key.startswith(("manual", "bypass"))


def _ordinary_automatic_feed(queue: PrinterQueue, options: dict[str, str]) -> bool:
    raw = {key.casefold(): values for key, values in queue.raw_options.items()}
    ipp = queue.ipp_attributes
    media = ipp.get("media-type-supported", []), raw.get("media-type", []), raw.get("mediatype", [])
    if any(choices and not ORDINARY_MEDIA_VALUES.intersection(str(value).lstrip("*").casefold() for value in choices)
           for choices in media):
        return False

    ppd_sources = raw.get("media-source", []), raw.get("inputslot", [])
    sources = (*ppd_sources, ipp.get("media-source-supported", []))
    if any(choices and all(_manual_tray(str(value)) for value in choices) for choices in sources):
        return False
    if any(key.casefold() in {"media-source", "inputslot"} for key in options):
        return True
    if not any(_manual_tray(str(value)) for choices in sources for value in choices):
        return True

    # A mixed manual/standard queue needs a known non-manual default when no
    # explicit automatic source is available to override the queue default.
    defaults = [value for choices in ppd_sources for value in choices if value.startswith("*")]
    defaults.extend(str(value) for value in ipp.get("media-source-default", []))
    return bool(defaults) and not any(map(_manual_tray, defaults))


def automatic_a4_combinations(queue: PrinterQueue) -> list[dict]:
    """Use only A4 paper and sides explicitly exposed by the local AirPrint queue."""
    if not queue.uri.startswith(("dnssd://", "ipp://", "ipps://")):
        return []
    colors = {"auto": {}}
    for name, standard, aliases in (
        ("mono", "monochrome", ("Gray", "Grayscale", "Mono", "Black", "KGray")),
        ("color", "color", ("RGB", "CMYK", "Color")),
    ):
        choice = _option(queue, "print-color-mode", standard) or _raw_option(queue, "ColorModel", *aliases)
        if not choice and _device_supports_a4(queue) and standard in _choices(
            queue.device_attributes, "print-color-mode-supported",
        ):
            choice = ("print-color-mode", standard)
        if choice:
            colors[name] = dict([choice])
    quality = {"normal": {}}
    for name, value in (("draft", "3"), ("high", "5")):
        choice = _option(queue, "print-quality", value)
        if choice:
            quality[name] = dict([choice])

    combinations = []
    for mode in _A4_SIDES:
        try:
            options = a4_driver_options(queue, mode, automatic=True)
        except ValueError:
            continue
        if not _ordinary_automatic_feed(queue, options):
            continue
        for orientation in ("portrait", "landscape"):
            for color, color_options in colors.items():
                for quality_name, quality_options in quality.items():
                    spec = {
                        **MATCH_DEFAULTS, "orientation": orientation, "duplex": mode,
                        "colorMode": color, "quality": quality_name,
                    }
                    try:
                        combinations.append(_validate_combination(
                            spec, {**options, **color_options, **quality_options}, queue, automatic=True,
                        ))
                    except (ValueError, PrintError):
                        continue
    return combinations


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
    if not isinstance(evidence, str) or not evidence.strip():
        raise ValueError("Missing measured evidence")
    return _validate_combination(spec, options, queue)


def _validate_combination(spec: dict, options: dict, queue: PrinterQueue, *, automatic: bool = False) -> dict:
    if not isinstance(spec, dict) or set(spec) != set(MATCH_DEFAULTS):
        raise ValueError("A combination must describe every capability field")
    if type(spec["borderless"]) is not bool or any(
        not isinstance(value, str) or not value
        for key, value in spec.items() if key != "borderless"
    ):
        raise ValueError("Invalid combination spec values")
    if any(spec[key] not in options for key, options in ENUM_FIELDS.items()):
        raise ValueError("Invalid combination enum")
    if not isinstance(options, dict) or not options:
        raise ValueError("Missing CUPS options")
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
        name = key.casefold()
        if automatic and name in {"sides", "media", "print-color-mode"} and any(
            value.casefold() in _choices(attributes, name + "-supported")
            for attributes in (queue.ipp_attributes, queue.device_attributes)
        ):
            normalized[name] = value
            continue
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
    if not SIDE_OPTION_KEYS.intersection(normalized):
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
