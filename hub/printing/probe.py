from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from uuid import uuid4

from .cups import CUPSAdapter, spool_job_number, validate_option, validate_queue
from .types import DeliveryUnavailable, OutcomeUnknown, PrinterQueue


def _find_queue(adapter: CUPSAdapter, name: str) -> PrinterQueue:
    validate_queue(name)
    for queue in adapter.discover():
        if queue.name == name:
            return queue
    raise ValueError("未找到指定的 macOS 本地队列。先在系统设置中添加 AirPrint 队列。")


def _inspected_queue(queue: PrinterQueue) -> dict:
    return {
        "model": "DCP-T735DW",
        "region": "CN",
        "adapter": "macos-airprint",
        "queueName": queue.name,
        "queueUri": queue.uri,
        "macOS": queue.system_version,
        "fingerprint": queue.fingerprint,
        "verifiedAt": None,
        "verifiedCombinations": [],
        "queueStatus": queue.queue_state,
        "acceptingJobs": queue.accepting_jobs,
        "rawOptions": queue.raw_options,
        "ippAttributes": queue.ipp_attributes,
    }


def _parse_options(assignments: list[str]) -> dict[str, str]:
    options: dict[str, str] = {}
    keys: set[str] = set()
    for assignment in assignments:
        key, separator, value = assignment.partition("=")
        if not separator or key.casefold() in keys:
            raise ValueError("每个 --option 需要唯一的 KEY=VALUE。")
        validate_option(key, value)
        options[key] = value
        keys.add(key.casefold())
    if not options:
        raise ValueError("P0 打印需明确列出本次验证的 CUPS 选项。")
    return options


def _choose_pdf(path: Path) -> tuple[Path, str]:
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError("请选择已生成的 PDF 测试件。")
    with path.open("rb") as stream:
        if stream.read(5) != b"%PDF-":
            raise ValueError("请选择有效的 PDF 测试件。")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return path, digest


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Print Studio macOS AirPrint P0 本机验收工具")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "submit", "status", "cancel"):
        command = commands.add_parser(name)
        command.add_argument("--queue", required=True)
        if name == "submit":
            command.add_argument("--pdf", type=Path, required=True)
            command.add_argument("--option", action="append", default=[])
            command.add_argument("--confirm-physical-print", action="store_true", required=True)
        elif name in {"status", "cancel"}:
            command.add_argument("--job-id", required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    adapter = CUPSAdapter()
    if not adapter.available:
        print("需要 macOS 上的系统 CUPS 命令。当前环境未运行验收。", file=sys.stderr)
        return 2
    try:
        if args.command == "inspect":
            data = _inspected_queue(_find_queue(adapter, args.queue))
        elif args.command == "submit":
            queue = _find_queue(adapter, args.queue)
            if queue.accepting_jobs is not True or queue.queue_state == "stopped":
                raise ValueError("队列当前不接受新任务。")
            options = _parse_options(args.option)
            path, digest = _choose_pdf(args.pdf)
            title = f"PrintStudio-{uuid4().hex}"
            print(f"本次唯一任务名 {title}。如结果未知请先检查队列，勿直接重打。", file=sys.stderr)
            spool_id = adapter.submit(queue.name, title, path, options)
            data = {
                "state": "Submitted", "spoolId": spool_id, "attemptTitle": title,
                "readySha256": digest, "effectiveOptions": options, "queueCopies": 1,
                "queueNumberUp": 1, "physicalOutputVerified": False,
            }
        else:
            spool_job_number(args.queue, args.job_id)
            if args.command == "cancel":
                adapter.cancel(args.queue, args.job_id)
            observation = adapter.query(args.queue, args.job_id)
            data = {
                "spoolId": args.job_id,
                "state": observation.state if observation else "Unknown",
                "reasons": list(observation.reasons) if observation else [],
                "physicalOutputVerified": False,
            }
            if args.command == "cancel":
                data["cancelRequested"] = True
    except OutcomeUnknown:
        print("结果未知，请在 Mac 系统打印队列和纸张上人工核查，勿直接重打。", file=sys.stderr)
        return 3
    except (DeliveryUnavailable, OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
