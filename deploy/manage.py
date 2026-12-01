"""Install and manage the per-user P0 Hub on an Apple Silicon Mac."""

import argparse
import contextlib
import fcntl
from hashlib import sha256
import json
import os
import platform
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))

from macos.diagnostics import airprint_evidence, environment_evidence
from hub.settings import Settings


LABEL = "local.printstudio.hub"
ROOT = Path.home() / "Library/Application Support/PrintStudio"
DATA = ROOT / "data"
RELEASES = ROOT / "releases"
ACTIVE = ROOT / "app"
LOGS = Path.home() / "Library/Logs/PrintStudio"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
LAUNCHCTL = "/bin/launchctl"
DOMAIN = f"gui/{os.getuid()}"
SERVICE = f"{DOMAIN}/{LABEL}"
DEFAULT_PORT = 8765
DEFAULT_ADMIN_PORT = 8766
DEFAULT_LAUNCH_ENVIRONMENT = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"}
MATTING_MODEL_ENV = "PRINT_STUDIO_MATTING_MODEL"
MATTING_SHA256_ENV = "PRINT_STUDIO_MATTING_SHA256"
MAX_MATTING_MODEL_BYTES = 64 * 1024 * 1024


class ControlError(Exception):
    """A local operation that can be explained to the installer or operator."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require_mac() -> None:
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ControlError("此操作需要 Apple Silicon Mac 和原生 ARM64 Python。")
    if os.getuid() == 0:
        raise ControlError("请在已登录 Mac 用户的终端运行。Hub 使用当前用户权限。")


def read_plist() -> dict:
    if not PLIST.is_file():
        return {}
    with PLIST.open("rb") as file:
        return plistlib.load(file)


def _flag_value(arguments: list[str], option: str) -> str | None:
    if option in arguments:
        return arguments[arguments.index(option) + 1]
    return None


def configured_admin_port(override: int | None) -> int:
    configured = _flag_value(read_plist().get("ProgramArguments", []), "--admin-port")
    return override if override is not None else int(configured or DEFAULT_ADMIN_PORT)


def _settings(args: argparse.Namespace) -> list[str]:
    previous = read_plist().get("ProgramArguments", [])
    port = args.port if args.port is not None else int(_flag_value(previous, "--port") or DEFAULT_PORT)
    admin_port = configured_admin_port(args.admin_port)
    settings = ["--data-dir", str(DATA), "--port", str(port), "--admin-port", str(admin_port)]

    lan_changed = any((args.lan_host, args.lan_cidr, args.allow_http, args.tls_cert, args.tls_key))
    if args.local_only and lan_changed:
        raise ControlError("本机模式与局域网传输参数互斥。")
    if lan_changed or args.local_only:
        lan_host = args.lan_host or "127.0.0.1"
        lan_cidr = args.lan_cidr
        allow_http = args.allow_http
        tls_cert = args.tls_cert.expanduser().resolve() if args.tls_cert else None
        tls_key = args.tls_key.expanduser().resolve() if args.tls_key else None
    else:
        lan_host = _flag_value(previous, "--lan-host") or "127.0.0.1"
        lan_cidr = _flag_value(previous, "--lan-cidr")
        allow_http = "--allow-http" in previous
        previous_cert = _flag_value(previous, "--tls-cert")
        previous_key = _flag_value(previous, "--tls-key")
        tls_cert = Path(previous_cert) if previous_cert else None
        tls_key = Path(previous_key) if previous_key else None
    profile = (args.profile.expanduser().resolve(strict=True)
               if args.profile else _flag_value(previous, "--profile"))
    Settings(data_dir=DATA, lan_host=lan_host, lan_cidr=lan_cidr, port=port, admin_port=admin_port,
             allow_http=allow_http, tls_cert=tls_cert, tls_key=tls_key)
    settings.extend(("--lan-host", lan_host))
    for flag, value in (("--lan-cidr", lan_cidr), ("--tls-cert", tls_cert),
                        ("--tls-key", tls_key), ("--profile", profile)):
        if value is not None:
            settings.extend((flag, str(value)))
    if allow_http:
        settings.append("--allow-http")
    return settings


def _verified_model(path: Path, digest: str) -> tuple[str, str]:
    digest = digest.lower()
    if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ControlError("抠图模型的 SHA-256 须为 64 位十六进制数值。")
    try:
        path = path.expanduser()
        if not path.is_absolute():
            raise ControlError("请指定抠图模型的绝对路径。")
        path = path.resolve(strict=True)
        if path.suffix.lower() != ".onnx" or not path.is_file():
            raise ControlError("抠图模型须为可访问的本地 .onnx 文件。")
        with path.open("rb") as model:
            checksum = sha256()
            size = 0
            while block := model.read(1024 * 1024):
                size += len(block)
                if size > MAX_MATTING_MODEL_BYTES:
                    raise ControlError("抠图模型大小须在 1 字节到 64 MiB 之间。")
                checksum.update(block)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ControlError("无法读取本地抠图模型，请检查路径和文件权限。") from exc
    if size == 0:
        raise ControlError("抠图模型大小须在 1 字节到 64 MiB 之间。")
    if checksum.hexdigest() != digest:
        raise ControlError("抠图模型的 SHA-256 校验失败，请检查文件和预期校验值。")
    return str(path), digest


def _launch_environment(args: argparse.Namespace, previous: dict) -> dict[str, str]:
    inherited = previous.get("EnvironmentVariables", {})
    if not isinstance(inherited, dict) or not all(
        isinstance(name, str) and isinstance(value, str) for name, value in inherited.items()
    ):
        raise ControlError("现有 LaunchAgent 的环境变量配置无效。")
    environment = {**DEFAULT_LAUNCH_ENVIRONMENT, **inherited}
    explicit_model = args.matting_model is not None
    explicit_digest = args.matting_sha256 is not None
    if args.disable_matting:
        if explicit_model or explicit_digest:
            raise ControlError("--disable-matting 不能与抠图模型配置参数同时使用。")
        environment.pop(MATTING_MODEL_ENV, None)
        environment.pop(MATTING_SHA256_ENV, None)
        return environment
    if explicit_model != explicit_digest:
        raise ControlError("请同时指定 --matting-model 和 --matting-sha256。")
    if explicit_model:
        model, digest = args.matting_model, args.matting_sha256
    else:
        model, digest = environment.get(MATTING_MODEL_ENV), environment.get(MATTING_SHA256_ENV)
        if model is None and digest is None:
            return environment
        if not model or not digest:
            raise ControlError("现有抠图模型配置不完整。请重新指定模型及校验值，或使用 --disable-matting。")
    model, digest = _verified_model(Path(model), digest)
    environment.update({MATTING_MODEL_ENV: model, MATTING_SHA256_ENV: digest})
    return environment


def launch_call(*arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [LAUNCHCTL, *arguments], capture_output=True, text=True, timeout=30, check=False
    )


def loaded() -> bool:
    return Path(LAUNCHCTL).is_file() and launch_call("print", SERVICE).returncode == 0


def start() -> None:
    if loaded():
        return
    if not PLIST.is_file():
        raise ControlError("尚未安装 Hub。请运行 deploy/install.sh。")
    result = launch_call("bootstrap", DOMAIN, str(PLIST))
    if result.returncode:
        raise ControlError("LaunchAgent 启动失败。请在当前已登录用户的终端操作。"
                           f" launchctl：{result.stderr.strip()}")


def stop() -> None:
    if loaded():
        result = launch_call("bootout", SERVICE)
        if result.returncode or loaded():
            raise ControlError("Hub 未能停止，未执行后续文件操作。"
                               f" launchctl：{result.stderr.strip()}")


@contextlib.contextmanager
def operation_lock():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / ".deploy.lock").open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


@contextlib.contextmanager
def stopped_data():
    with (DATA / "hub.lock").open("a") as instance_lock:
        try:
            fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ControlError("另一个 Hub 进程正在使用同一数据目录，请先停止它。") from exc
        yield


def _write_plist(content: bytes) -> None:
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=PLIST.parent, prefix=f".{LABEL}.", suffix=".plist")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(content)
        os.replace(temporary, PLIST)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _activate(release: Path) -> None:
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".activate-") as stage:
        link = Path(stage) / "app"
        link.symlink_to(release, target_is_directory=True)
        os.replace(link, ACTIVE)


def _stage_release(*, matting: bool = False) -> Path:
    uv = shutil.which("uv")
    if not uv:
        raise ControlError("未找到 uv，无法安装锁定依赖。")
    RELEASES.mkdir(exist_ok=True, mode=0o700)
    release = Path(tempfile.mkdtemp(dir=RELEASES, prefix="p0-"))
    try:
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")
        for name in ("hub", "config", "deploy", "macos", "fixtures"):
            directory = SOURCE / name
            if directory.is_dir():
                shutil.copytree(directory, release / name, ignore=ignore)
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copy2(SOURCE / name, release / name)
        env = dict(os.environ)
        env.pop("VIRTUAL_ENV", None)
        env["UV_PROJECT_ENVIRONMENT"] = str(release / ".venv")
        command = [uv, "sync", "--locked", "--no-dev", "--no-python-downloads", "--python", sys.executable]
        if matting:
            command.extend(("--extra", "matting"))
        subprocess.run(command, cwd=release, env=env, check=True)
        if matting:
            runtime = subprocess.run(
                [str(release / ".venv/bin/python"), "-I", "-c",
                 "import numpy, onnxruntime; "
                 "raise SystemExit('CPUExecutionProvider' not in onnxruntime.get_available_providers())"],
                cwd=release, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
            )
            if runtime.returncode:
                raise ControlError("本机无法加载已安装的 CPU 抠图推理环境。")
        return release
    except BaseException:
        shutil.rmtree(release)
        raise


def _launch_plist(release: Path, settings: list[str], environment: dict[str, str] | None = None) -> bytes:
    return plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [str(release / ".venv/bin/python"), "-m", "hub", "serve", *settings],
        "WorkingDirectory": str(release),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "ExitTimeOut": 30,
        "StandardOutPath": str(LOGS / "hub.log"),
        "StandardErrorPath": str(LOGS / "hub-error.log"),
        "EnvironmentVariables": DEFAULT_LAUNCH_ENVIRONMENT if environment is None else environment,
    })


def _wait_ready(port: int) -> None:
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        try:
            admin_request(port, "/devices", timeout=0.75)
            return
        except ControlError:
            time.sleep(0.3)
    raise ControlError(f"Hub 管理端未就绪。请查看 {LOGS / 'hub-error.log'}。")


def install(args: argparse.Namespace) -> None:
    if ACTIVE.exists() and not ACTIVE.is_symlink():
        raise ControlError(f"现有路径 {ACTIVE} 不是安装器管理的版本链接。")
    settings = _settings(args)
    environment = _launch_environment(args, read_plist())
    admin_port = int(_flag_value(settings, "--admin-port") or DEFAULT_ADMIN_PORT)
    for directory in (DATA, LOGS):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory.chmod(0o700)
    previous_plist = PLIST.read_bytes() if PLIST.is_file() else None
    previous_release = ACTIVE.resolve() if ACTIVE.is_symlink() else None
    previously_loaded = loaded()
    release = _stage_release(matting=MATTING_MODEL_ENV in environment)
    try:
        stop()
    except Exception:
        shutil.rmtree(release)
        raise
    try:
        with stopped_data():
            _write_plist(_launch_plist(release, settings, environment))
            _activate(release)
        start()
        _wait_ready(admin_port)
    except Exception:
        stop()
        if previous_plist is None:
            PLIST.unlink(missing_ok=True)
        else:
            _write_plist(previous_plist)
        if previous_release is None:
            ACTIVE.unlink(missing_ok=True)
        else:
            _activate(previous_release)
        if previously_loaded:
            start()
        shutil.rmtree(release)
        raise
    print(f"Hub 已启动。管理命令：\"{ACTIVE / 'deploy/ctl'}\"")


def uninstall() -> None:
    stop()
    PLIST.unlink(missing_ok=True)
    if ACTIVE.is_symlink():
        ACTIVE.unlink()
    if RELEASES.is_dir():
        shutil.rmtree(RELEASES)
    print(f"Hub 和 LaunchAgent 已移除。保留数据 {DATA} 和日志 {LOGS}。")


def _write_backup(zip_path: Path) -> None:
    ignored = {"admin-token", "hub.sqlite3", "hub.sqlite3-wal", "hub.sqlite3-shm",
               "hub.sqlite3-journal", "hub.lock", "tmp"}
    with tempfile.TemporaryDirectory(prefix="printstudio-backup-") as scratch:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            db_file = DATA / "hub.sqlite3"
            if db_file.is_file():
                snapshot = Path(scratch) / "hub.sqlite3"
                with contextlib.closing(sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True)) as source:
                    with contextlib.closing(sqlite3.connect(snapshot)) as target:
                        source.backup(target)
                archive.write(snapshot, "data/hub.sqlite3")
            for path in DATA.rglob("*"):
                if path.is_symlink() or not path.is_file():
                    continue
                relative = path.relative_to(DATA)
                if relative.parts[0] not in ignored:
                    archive.write(path, Path("data") / relative)


def backup(destination: Path) -> None:
    if not DATA.is_dir():
        raise ControlError("没有可备份的 Hub 数据目录。")
    destination = destination.expanduser().resolve()
    if destination.suffix.lower() != ".zip" or destination.exists() or destination.is_relative_to(DATA):
        raise ControlError("请选择数据目录之外尚不存在的 .zip 备份路径。")
    was_loaded = loaded()
    stop()
    try:
        with stopped_data():
            fd, temporary = tempfile.mkstemp(dir=destination.parent, prefix=".printstudio-backup-")
            os.close(fd)
            try:
                _write_backup(Path(temporary))
                os.link(temporary, destination)
            finally:
                Path(temporary).unlink(missing_ok=True)
    finally:
        if was_loaded:
            start()
    print(f"已写入私有权限备份 {destination}。")


def admin_request(port: int, endpoint: str, body: dict | None = None, *, timeout: float = 5) -> dict:
    if not 1 <= port <= 65535:
        raise ControlError("管理端口须为 1–65535。")
    try:
        token = (DATA / "admin-token").read_text().strip()
    except OSError as exc:
        raise ControlError("未找到本地管理凭证。请启动 Hub 后重试。") from exc
    request = Request(
        f"http://127.0.0.1:{port}/api/v1/admin{endpoint}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.load(response)["data"]
    except HTTPError as exc:
        try:
            error = json.load(exc)["error"]
        except (ValueError, KeyError, TypeError):
            raise ControlError(f"本地管理请求失败（HTTP {exc.code}）。") from exc
        raise ControlError(f"{error['code']}：{error['message']}") from exc
    except (URLError, TimeoutError, OSError, ValueError, KeyError) as exc:
        raise ControlError("无法连接本地管理服务。请检查 Hub 状态和管理端口。") from exc


def pair_code(port: int, as_json: bool, png: Path | None) -> None:
    result = admin_request(port, "/pair-codes", {})
    if as_json:
        dump(result)
    if not as_json or png is not None:
        import qrcode

        payload = result["qrPayload"]
        qr = qrcode.QRCode(border=2)
        qr.add_data(payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":")))
        if png:
            with png.expanduser().open("xb") as file:
                qr.make_image().save(file, format="PNG")
        if not as_json:
            expiry = datetime.fromisoformat(result["expiresAt"]).astimezone()
            print(f"手输配对码 {result['code']}，有效期至 {expiry:%H:%M:%S %Z}。")
            if png is not None:
                print(f"二维码已保存：{png}")
            else:
                qr.print_ascii(tty=sys.stdout.isatty(), invert=True)


def dump(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Print Studio P0 Mac 本地管理")
    cli.add_argument("--admin-port", type=int, help="覆盖本地管理端口")
    sub = cli.add_subparsers(dest="command", required=True)
    setup = sub.add_parser("install", help="安装或更新 Hub 和用户 LaunchAgent")
    setup.add_argument("--local-only", action="store_true")
    setup.add_argument("--lan-host")
    setup.add_argument("--lan-cidr")
    setup.add_argument("--allow-http", action="store_true")
    setup.add_argument("--tls-cert", type=Path)
    setup.add_argument("--tls-key", type=Path)
    setup.add_argument("--port", type=int)
    setup.add_argument("--admin-port", type=int, default=argparse.SUPPRESS)
    setup.add_argument("--profile", type=Path)
    setup.add_argument("--matting-model", type=Path, help="外部本地 ONNX 抠图模型的绝对路径")
    setup.add_argument("--matting-sha256", help="抠图模型的预期 SHA-256")
    setup.add_argument("--disable-matting", action="store_true", help="停用本地模型且保留模型文件")
    sub.add_parser("start", help="启动 Hub")
    sub.add_parser("stop", help="停止当前登录会话的 Hub")
    sub.add_parser("status", help="查询本机 Hub 状态")
    sub.add_parser("diagnostics", help="查询本地 Hub 和 Mac 依赖")
    pair = sub.add_parser("pair-code", help="生成短时配对二维码")
    pair.add_argument("--json", action="store_true")
    pair.add_argument("--png", type=Path)
    sub.add_parser("pair-sessions", help="查看等待本机确认的配对")
    confirm = sub.add_parser("pair-confirm", help="批准或拒绝一次配对")
    confirm.add_argument("session_id")
    confirm.add_argument("--deny", action="store_true")
    sub.add_parser("devices", help="查看已配对设备")
    revoke = sub.add_parser("revoke", help="撤销设备访问权限")
    revoke.add_argument("device_id")
    evidence = sub.add_parser("airprint-evidence", help="输出脱敏的本地 CUPS/IPP 队列证据")
    evidence.add_argument("--queue", required=True)
    sub.add_parser("probe", help="执行本机 CUPS 验收探针")
    archive = sub.add_parser("backup", help="短暂停服并生成数据 ZIP")
    archive.add_argument("destination", type=Path)
    sub.add_parser("uninstall", help="移除 Hub，保留用户数据和日志")
    return cli


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if argv and argv[0] == "probe":
        os.execve(sys.executable, [sys.executable, "-m", "hub.printing.probe", *argv[1:]],
                  {**os.environ, "PYTHONPATH": str(SOURCE)})
    args = parser().parse_args(argv)
    command = args.command
    if command in {"install", "start", "stop", "backup", "uninstall"}:
        require_mac()
        with operation_lock():
            if command == "install":
                install(args)
            elif command == "start":
                start()
                _wait_ready(configured_admin_port(args.admin_port))
                print("Hub 已启动。")
            elif command == "stop":
                stop()
                print("Hub 已停止。")
            elif command == "backup":
                backup(args.destination)
            else:
                uninstall()
        return 0
    port = configured_admin_port(args.admin_port)
    if command == "status":
        dump({"installed": PLIST.is_file(), "loaded": loaded(), "adminPort": port})
    elif command == "diagnostics":
        try:
            hub = admin_request(port, "/diagnostics", timeout=20)
        except ControlError as exc:
            hub = {"available": False, "message": str(exc)}
        dump({"hub": hub, "system": environment_evidence(DATA)})
    elif command == "airprint-evidence":
        dump(airprint_evidence(args.queue))
    elif command == "pair-code":
        pair_code(port, args.json, args.png)
    elif command == "pair-sessions":
        dump(admin_request(port, "/pair"))
    elif command == "pair-confirm":
        dump(admin_request(port, f"/pair/{quote(args.session_id, safe='')}/confirm",
                           {"approve": not args.deny}))
    elif command == "devices":
        dump(admin_request(port, "/devices"))
    elif command == "revoke":
        dump(admin_request(port, f"/devices/{quote(args.device_id, safe='')}/revoke", {}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (ControlError, OSError, ValueError, subprocess.SubprocessError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
