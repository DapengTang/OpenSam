"""Display-only account information from the selected local client."""
import asyncio
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import time
import yaml
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

from .native_clients import application, dsh_command, helper_path, DSH
from .deepseek_credentials import LoopError

def info(kind="unknown", display="", message="", *, tone=None):
    result = {"kind": kind, "display": display, "message": "" if display else message}
    if tone and not display:
        result["tone"] = tone
    return result


def key_display(value):
    if not value:
        return info("api_key", message="当前接口尚未配置 API Key。")
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]+", value):
        return info("api_key", message="当前凭据格式无法用于回显，请核对所选模型的 API Key。", tone="failure")
    if len(value) <= 10:
        return info("api_key", message="已配置 API Key。密钥较短，已全部隐藏。", tone="success")
    return info("api_key", value[:5] + "•••••" + value[-5:])


async def codex_account(path, env, cwd):
    """Use account/read, which returns the public account without tokens."""
    proc = await asyncio.create_subprocess_exec(
        path, "app-server", "--listen", "stdio://", env=env, cwd=cwd,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
    )

    async def send(method, params, number=None):
        frame = {"method": method, "params": params}
        if number is not None:
            frame["id"] = number
        proc.stdin.write(json.dumps(frame).encode() + b"\n")
        await proc.stdin.drain()
        if number is not None:
            while line := await proc.stdout.readline():
                response = json.loads(line)
                if isinstance(response, dict) and response.get("id") == number:
                    if "result" not in response:
                        raise ValueError("account RPC unavailable")
                    return response["result"]
            raise ValueError("account RPC closed")

    async def read():
        await send("initialize", {"clientInfo": {"name": "cybersam", "version": "1"}}, 1)
        await send("initialized", {})
        return (await send("account/read", {"refreshToken": False}, 2)).get("account")

    try:
        return await asyncio.wait_for(read(), 4)
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), 0.5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


def account_text(value):
    if isinstance(value, str) and 0 < len(value.strip()) <= 200 and value.strip().isprintable():
        return value.strip()
    return ""


