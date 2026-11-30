#!/bin/bash
set -euo pipefail

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  printf '%s\n' '请在 Apple Silicon Mac 上使用原生 ARM64 终端安装 Print Studio。' >&2
  exit 1
fi
if ! command -v uv >/dev/null 2>&1; then
  printf '%s\n' '请先安装 uv 和原生 ARM64 Python 3.12。' >&2
  exit 1
fi
project_dir="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
exec uv run --no-project --no-python-downloads --python 3.12 python "$project_dir/deploy/manage.py" install "$@"
