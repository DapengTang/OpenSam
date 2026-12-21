import plistlib

import pytest

from macos.login_item import render


def test_login_item_uses_selected_app_once(tmp_path):
    app = tmp_path / "Example & Team" / "CyberSAM.app"
    binary = app / "Contents/MacOS/HarnessApp"
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o700)
    info = binary.parents[1] / "Info.plist"
    info.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "local.cybersam.desktop",
                "CFBundleExecutable": "HarnessApp",
            }
        )
    )
    item = plistlib.loads(render(app))
    assert item["ProgramArguments"] == ["/usr/bin/open", "-g", "-j", str(app.resolve())]
    assert item["RunAtLoad"] and "KeepAlive" not in item
    assert item["LimitLoadToSessionType"] == "Aqua"
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "other.app"}))
    with pytest.raises(ValueError):
        render(app)
