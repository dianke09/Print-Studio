#!/bin/bash
set -euo pipefail

if [[ $# -ne 1 || "$1" == --help ]]; then
  printf '用法：bash native/menu-bar/build.sh /absolute/path/PrintStudioMenu.app\n' >&2
  if [[ $# -eq 1 && "$1" == --help ]]; then exit 0; fi
  exit 2
fi
target="$1"
if [[ "$target" != /*.app || -e "$target" || -L "$target" ]]; then
  printf '请指定尚不存在的 .app 绝对路径。\n' >&2
  exit 2
fi
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  printf '构建需要 Apple Silicon Mac 和 Xcode Command Line Tools。\n' >&2
  exit 1
fi

source_dir="$(cd -- "$(dirname -- "$0")" && pwd -P)"
parent="$(dirname -- "$target")"
stage="$(mktemp -d "$parent/.printstudio-menu.XXXXXX")"
trap 'rm -rf -- "$stage"' EXIT
mkdir -p "$stage/Contents/MacOS"
sdk="$(/usr/bin/xcrun --sdk macosx --show-sdk-path)"
/usr/bin/xcrun --sdk macosx swiftc -sdk "$sdk" -parse-as-library -swift-version 5 -O -target arm64-apple-macosx13.0 \
  -framework AppKit -framework CoreImage -framework SwiftUI \
  "$source_dir/OperatorClient.swift" "$source_dir/PrintStudioMenu.swift" \
  -o "$stage/Contents/MacOS/PrintStudioMenu"
/bin/cp -- "$source_dir/Info.plist" "$stage/Contents/Info.plist"
/usr/bin/plutil -lint "$stage/Contents/Info.plist"
/bin/mkdir -- "$target"
if ! /bin/cp -R "$stage/Contents" "$target/Contents"; then
  /bin/rm -rf -- "$target"
  exit 1
fi
printf '已构建 %s\n' "$target"
