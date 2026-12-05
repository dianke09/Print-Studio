"""Interactively verify basic A4 printing on a configured Mac queue."""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from reportlab.lib.pagesizes import A4 as A4_POINTS
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from .cups import CUPSAdapter
from .probe import _find_queue
from .profile import A4, MATCH_DEFAULTS, _parse_combination, combine_spec, read_verified_profile
from .types import DeliveryUnavailable, OutcomeUnknown, PrintError, PrinterQueue


MODES = {
    "simplex": ("单面", "one-sided", "None", "两张纸各有一页，正面分别为 1、2，背面为空白"),
    "long": ("长边双面", "two-sided-long-edge", "DuplexNoTumble", "同一张纸正面为 1，沿长边像翻书一样翻到 2，两页 TOP 均朝上"),
    "short": ("短边双面", "two-sided-short-edge", "DuplexTumble", "同一张纸正面为 1，沿短边像翻台历一样翻到 2，两页 TOP 均朝上"),
}
MAX_PROFILE_BYTES = 1024 * 1024


def _option(queue: PrinterQueue, name: str, *allowed: str) -> tuple[str, str] | None:
    for key, choices in queue.raw_options.items():
        if key.casefold() == name.casefold():
            values = {choice.lstrip("*") for choice in choices}
            return next(((key, value) for value in allowed if value in values), None)
    values = {str(value) for value in queue.ipp_attributes.get(f"{name.casefold()}-supported", [])}
    return next(((name, value) for value in allowed if value in values), None)


def _options(queue: PrinterQueue, mode: str) -> dict[str, str]:
    _, ipp_sides, ppd_duplex, _ = MODES[mode]
    advertised_paper = queue.ipp_attributes.get("media-supported", [])
    if advertised_paper and A4 not in advertised_paper:
        raise ValueError("系统队列未报告支持普通 A4 纸。")
    paper = _option(queue, "media", A4, "A4") or _option(queue, "PageSize", "A4")
    if paper is None:
        raise ValueError("无法从当前队列确认普通 A4 纸的选项。")

    advertised_sides = queue.ipp_attributes.get("sides-supported", [])
    if advertised_sides and ipp_sides not in advertised_sides:
        raise ValueError("系统队列未报告支持这种出纸方式。")
    sides = _option(queue, "sides", ipp_sides) or _option(queue, "Duplex", ppd_duplex)
    if sides is None:
        raise ValueError("无法从当前队列确认这种出纸方式的选项。")

    scaling = _option(queue, "print-scaling", "none") or _option(queue, "scaling", "100")
    if scaling is None:
        explicit_scaling = any(
            queue.ipp_attributes.get(f"{name}-supported")
            or any(key.casefold() == name for key in queue.raw_options)
            for name in ("print-scaling", "scaling")
        )
        if explicit_scaling:
            raise ValueError("系统队列报告的缩放选项无法关闭二次缩放。")
        # Some local CUPS queues omit scaling capabilities but accept this legacy option.
        # The operator must then confirm the physical length of the test line.
        scaling = ("scaling", "100")

    options = dict((paper, sides, scaling))
    plain = _option(queue, "media-type", "stationery", "plain") or _option(queue, "MediaType", "Plain", "PlainPaper")
    if plain is not None:
        options[plain[0]] = plain[1]
    elif queue.ipp_attributes.get("media-type-supported"):
        raise ValueError("系统队列未报告普通纸介质选项。")
    tray = _option(queue, "media-source", "auto") or _option(queue, "InputSlot", "Auto", "AutoSelect", "Automatic")
    if tray is not None:
        options[tray[0]] = tray[1]
    for fit_option in ("fit-to-page", "fitplot"):
        if any(key.casefold() == fit_option for key in queue.raw_options):
            disabled = _option(queue, fit_option, "false", "off", "0")
            if disabled is None:
                raise ValueError("系统队列的自动缩放选项无法关闭。")
            options[disabled[0]] = disabled[1]
    return options


