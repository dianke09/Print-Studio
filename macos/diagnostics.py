"""Read-only probes for the local macOS installation."""

import hashlib
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote

COMMANDS = {
    "lp": "/usr/bin/lp",
    "lpstat": "/usr/bin/lpstat",
    "lpoptions": "/usr/bin/lpoptions",
    "cancel": "/usr/bin/cancel",
    "ipptool": "/usr/bin/ipptool",
    "firewall": "/usr/libexec/ApplicationFirewall/socketfilterfw",
}
IPP_ATTRIBUTES = {
    "media-supported",
    "media-col-database",
    "sides-supported",
    "print-color-mode-supported",
    "copies-supported",
    "printer-resolution-supported",
    "document-format-supported",
    "printer-state",
    "printer-state-reasons",
    "print-scaling-supported",
    "job-creation-attributes-supported",
    "printer-make-and-model",
    "printer-firmware-version",
}
URI = re.compile(r"[a-z][a-z0-9+.-]*://[^\s<>]+", re.IGNORECASE)
HOSTNAME = re.compile(r"(?i)\b[\w.-]+\.local\b")
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
IPV6 = re.compile(r"(?i)(?<![\w:])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?![\w:])")
QUEUE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,126}")


def executable(path: str) -> bool:
    return Path(path).is_file() and os.access(path, os.X_OK)


def _read_command(name: str, *args: str) -> dict:
    command = COMMANDS[name]
    if not executable(command):
        return {"state": "unavailable"}
    server = ["-h", "/var/run/cupsd"] if name in {"lpstat", "lpoptions"} else []
    try:
        result = subprocess.run(
            [command, *server, *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            env={
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LC_ALL": "C",
                "HOME": str(Path.home()),
            },
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"state": "unavailable"}
    if result.returncode:
        return {"state": "error", "exitCode": result.returncode}
    return {"state": "available", "output": result.stdout.rstrip()}


def _redact(text: str, queue: str = "") -> str:
    def uri_shape(match: re.Match) -> str:
        scheme = match.group().split("://", 1)[0]
        return f"{scheme}://[redacted]"

    text = URI.sub(uri_shape, text)
    text = IPV6.sub("[ip]", IPV4.sub("[ip]", HOSTNAME.sub("[host]", text)))
    if queue:
        text = re.sub(rf"(?<![\w.-]){re.escape(queue)}((?:-\d+)?)(?![\w-])", r"[queue]\1", text)
    home = str(Path.home())
    return text.replace(home, "[home]") if home != "/" else text


def _safe_result(result: dict, queue: str) -> dict:
    if "output" in result:
        result["output"] = _redact(result["output"], queue)
    return result


def airprint_evidence(queue: str) -> dict:
    if not QUEUE.fullmatch(queue):
        raise ValueError("无效队列名称。请使用 Mac 系统队列名称。")
    if platform.system() != "Darwin":
        raise ValueError("AirPrint 队列取证须在目标 Mac 上运行。")
    properties = _read_command(
        "ipptool",
        "-tv",
        "ipp://localhost/printers/" + quote(queue, safe=""),
        str(Path(__file__).with_name("get-printer-attributes.test")),
    )
    if "output" in properties:
        attributes = properties.pop("output").splitlines()
        properties["attributes"] = [
            _redact(line.strip(), queue)
            for line in attributes
            if line.strip().split(" ", 1)[0] in IPP_ATTRIBUTES
        ]
    status = _read_command("lpstat", "-p", queue)
    default = _read_command("lpstat", "-d")
    default_matches = None
    if "output" in default:
        default_matches = default["output"].partition(": ")[2] == queue
    return {
        "macOS": platform.mac_ver()[0],
        "architecture": platform.machine(),
        "queueHash": hashlib.sha256(queue.encode()).hexdigest()[:12],
        "defaultQueueMatches": default_matches,
        "queueStatus": _safe_result(status, queue),
        "queueUri": _safe_result(_read_command("lpstat", "-v", queue), queue),
        "queueOptions": _safe_result(_read_command("lpoptions", "-p", queue, "-l"), queue),
        "ipp": properties,
    }


def environment_evidence(data_path: Path) -> dict:
    space_root = data_path if data_path.is_dir() else Path.home()
    libreoffice = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
    fonts = (
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
    )
    return {
        "macOS": platform.mac_ver()[0] or None,
        "architecture": platform.machine(),
        "availableBytes": shutil.disk_usage(space_root).free,
        "cupsTools": {name: executable(path) for name, path in COMMANDS.items() if name != "firewall"},
        "libreOfficeDetected": executable(str(libreoffice)) or shutil.which("soffice") is not None,
        "systemCjkFontCandidates": [font.name for font in fonts if font.is_file()],
        "firewall": _safe_result(_read_command("firewall", "--getglobalstate"), ""),
    }
