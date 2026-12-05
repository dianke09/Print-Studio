"""Install and manage the per-user Hub on an Apple Silicon Mac."""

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
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))

from macos.diagnostics import airprint_evidence, environment_evidence
from deploy.backup_archive import BackupError, stage_restore, write_backup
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
UPGRADE_MARKER = "upgrade.pending"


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
    settings = ["--data-dir", str(DATA), "--port", str(port), "--admin-port", str(admin_port),
                "--log-dir", str(LOGS)]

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


def setup_a4(queue: str, mode: str) -> None:
    from hub.printing.calibrate import configure_a4
    from hub.printing.cups import CUPSAdapter

    arguments = read_plist().get("ProgramArguments", [])
    if not arguments:
        raise ControlError("请先在这台 Mac 上安装轻印 Hub，再设置 A4 打印。")
    configured_profile = _flag_value(arguments, "--profile")
    data_directory = Path(_flag_value(arguments, "--data-dir") or DATA)
    profile = Path(configured_profile) if configured_profile else data_directory / "capability-profile.json"
    configure_a4(CUPSAdapter(), queue, profile, mode)


@contextlib.contextmanager
def operation_lock():
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / ".deploy.lock").open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


def _data_exists() -> bool:
    if DATA.is_symlink() or (DATA.exists() and not DATA.is_dir()):
        raise ControlError(f"Hub 数据路径 {DATA} 须为本地目录。")
    return DATA.is_dir()