def _sample(path: Path) -> None:
    document = canvas.Canvas(str(path), pagesize=A4_POINTS, invariant=True)
    document.setTitle("LightPrint A4 setup test")
    width, height = A4_POINTS
    for page in (1, 2):
        middle = width / 2
        top = height - 44 * mm
        document.setFont("Helvetica-Bold", 16)
        document.drawCentredString(middle, height - 23 * mm, "LIGHTPRINT  /  A4 PRINT TEST")
        document.drawCentredString(middle, top + 7 * mm, "TOP")
        document.setLineWidth(2)
        document.line(middle, top - 11 * mm, middle, top)
        document.line(middle, top, middle - 4 * mm, top - 4 * mm)
        document.line(middle, top, middle + 4 * mm, top - 4 * mm)
        document.setFont("Helvetica-Bold", 144)
        document.drawCentredString(middle, height * 0.44, str(page))
        document.setFont("Helvetica", 12)
        document.drawCentredString(middle, 37 * mm, "A4 PORTRAIT  /  TOP arrow must be upright")
        left, right, line = middle - 50 * mm, middle + 50 * mm, 25 * mm
        document.setLineWidth(1)
        document.line(left, line, right, line)
        for endpoint in (left, right):
            document.line(endpoint, line - 2 * mm, endpoint, line + 2 * mm)
        document.drawCentredString(middle, 19 * mm, "100 mm")
        document.showPage()
    document.save()


def _confirm(prompt: str, token: str) -> bool:
    try:
        return input(prompt).strip().upper() == token
    except EOFError:
        return False


def _read_existing(path: Path) -> bytes | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"能力配置不是普通文件，请先在 Mac 上核对路径：{path}")
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_PROFILE_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(raw) > MAX_PROFILE_BYTES:
        raise ValueError(f"现有能力配置超出大小上限，请先移到备份位置：{path}")
    return raw


def _load_profile(path: Path, queue: PrinterQueue) -> tuple[dict, bytes | None]:
    current = {
        "model": "DCP-T735DW", "region": "CN", "adapter": "macos-airprint", "queueName": queue.name,
        "queueUri": queue.uri, "macOS": queue.system_version, "fingerprint": queue.fingerprint,
    }
    before = _read_existing(path)
    if before is None:
        return {**current, "verifiedCombinations": []}, None
    try:
        existing = json.loads(before)
    except (UnicodeError, ValueError):
        existing = None
    if (
        isinstance(existing, dict) and existing.get("verifiedCombinations") == []
        and existing.get("verifiedAt") is None
        and all(existing.get(key) == current[key] for key in ("model", "region", "adapter"))
        and all(existing.get(key) in (None, value) for key, value in current.items())
    ):
        return {**existing, **current}, before
    version, _, _ = read_verified_profile(path, queue, require_airprint=True)
    if version == "unverified" or _read_existing(path) != before:
        raise ValueError(f"现有能力配置已失效、属于其他队列或正在更新。请先核对并保留备份：{path}")
    return existing, before


