"""Run the Hub or export its OpenAPI contract."""

import argparse
import asyncio
from contextlib import contextmanager
import json
from pathlib import Path
import signal
import socket
import sys

import uvicorn

from .log_output import log_output
from .main import create_admin, create_public
from .runtime import Runtime
from .settings import Settings


class ManagedServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield


@contextmanager
def listening(host: str, port: int):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(socket.SOMAXCONN)
        listener.setblocking(False)
        yield listener


async def serve(settings: Settings, *, log_dir: Path | None = None) -> int:
    runtime = Runtime(settings)
    log_config = None if log_dir is not None else uvicorn.config.LOGGING_CONFIG
    public = ManagedServer(uvicorn.Config(
        create_public(runtime), host=settings.lan_host, port=settings.port,
        proxy_headers=False, access_log=False, log_config=log_config,
        timeout_graceful_shutdown=15,
        ssl_certfile=str(settings.tls_cert) if settings.tls_cert else None,
        ssl_keyfile=str(settings.tls_key) if settings.tls_key else None,
    ))
    admin = ManagedServer(uvicorn.Config(
        create_admin(runtime), host="127.0.0.1", port=settings.admin_port,
        proxy_headers=False, access_log=False, log_config=log_config, timeout_graceful_shutdown=5,
    ))
    with (
        listening(settings.lan_host, settings.port) as lan_listener,
        listening("127.0.0.1", settings.admin_port) as admin_listener,
    ):
        loop = asyncio.get_running_loop()

        def stop():
            public.should_exit = True
            admin.should_exit = True

        signals = (signal.SIGINT, signal.SIGTERM)
        for item in signals:
            loop.add_signal_handler(item, stop)
        try:
            public_task = asyncio.create_task(public.serve(sockets=[lan_listener]))
            while not public.started and not public_task.done():
                await asyncio.sleep(0.02)
            if not public.started or public.should_exit:
                await public_task
                return int(not public.should_exit)
            admin_task = asyncio.create_task(admin.serve(sockets=[admin_listener]))
            tasks = (public_task, admin_task)
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                stop()
                await asyncio.gather(*tasks)
        finally:
            for item in signals:
                loop.remove_signal_handler(item)
        return 0 if admin.started else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m hub")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("serve", help="start the device and localhost admin listeners")
    run.add_argument("--data-dir", type=Path, default=Settings.data_dir)
    run.add_argument("--lan-host", default="127.0.0.1")
    run.add_argument("--lan-cidr")
    run.add_argument("--port", type=int, default=8765)
    run.add_argument("--admin-port", type=int, default=8766)
    run.add_argument("--allow-http", action="store_true")
    run.add_argument("--tls-cert", type=Path)
    run.add_argument("--tls-key", type=Path)
    run.add_argument("--profile", type=Path)
    run.add_argument("--log-dir", type=Path, help="write private daily operational logs to this directory")
    export = commands.add_parser("openapi", help="print the OpenAPI contract")
    export.add_argument("--admin", action="store_true")
    args = parser.parse_args()
    if args.command == "openapi":
        create = create_admin if args.admin else create_public
        print(json.dumps(create(Runtime(Settings())).openapi(), ensure_ascii=False, indent=2))
        return 0
    flags = vars(args)
    del flags["command"]
    log_dir = flags.pop("log_dir")
    if log_dir is not None:
        log_dir = log_dir.expanduser().resolve()
    for name in ("data_dir", "tls_cert", "tls_key", "profile"):
        if flags[name]:
            flags[name] = flags[name].expanduser().resolve()
    try:
        with log_output(log_dir):
            return asyncio.run(serve(Settings(**flags), log_dir=log_dir))
    except (OSError, ValueError) as exc:
        print(f"Hub 启动失败，{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
