"""Run the two local desktop integrations using their existing login."""
import os
from pathlib import Path
import plistlib
import shutil

from . import harness_runner, project_trae
from .agent_base import AgentResult
from .deepseek_credentials import LoopError

DSH = "deepseek-harness"
TRAE = "trae-personal"
NEXT = "ai.deepseek.dsh.desktop.next"
APPS = {
    DSH: {"com.deepseek.dsh": "DeepSeek Harness.app", NEXT: "DSH NEXT.app"},
    TRAE: {"cn.trae.app": "Trae CN.app"},
}


def bundle_id(app):
    return plistlib.loads((app / "Contents/Info.plist").read_bytes()).get("CFBundleIdentifier")


def application(item):
    apps = APPS[item.native]
    candidates = [Path(item.program)] if item.program else [
        root / name for name in apps.values() for root in (Path("/Applications"), Path.home() / "Applications")]
    for path in candidates:
        try:
            if path.is_absolute() and bundle_id(path) in apps:
                return path
        except (OSError, ValueError):
            continue
    raise LoopError("请选择已安装的" + " 或 ".join(apps.values()) + "。")


def dsh_command(app, profile):
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR", "USER") if k in os.environ}
    env["DSH_TELEMETRY_DISABLED"] = "1"
    cli = app / "Contents/Resources/runtime/cli/bin/dsh"
    source = Path(__file__).parent
    is_next = bundle_id(app) == NEXT
    if is_next:
        # Finder starts the bridge without the interactive shell's Node/npm paths.
        env["PATH"] = os.pathsep.join([str(Path.home() / ".local/bin"), "/opt/homebrew/bin",
                                       "/usr/local/bin", env.get("PATH", os.defpath)])
        cli = shutil.which("dsh", path=env["PATH"])
        if not cli or not shutil.which("node", path=env["PATH"]):
            raise LoopError("DSH NEXT 需要安装 dsh 命令行工具和 Node.js。")
    args = [str(cli), "--profile", profile or "headless", "--patch", str(source / "dsh-account.yml")]
    if is_next:
        args.extend(["--patch", str(source / "dsh-next.yml")])
    return args, env


def helper_path():
    name = "Contents/Helpers/OpenSam TRAE Bridge.app"
    configured = os.environ.get("OPENSAM_TRAE_HELPER")
    candidates = [Path(configured)] if configured else [
        Path.home() / "Applications/OpenSam.app" / name,
        Path(__file__).resolve().parents[1] / "macos/dist/CyberSAM.app" / name]
    for helper in candidates:
        if (helper / "Contents/MacOS/OpenSamTRAEBridge").is_file():
            return helper
    raise LoopError("请使用包含 TRAE 桌面助手的 OpenSam App 启动服务。")


def restricted_command(args, store, home):
    """Limit access to unrelated credentials for Mac DingTalk DM subprocesses."""
    sandbox = Path("/usr/bin/sandbox-exec")
    if not sandbox.is_file():
        raise LoopError("无法启用钉钉任务隔离，本轮未执行。")
    private = [home / n for n in (".codex", ".codex-2", ".ssh", ".aws", ".gnupg", ".dws",
                                   ".config/dws", "Library/Keychains")]
    private.extend([store.path.parent, store.path.parent.parent / "config.yaml",
                    store.path.parent.parent / ".harness-local"])
    profile = ['(version 1)', '(allow default)', '(deny process-exec (literal "/usr/bin/security"))']
    flags = []
    for i, path in enumerate(private):
        flags.extend(["-D", f"PRIVATE{i}={path.resolve()}"])
        profile.append(f'(deny file-read* (subpath (param "PRIVATE{i}")))')
    return [str(sandbox), *flags, "-p", "\n".join(profile), *args]


def execute_native(item, store, workspace, prompt, native_id="", *, write=False, on_session=None, restricted_dm=False):
    app = application(item)
    if write and (item.native != DSH or not workspace or native_id):
        raise LoopError("写入要求使用已选择的工作区和独立的新会话。")
    if not workspace and item.native == DSH:
        default = store.path.parent / "opensam-dsh-workspace"
        default.mkdir(mode=0o700, exist_ok=True)
        workspace = str(default)
    if not workspace:
        raise LoopError("请在设置中选择项目工作区，再向本机客户端派单。")
    root = Path(workspace)
    if item.native == TRAE:
        try:
            result = project_trae.run(store, root, prompt, helper_path(), native_id,
                application=app, directory=item.directory, receipts=store.path.parent / "opensam-trae-receipts")
        except project_trae.NotStarted as error:
            raise LoopError(str(error)) from None
        except TimeoutError:
            raise LoopError("TRAE 已接单，等待回复超时。请到原会话核对结果。") from None
        return AgentResult(True, text=result["reply"], native_session_id=result["thread_id"], task_completed=True)

    args, env = dsh_command(app, item.profile)
    if native_id:
        args.extend(["--session-id", native_id])
    args.extend(["--permission-mode", "workspace-write" if write else "read-only", "--approval-policy", "never", "--json", "-"])
    if restricted_dm:
        args = restricted_command(args,store,Path.home())
    return harness_runner.run(args, root, env, prompt, native_id, on_session=on_session, write=write,
                              total=150 if restricted_dm else None)