def _save_profile(path: Path, queue: PrinterQueue, profile: dict, before: bytes | None) -> bytes:
    data = (json.dumps(profile, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            version, _, _ = read_verified_profile(temporary, queue, require_airprint=True)
            if version == "unverified":
                raise ValueError("本次验证无法生成有效的能力配置，原配置保留。")
            if _read_existing(path) != before:
                raise ValueError(f"能力配置在验证期间被其他进程修改，原配置保留：{path}")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return data


def _same_queue(adapter: CUPSAdapter, queue: PrinterQueue) -> PrinterQueue:
    current = _find_queue(adapter, queue.name)
    if current.fingerprint != queue.fingerprint:
        raise ValueError("Mac 系统队列或能力在验证期间有变化；请重新核对，原配置保留。")
    return current


def configure_a4(adapter: CUPSAdapter, queue_name: str, profile_path: Path, mode: str) -> None:
    if mode not in (*MODES, "all"):
        raise ValueError("请选择单面、长边双面、短边双面或全部。")
    queue = _find_queue(adapter, queue_name)
    if not queue.uri.startswith(("dnssd://", "ipp://", "ipps://")):
        raise ValueError("当前系统队列没有可确认的 AirPrint 地址，请在 Mac 系统设置中检查该队列。")
    if not queue.system_version:
        raise ValueError("无法读取当前 macOS 版本，请在运行 Hub 的 Mac 上操作。")
    models = [value for value in queue.ipp_attributes.get("printer-make-and-model", []) if isinstance(value, str)]
    generic_models = {"airprint", "ipp everywhere", "driverless", "unknown"}
    if models and not any(
        value.strip().casefold() in generic_models or re.search(r"\bBrother\b.*\bDCP[- _]?T735DW\b", value, re.IGNORECASE)
        for value in models
    ):
        raise ValueError("系统队列报告的型号不是 Brother DCP-T735DW，请核对所选队列。")

    profile_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = profile_path.with_name(f".{profile_path.name}.setup.lock")
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(lock_path, flags, 0o600), "w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("另一个 A4 验证向导正在运行，请稍后继续。") from exc
        _configure_locked(adapter, queue, profile_path, mode)


def _configure_locked(adapter: CUPSAdapter, queue: PrinterQueue, profile_path: Path, mode: str) -> None:
    profile, before = _load_profile(profile_path, queue)
    print(f"Mac 队列 {queue.name}。请确认打印机是 Brother DCP-T735DW，装入 A4 普通纸并检查系统队列设为普通纸。")
    passed = 0
    with TemporaryDirectory(prefix="lightprint-a4-") as directory:
        sample = Path(directory) / "a4-test.pdf"
        for target in MODES if mode == "all" else (mode,):
            label, _, _, expectation = MODES[target]
            spec = {**MATCH_DEFAULTS, "duplex": target, "orientation": "portrait"}
            try:
                options = _options(queue, target)
                _parse_combination({"spec": spec, "options": options, "evidence": "pending"}, queue)
            except (ValueError, PrintError) as exc:
                if mode == "all":
                    print(f"跳过{label}。{exc}")
                    continue
                raise ValueError(f"无法验证{label}。{exc}") from exc

            print(f"{label}会打印一份不含个人文件的两页测试 PDF。预期{expectation}。")
            if not _confirm("输入 PRINT 发送测试页，直接回车跳过：", "PRINT"):
                continue
            current = _same_queue(adapter, queue)
            offline = any(
                isinstance(reason, str) and reason.startswith(("offline", "unable-to-connect"))
                for reason in current.ipp_attributes.get("printer-state-reasons", [])
            )
            if current.accepting_jobs is not True or current.queue_state == "stopped" or offline:
                raise ValueError("系统队列没有确认接受任务，请在 Mac 系统设置中检查队列后再试。")
            if _read_existing(profile_path) != before:
                raise ValueError(f"能力配置在验证期间被修改，请先核对：{profile_path}")
            if not sample.exists():
                _sample(sample)
            title = f"PrintStudio-{uuid4().hex}"
            print(f"正在提交测试页，Mac 队列任务名 {title}。", flush=True)
            started_at = time.time()
            try:
                spool_id = adapter.submit(queue.name, title, sample, options)
            except OutcomeUnknown as exc:
                print("回执不完整，正在 Mac 队列中查询这次样张任务。", flush=True)
                spool_id = adapter.find_attempt(queue.name, title, started_at)
                if spool_id is None:
                    raise ValueError(
                        f"未收到任务 {title} 的确认。请先核对 Mac 队列和已出的样张，再决定是否重新测试。\n"
                        f"打印服务返回：{exc}",
                    ) from exc
            except DeliveryUnavailable as exc:
                raise ValueError("Mac 系统队列当前无法提交。请在系统设置中检查打印机。") from exc
            print(f"Mac 队列已接受 {spool_id}。请等待出纸，然后核对{expectation}，且内容没有被裁切。")
            if "scaling" in {key.casefold() for key in options}:
                print("请同时用尺核对测试页的 100 mm 参考线约为 10 厘米，确认驱动没有缩放。")
            if not _confirm("仅在看到正确实物后输入 PASS，直接回车保留原配置：", "PASS"):
                continue
            confirmed = _same_queue(adapter, queue)
            verified_at = datetime.now(UTC).isoformat()
            combinations = [item for item in profile["verifiedCombinations"] if combine_spec(item["spec"]) != spec]
            combinations.append({
                "spec": spec, "options": options, "evidence": f"{spool_id}，{verified_at}，操作者核对 A4 纵向实物及翻页",
            })
            profile = {**profile, "verifiedAt": verified_at, "verifiedCombinations": combinations}
            before = _save_profile(profile_path, confirmed, profile, before)
            passed += 1
            print(f"已保存{label}实测结果。")
    if passed:
        print("请回到轻印小程序刷新打印机，再选择实测通过的 A4 组合。")
    else:
        print("本次没有保存新的实测组合。可继续使用 PDF 导出。")
