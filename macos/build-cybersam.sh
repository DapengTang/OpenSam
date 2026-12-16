#!/bin/bash
# 构建 CyberSAM（OpenSam 开源版）独立 App。
set -euo pipefail
cd "$(dirname "$0")"
export HARNESS_APP_NAME="CyberSAM"
export HARNESS_BUNDLE_ID="local.cybersam.desktop"
export HARNESS_ICON_NAME="CyberSAM"
export HARNESS_ICON_SOURCE="$PWD/Assets/HarnessIcon.png"
export HARNESS_APP_VERSION="${HARNESS_APP_VERSION:-0.8.0}"
export HARNESS_APP_BUILD="${HARNESS_APP_BUILD:-21}"
exec bash build.sh "$@"
