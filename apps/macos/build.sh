#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
desktop="$PWD"
root="$(cd ../.. && pwd)"
if [[ "$(uname -s)" != Darwin ]]; then
  echo "请在 macOS 14 或更高版本构建。" >&2
  exit 1
fi
cd "$root"
UV_PROJECT_ENVIRONMENT="$root/.venv" uv sync --locked --extra memory --extra browser --inexact
"$root/.venv/bin/python" -m playwright install chromium
cd "$desktop"
mkdir -p build
stage="$(mktemp -d "$desktop/build/stage.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
bundle="$stage/Artorias.app/Contents"
mkdir -p "$bundle/MacOS" "$bundle/Resources"
export MACOSX_DEPLOYMENT_TARGET=14.0
xcrun swiftc -swift-version 5 -parse-as-library -O Sources/*.swift -o "$bundle/MacOS/Artorias"
cp Resources/Desktop.* "$bundle/Resources/"
printf '%s' "$root" > "$bundle/Resources/Project.txt"
cp Info.plist "$bundle/"
plutil -lint "$bundle/Info.plist"
codesign --force --sign - "$stage/Artorias.app"
codesign --verify --strict "$stage/Artorias.app"
if [[ -d build/Artorias.app ]]; then
  mv build/Artorias.app "$stage/previous.app"
fi
mv "$stage/Artorias.app" build/
echo "已生成 $desktop/build/Artorias.app"
echo "浏览器依赖已安装；在 .env 设置 ARTORIAS_BROWSER_ENABLED=1 与 ARTORIAS_BROWSER_ORIGINS 后重启 App 即可启用 browser 工具。"
