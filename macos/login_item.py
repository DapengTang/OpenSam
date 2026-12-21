"""Generate an opt-in login item for a built OpenSam app, without installing it."""

import argparse
import os
import plistlib
import sys
from pathlib import Path


def render(app: Path) -> bytes:
    app = app.resolve(strict=True)
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    launcher = app / "Contents/MacOS/HarnessApp"
    if (
        info.get("CFBundleIdentifier") != "local.cybersam.desktop"
        or info.get("CFBundleExecutable") != launcher.name
        or not launcher.is_file()
        or not os.access(launcher, os.X_OK)
    ):
        raise ValueError("请选择用 macos/build-cybersam.sh 构建的应用。")
    return plistlib.dumps(
        {
            "Label": "local.opensam.community.login",
            "LimitLoadToSessionType": "Aqua",
            "RunAtLoad": True,
            "ProgramArguments": ["/usr/bin/open", "-g", "-j", str(app)],
        }
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="输出登录启动配置，默认不安装。")
    parser.add_argument("app", type=Path, help="已构建的 CyberSAM.app 路径")
    args = parser.parse_args()
    try:
        sys.stdout.buffer.write(render(args.app))
    except (ValueError, OSError, plistlib.InvalidFileException) as exc:
        parser.error(str(exc))