@contextlib.contextmanager
def stopped_data(directory: Path | None = None):
    directory = DATA if directory is None else directory
    fd = os.open(directory / "hub.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as instance_lock:
        try:
            fcntl.flock(instance_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ControlError("另一个 Hub 进程正在使用同一数据目录，请先停止它。") from exc
        yield


def _current_data_lock():
    return stopped_data() if _data_exists() else contextlib.nullcontext()


class DataSwitch:
    """Keep both trees during a same-filesystem deployment or restore."""

    def __init__(self, operation: str):
        directory = ROOT / "recovery"
        directory.mkdir(mode=0o700, exist_ok=True)
        self.directory = Path(tempfile.mkdtemp(dir=directory, prefix=operation + "-"))
        self.staged = self.directory / "candidate-data"
        self.previous = self.directory / "previous-data"
        self.failed = self.directory / "failed-data"
        self.started = False

    def activate(self) -> None:
        self.started = True
        if _data_exists():
            DATA.rename(self.previous)
        if DATA.exists() or DATA.is_symlink():
            raise ControlError(f"数据目录 {DATA} 已被其他进程创建。")
        self.staged.rename(DATA)

    def rollback(self) -> None:
        if not self.started:
            return
        if not self.staged.exists() and _data_exists():
            DATA.rename(self.failed)
        if self.previous.is_dir():
            if DATA.exists() or DATA.is_symlink():
                raise ControlError(f"数据目录 {DATA} 已被其他进程创建。")
            self.previous.rename(DATA)

    def commit(self) -> None:
        (DATA / UPGRADE_MARKER).unlink()

    def mark(self) -> None:
        (self.staged / UPGRADE_MARKER).touch(mode=0o600, exist_ok=False)

    def preserve_installation(self, plist: bytes | None, release: Path | None) -> None:
        if plist is not None:
            previous_plist = self.directory / "previous.plist"
            previous_plist.write_bytes(plist)
            previous_plist.chmod(0o600)
        if release is not None:
            (self.directory / "previous-app").symlink_to(release, target_is_directory=True)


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
    release = Path(tempfile.mkdtemp(dir=RELEASES, prefix="release-"))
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


def _restart_was_loaded(was_loaded: bool, port: int) -> None:
    if was_loaded:
        start()
        _wait_ready(port)


def _rollback_data(switch: DataSwitch, was_loaded: bool, port: int, restore_configuration=None) -> None:
    try:
        stop()
        with _current_data_lock():
            switch.rollback()
            if restore_configuration is not None:
                restore_configuration()
        _restart_was_loaded(was_loaded, port)
    except (ControlError, OSError, ValueError, subprocess.SubprocessError) as error:
        raise ControlError(
            f"未能安全恢复操作前的 Hub。数据和恢复文件保留在 {DATA} 及 {switch.directory}。{error}"
        ) from error


def install(args: argparse.Namespace) -> None:
    if ACTIVE.exists() and not ACTIVE.is_symlink():
        raise ControlError(f"现有路径 {ACTIVE} 不是安装器管理的版本链接。")
    previous_directory = _data_exists()
    pending = DATA / UPGRADE_MARKER
    if pending.exists() or pending.is_symlink():
        raise ControlError(f"检测到未完成的数据切换。请先检查 {ROOT / 'recovery'} 中的恢复目录。")
    settings = _settings(args)
    environment = _launch_environment(args, read_plist())
    admin_port = int(_flag_value(settings, "--admin-port") or DEFAULT_ADMIN_PORT)
    LOGS.mkdir(parents=True, exist_ok=True, mode=0o700)
    LOGS.chmod(0o700)
    previous_plist = PLIST.read_bytes() if PLIST.is_file() else None
    previous_release = ACTIVE.resolve() if ACTIVE.is_symlink() else None
    previous_port = configured_admin_port(None)
    release = _stage_release(matting=MATTING_MODEL_ENV in environment)
    try:
        switch = DataSwitch("upgrade")
        switch.preserve_installation(previous_plist, previous_release)
        configuration_changed = False
        previously_loaded = loaded()
        stop()
    except BaseException:
        shutil.rmtree(release)
        raise

    def restore_configuration() -> None:
        if not configuration_changed:
            return
        if previous_plist is None:
            PLIST.unlink(missing_ok=True)
        else:
            _write_plist(previous_plist)
        if previous_release is None:
            ACTIVE.unlink(missing_ok=True)
        else:
            _activate(previous_release)

    try:
        with _current_data_lock():
            if _data_exists() != previous_directory:
                raise ControlError("安装期间数据目录发生变化，请重新运行安装。")
            if previous_directory:
                shutil.copytree(DATA, switch.staged, symlinks=True, ignore=shutil.ignore_patterns("hub.lock"))
            else:
                switch.staged.mkdir(mode=0o700)
            switch.staged.chmod(0o700)
            switch.mark()
            with stopped_data(switch.staged):
                switch.activate()
                configuration_changed = True
                _write_plist(_launch_plist(release, settings, environment))
                _activate(release)
        start()
        _wait_ready(admin_port)
        switch.commit()
    except BaseException as error:
        _rollback_data(switch, previously_loaded, previous_port, restore_configuration)
        if switch.failed.is_dir():
            error.add_note(f"失败候选的数据保留在 {switch.failed}。")
        raise
    print(f"Hub 已启动。管理命令：\"{ACTIVE / 'deploy/ctl'}\"")
    if previous_directory:
        print(f"升级前的数据保留在 {switch.previous}。")


def uninstall() -> None:
    stop()
    PLIST.unlink(missing_ok=True)
    if ACTIVE.is_symlink():
        ACTIVE.unlink()
    if RELEASES.is_dir():
        shutil.rmtree(RELEASES)
    print(f"Hub 和 LaunchAgent 已移除。保留数据 {DATA} 和日志 {LOGS}。")


def backup(destination: Path) -> None:
    if not _data_exists():
        raise ControlError("没有可备份的 Hub 数据目录。")
    destination = destination.expanduser()
    if destination.is_symlink():
        raise ControlError("备份目标须为尚不存在的 .zip 文件。")
    destination = destination.resolve()
    if destination.suffix.lower() != ".zip" or destination.exists() or destination.is_relative_to(DATA.resolve()):
        raise ControlError("请选择数据目录之外尚不存在的 .zip 备份路径。")
    if not destination.parent.is_dir():
        raise ControlError("备份目标的父目录不存在。")
    was_loaded = loaded()
    port = configured_admin_port(None)
    stop()
    try:
        with stopped_data():
            with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".printstudio-backup-") as scratch:
                temporary = Path(scratch) / "backup.zip"
                summary = write_backup(DATA, temporary)
                temporary.chmod(0o600)
                os.link(temporary, destination)
    finally:
        _restart_was_loaded(was_loaded, port)
    dump({"archive": str(destination), **summary})


def verify_backup(archive: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="printstudio-verify-") as scratch:
        dump({"verified": True, **stage_restore(archive.expanduser().resolve(), Path(scratch))})


def restore(archive: Path, *, confirm: bool) -> None:
    if not confirm:
        raise ControlError("恢复会替换当前活跃数据。请先运行 verify-backup，再使用 restore ARCHIVE --confirm。")
    pending = DATA / UPGRADE_MARKER
    if pending.exists() or pending.is_symlink():
        raise ControlError(f"检测到未完成的数据切换。请先检查 {ROOT / 'recovery'} 中的恢复目录。")
    source = archive.expanduser().resolve()
    switch = DataSwitch("restore")
    switch.staged.mkdir(mode=0o700)
    try:
        summary = stage_restore(source, switch.staged)
        switch.mark()
        was_loaded = loaded()
        port = configured_admin_port(None)
        if was_loaded and type(admin_request(port, "/diagnostics").get("maintenanceMode")) is not bool:
            raise ControlError("当前运行的 Hub 不能在维护模式下恢复，请先将其升级再试。")
        stop()
    except BaseException:
        shutil.rmtree(switch.directory)
        raise

    try:
        with _current_data_lock(), stopped_data(switch.staged):
            switch.activate()
        _restart_was_loaded(was_loaded, port)
        switch.commit()
    except BaseException as error:
        _rollback_data(switch, was_loaded, port)
        if switch.failed.is_dir():
            error.add_note(f"未启用的恢复数据保留在 {switch.failed}。")
        raise
    dump({"restored": True, "running": was_loaded,
          "previousData": str(switch.previous) if switch.previous.is_dir() else None, **summary})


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
    cli = argparse.ArgumentParser(description="Print Studio Mac 本地管理")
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
    a4 = sub.add_parser("setup-a4", help="打印样张并保存已确认的 A4 普通纸单双面设置")
    a4.add_argument("--queue", required=True, help="Mac 的系统打印队列名称")
    a4.add_argument("--mode", choices=("all", "simplex", "long", "short"), default="all",
                    help="选择测试单面、长边双面、短边双面或全部可用模式")
    sub.add_parser("status", help="查询本机 Hub 状态")
    sub.add_parser("diagnostics", help="查询本地 Hub 和 Mac 依赖")
    pair = sub.add_parser("pair-code", help="生成短时配对二维码")
    pair.add_argument("--json", action="store_true")
    pair.add_argument("--png", type=Path)
    sub.add_parser("pair-sessions", help="查看等待本机确认的配对")
    confirm = sub.add_parser("pair-confirm", help="批准或拒绝一次配对")
    confirm.add_argument("session_id")
    decision = confirm.add_mutually_exclusive_group()
    decision.add_argument("--deny", action="store_true")
    decision.add_argument("--recover-device", metavar="DEVICE_ID", help="批准配对并恢复已撤销设备的资料归属")
    sub.add_parser("devices", help="查看已配对设备")
    revoke = sub.add_parser("revoke", help="撤销设备访问权限")
    revoke.add_argument("device_id")
    evidence = sub.add_parser("airprint-evidence", help="输出脱敏的本地 CUPS/IPP 队列证据")
    evidence.add_argument("--queue", required=True)
    sub.add_parser("probe", help="执行本机 CUPS 验收探针")
    archive = sub.add_parser("backup", help="短暂停服并生成数据 ZIP")
    archive.add_argument("destination", type=Path)
    verify = sub.add_parser("verify-backup", help="核查 ZIP 及其数据库，不更改当前数据")
    verify.add_argument("archive", type=Path)
    recovery = sub.add_parser("restore", help="从已验证的备份恢复数据")
    recovery.add_argument("archive", type=Path)
    recovery.add_argument("--confirm", action="store_true", help="确认切换数据并保留切换前的数据目录")
    sub.add_parser("uninstall", help="移除 Hub，保留用户数据和日志")
    return cli


def main(argv: list[str]) -> int:
    os.umask(0o077)
    if argv and argv[0] == "probe":
        os.execve(sys.executable, [sys.executable, "-m", "hub.printing.probe", *argv[1:]],
                  {**os.environ, "PYTHONPATH": str(SOURCE)})
    args = parser().parse_args(argv)
    command = args.command
    if command == "verify-backup":
        verify_backup(args.archive)
        return 0
    if command in {"install", "start", "stop", "setup-a4", "backup", "restore", "uninstall"}:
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
            elif command == "setup-a4":
                setup_a4(args.queue, args.mode)
            elif command == "backup":
                backup(args.destination)
            elif command == "restore":
                restore(args.archive, confirm=args.confirm)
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
        body = {"approve": not args.deny}
        if args.recover_device is not None:
            body["recoverDeviceId"] = args.recover_device
        dump(admin_request(port, f"/pair/{quote(args.session_id, safe='')}/confirm", body))
    elif command == "devices":
        dump(admin_request(port, "/devices"))
    elif command == "revoke":
        dump(admin_request(port, f"/devices/{quote(args.device_id, safe='')}/revoke", {}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (BackupError, ControlError, OSError, ValueError, subprocess.SubprocessError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        for note in getattr(exc, "__notes__", []):
            print(note, file=sys.stderr)
        sys.exit(1)