def codex_identity(driver):
    env = {**os.environ, **driver.cli_env}
    for name in ("TERM", "HARNESS_DESKTOP_TOKEN", "HARNESS_DESKTOP_PARENT"):
        env.pop(name, None)
    path = shutil.which(driver.cli_command, path=env.get("PATH"))
    if not path:
        return info(message="未找到已配置的 Codex CLI。", tone="failure")
    config_file = Path(env.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    if config_file.is_file():
        with config_file.open("rb") as stream:
            config = tomllib.load(stream)
        selected = config.get("profiles", {}).get(config.get("profile", ""), {})
        provider = selected.get("model_provider", config.get("model_provider"))
        settings = config.get("model_providers", {}).get(provider, {})
        reference = settings.get("env_key")
        if reference and not settings.get("requires_openai_auth") and isinstance(reference, str):
            return key_display(env.get(reference, "").strip())
    with tempfile.TemporaryDirectory(prefix="opensam-account-") as directory:
        account = asyncio.run(codex_account(path, env, directory))
        if not account:
            return info(message="当前 Codex 目录尚未登录。请用配置页的登录命令登录后刷新。")
        if account.get("type") in {"chatgpt", "chatgptAuthTokens"}:
            return info("account", account_text(account.get("email")), "Codex 未提供此账号的邮箱。")
        if account.get("type") != "apiKey":
            return info(message="当前 Codex 登录方式未提供可显示的账号信息。")
        # Codex also supports OS credential stores. Its own status command already masks the key.
        status = subprocess.run([path, "login", "status"], env=env, cwd=directory, capture_output=True,
                                text=True, errors="replace", stdin=subprocess.DEVNULL, timeout=4)
        if not status.returncode:
            match = re.search(r"using an API key\s*-\s*([^\s*]+)\*{3}([^\s*]+)\s*$",
                              status.stdout + status.stderr, re.I)
            if match and len(match[1]) >= 5 and len(match[2]) >= 5:
                return info("api_key", match[1][:5] + "•••••" + match[2][-5:])
        return info("api_key", message="Codex 已使用 API Key 登录，当前客户端隐藏了可识别的首尾字符。", tone="success")


class ProfileLoader(yaml.SafeLoader):
    """Skip DSH expressions. Only literal settings can identify a key reference."""


ProfileLoader.add_constructor("tag:yaml.org,2002:js", lambda loader, node: None)


def dsh_identity(choice, path):
    base, env = dsh_command(Path(path), choice.profile)
    source = Path(__file__).parent
    version = ""
    if path.endswith(".app"):
        version = plistlib.loads((Path(path) / "Contents/Info.plist").read_bytes()).get("CFBundleShortVersionString", "")
    with tempfile.TemporaryDirectory(prefix="opensam-dsh-identity-") as name:
        folder = Path(name)
        def run(args, timeout):
            return subprocess.run([*base, *args], stdin=subprocess.DEVNULL, capture_output=True, cwd=folder,
                                  timeout=timeout, env=env)
        snapshot = run(["--dump-config"], 3)
        rows = yaml.load(snapshot.stdout, Loader=ProfileLoader) if snapshot.returncode == 0 else None
        if not isinstance(rows, list) or not any(isinstance(row, dict) and row.get("id") == "headless-runner"
                                                 and not row.get("disabled") for row in rows):
            return info(message="所选 DSH profile 没有启用 headless 模型入口，请在配置中选择用于派单的 profile。", tone="failure")
        reference = ""
        for row in rows:
            if isinstance(row, dict) and row.get("name") == "@deepseek-ai/dsh-llm-deepseek-api-key" and not row.get("disabled"):
                ref = (row.get("config") or {}).get("apiKeyEnv", "DEEPSEEK_API_KEY")
                if isinstance(ref, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ref):
                    reference = ref
        overlay = folder / "identity.yml"
        # JSON is valid YAML. This overlay affects only this short-lived CLI process.
        overlay.write_text(json.dumps([
            {"id": "headless-runner", "disabled": True}, {"id": "headless-startup", "disabled": True},
            {"insert": [{"id": "opensam-account-display", "name": str(source / "dsh-identity.cjs"),
                         "config": {"keyRef": reference, "version": version}}]},
        ]))
        child = run(["--patch", str(overlay)], 8)
    if child.returncode == 0:
        for line in child.stdout.splitlines():
            if line.startswith(b"CYBERSAM_IDENTITY ") and len(line) <= 2048:
                record = json.loads(line.split(b" ", 1)[1])
                display = account_text(record.get("display"))
                if record.get("kind") == "account":
                    return info("account", display, "请在 DeepSeek Harness 确认登录，并检查网络后刷新账号资料。")
                if record.get("kind") == "api_key":
                    result = info("api_key", message="当前 DSH 模型使用 API Key。请在该 profile 的模型设置确认已配置密钥。")
                    if re.fullmatch(r"[!-~]{5}•••••[!-~]{5}", display):
                        result = info("api_key", display)
                    elif record.get("short") is True:
                        result = info("api_key", message="已配置 API Key。密钥较短，已全部隐藏。", tone="success")
                    if account := account_text(record.get("account")):
                        result["account"] = account
                    return result
    if child.returncode:
        return info(message="读取 DSH 登录资料失败。请确认所选 profile 可用，然后刷新。", tone="failure")
    return info(message="此 DSH profile 未提供可识别的登录资料。请检查所选 profile 后刷新。")


def trae_helper(*args):
    with tempfile.TemporaryDirectory(prefix="opensam-trae-status-") as directory:
        reply = Path(directory) / "response"
        subprocess.run(["/usr/bin/open", "-gj", "-n", "-a", helper_path(), "--stdout", reply,
                        "--args", *args], check=True, capture_output=True, timeout=5)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if reply.exists():
                text = reply.read_text()
                if text.endswith("\n"):
                    return text.strip()
            time.sleep(0.08)
        raise TimeoutError("未收到桌面助手回执")


def trae_identity(choice, path):
    app = Path(path)
    bundle = plistlib.loads((app / "Contents/Info.plist").read_bytes())["CFBundleIdentifier"]
    directory = Path(choice.directory) if choice.directory else Path.home() / "Library/Application Support" / app.stem
    try:
        pid = int((directory / "code.lock").read_text().strip())
    except (OSError, ValueError):
        try:
            pid = int(os.readlink(directory / "SingletonLock").rsplit("-", 1)[-1])
        except (OSError, ValueError):
            pid = 0
    if pid <= 0:
        return info("account", message="请在 TRAE 打开所选用户目录，然后刷新账号。")
    args = ["--inspect-account", "--target", bundle, "--app-path", path, "--account-pid", str(pid)]
    result = json.loads(trae_helper(*args))
    if not result.get("running"):
        return info("account", message="请打开所选 TRAE 客户端及用户目录，再刷新账号。")
    if type(result.get("accessibility")) is not bool:
        return info("account", message="桥接助手未能确认辅助功能权限，暂时无法读取账号。请刷新重试。", tone="failure")
    if not result["accessibility"]:
        return info("account", message="当前助手暂时无法读取 TRAE 账号。可在配置引导中重新检查辅助功能权限。")
    if result.get("authorized") is False:
        return info("account", message="TRAE 当前显示未登录。请在原生客户端登录后刷新。")
    return info("account", account_text(result.get("account")),
                "请在 TRAE 打开个人账号菜单。此页每 30 秒读取一次，也可以手动刷新。")



def identity(routes, slot, item, form):
    try:
        if slot == "sam":
            return key_display(routes.loop.provider.credential(form["url"]))
        if slot == "codex":
            return codex_identity(routes.codex_driver(item) if item else routes.config.codex)
        if not item:
            return info(message="请先保存组件配置。")
        if not item.native:
            return key_display(routes.http_config(item).api_key)
        path = str(application(item))
        if item.native == DSH:
            return dsh_identity(item, path)
        return trae_identity(item, path)
    except LoopError:
        return info(message="无法读取当前配置的凭据或客户端，请检查配置与授权后刷新。", tone="failure")
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, yaml.YAMLError):
        return info(message="暂时无法读取登录信息，请检查客户端后刷新。", tone="failure")
