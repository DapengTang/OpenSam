"""Authenticated loopback control plane owned by the native macOS client."""
from __future__ import annotations

import argparse
import asyncio
import errno
import json
import hmac
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from typing import Literal


def publish_startup_failure(ready_file, detail):
    path = Path(ready_file).with_name("startup-error.json")
    temporary = path.with_suffix(".tmp")
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as output:
        json.dump({"pid": os.getpid(), "detail": detail}, output)
    os.replace(temporary, path)


try:
    import yaml
    from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
    from fastapi.responses import JSONResponse, Response
    from starlette.concurrency import run_in_threadpool
    from pydantic import BaseModel, Field, ValidationError

    from .config_loader import LoopProfileError, load_config, validate_config
    from .conversation_titles import display_name
    from .desktop_store import DesktopStore
    from .channel_status import read_channels, read_snapshot
    from .desktop_services import DesktopServices, StartupError
    from .directory import Directory, DirectoryError
    from .process_control import discover_receivers, owned_feishu_bus, release_feishu_bus, stop_verified
    from .message_router import IncomingMessage, MessageRouter
    from .sqlite_runtime import require_safe_sqlite
except ImportError as error:
    if __name__ == "__main__" and "--ready-file" in sys.argv[:-1]:
        detail = f"桌面 Python 缺少依赖或版本不兼容（{error.name or '未知模块'}），请检查连接设置中的 Python 环境。"
        publish_startup_failure(sys.argv[sys.argv.index("--ready-file") + 1], detail)
        raise SystemExit(detail) from None
    raise

RECEPTION_WAIT_SECONDS = 60


class ExternalIdentity(BaseModel):
    pid: int = Field(gt=1)
    fingerprint: str = Field(min_length=64, max_length=64)


class ExternalStop(BaseModel):
    processes: list[ExternalIdentity] = Field(min_length=1, max_length=32)


class ChatRequest(BaseModel):
    text: str = Field(default="", max_length=50000)
    parts: list[dict] = Field(default_factory=list, max_length=64)
    client_message_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    local_followup: Literal[False] = False  # Old clients may explicitly send false.


class BridgeProcess:
    """Manage the desktop child or start the configured independent Feishu receiver."""
    def __init__(self, config_path, workspace, *, independent_feishu_config=None, managed=False):
        self.config_path = Path(config_path).resolve()
        self.independent_feishu_config = independent_feishu_config
        self.managed = managed
        self.memory_profile = None
        self.required_channels = {}
        self.bus_command = []
        self.workspace = str(Path(workspace).resolve())
        self.process = None
        self.lock = threading.RLock()

    def status(self):
        running = self.process is not None and self.process.poll() is None
        external = discover_receivers(self.workspace, exclude=(self.process.pid,) if running else ())
        return {"running": running, "pid": self.process.pid if running else None,
                "channels": read_channels(self.workspace, ([self.process.pid] if running else []) + [p["pid"] for p in external]),
                "external": external, "state": "managed" if running else "external" if external else "stopped"}

    def _receiver_command(self):
        config_path = self.config_path
        independent = self.independent_feishu_config
        if independent is not None:
            if not isinstance(independent, str) or not independent.strip():
                raise HTTPException(422, "请在 desktop.independent_feishu_config 填写飞书接收配置的文件路径。")
            config_path = config_path.parent / independent
        try:
            config_path = config_path.resolve()
            config = load_config(config_path, resolve_credentials=False)
        except LoopProfileError as error:
            raise HTTPException(422, str(error)) from None
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            raise HTTPException(422, "无法读取 IM 接收配置，请检查配置文件路径和 YAML 格式。") from None
        args = [sys.executable, "-m", "im_bridge", "--config", str(config_path), "--no-api"]
        feishu_enabled = config.feishu.enabled
        if independent is not None:
            if not feishu_enabled:
                raise HTTPException(409, "独立接收配置未启用飞书消息，请检查接收配置。")
            try:
                require_safe_sqlite()
            except RuntimeError as error:
                raise HTTPException(409, str(error)) from None
            args.append("--feishu-only")
        elif not (feishu_enabled or config.dingtalk.enabled):
            raise HTTPException(409, "当前配置未启用任何 IM 接收通道。请在「连接设置」核对用于消息接收的配置文件。")
        if self.managed:
            # The receiver resolves its own credentials. Validate the same effective profile.
            config = load_config(config_path)
            config.api.enabled = False
            errors = validate_config(config)
            if errors:
                raise HTTPException(422, "IM 接收配置无效：" + "，".join(errors))
            self.required_channels = {}
            self.bus_command = []
            if feishu_enabled and config.feishu.mode == "cli":
                self.bus_command = [config.feishu.cli_path or "lark-cli"]
                if config.feishu.profile:
                    self.bus_command += ["--profile", config.feishu.profile]
            if config.feishu.enabled:
                self.required_channels["feishu"] = {"online"} if config.feishu.mode == "cli" else {"unverified", "online"}
            if independent is None and config.dingtalk.enabled:
                self.required_channels["dingtalk"] = {"online"} if config.dingtalk.mode == "stream" else {"unverified", "online"}
        return args

    def alive(self):
        child = self.process
        return child is not None and child.poll() is None

    def start_checked(self, cancel):
        try:
            if self.alive():
                # A failed subscriber can keep its supervisor alive. Retry with
                # fresh credentials/config and a new process-scoped heartbeat.
                self.stop()
            if cancel.is_set():
                return
            self.start()
        except HTTPException as error:
            raise StartupError(error.detail) from None
        deadline = time.monotonic() + 20
        missing = list(self.required_channels)
        while not cancel.is_set() and time.monotonic() < deadline:
            if not self.alive():
                raise StartupError("IM 接收进程已退出，请查看 logs/desktop-bridge.log。")
            snapshot = read_snapshot(self.workspace, [self.process.pid])
            rows = {row["platform"]: row for row in snapshot.get("channels", [])}
            missing = []
            for key, accepted in self.required_channels.items():
                row = rows.get(key, {})
                if row.get("state") in ("failed", "stopped"):
                    raise StartupError(row.get("detail") or f"{key} 接收器启动失败。")
                if row.get("state") not in accepted:
                    missing.append(key)
            if not missing:
                if any(row.get("state") == "unverified" for row in rows.values()):
                    return "接收进程已启动，部分平台仍待确认连接。"
                return
            cancel.wait(0.25)
        labels = {"feishu": "飞书消息", "dingtalk": "钉钉"}
        raise StartupError("未收到" + "、".join(labels[key] for key in missing) + "的就绪确认，请检查平台授权和连接。")

    def start(self):
        with self.lock:
            status = self.status()
            if status["running"]:
                return status
            if status["external"]:
                raise HTTPException(409, "本项目有外部 IM 进程运行，请在服务管理中查看并停止后重试。")
            args = self._receiver_command()
            log_dir = Path(self.workspace) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            child_env = os.environ.copy()
            child_env.pop("HARNESS_DESKTOP_TOKEN", None)
            child_env.pop("HARNESS_DESKTOP_PARENT", None)
            child_env.pop("CYBERSAM_RECEIVER_MEMORY", None)
            if self.memory_profile:
                child_env["CYBERSAM_RECEIVER_MEMORY"] = json.dumps(self.memory_profile)
            with (log_dir / "desktop-bridge.log").open("ab") as log:
                child = subprocess.Popen(
                    args, cwd=self.workspace, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    start_new_session=True, env=child_env,
                )
            owned = self.managed or self.independent_feishu_config is None
            if owned:
                self.process = child
            try:
                code = child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if not owned:
                    # Reap it if it exits while the desktop is open. Its lifetime
                    # and explicit stop use the existing external-process contract.
                    threading.Thread(target=child.wait, daemon=True).start()
                return self.status()
            raise HTTPException(500, f"Bridge 启动失败（退出码 {code}），请查看 logs/desktop-bridge.log。")

    def restart(self):
        with self.lock:
            if self.process is None or self.process.poll() is not None:
                raise HTTPException(409, "只能重试 App 正在管理的 IM 进程；请先开启服务。")
            self.stop()
            return self.start()

    def stop(self, *, report=True):
        with self.lock:
            if self.alive():
                bus = owned_feishu_bus(self.bus_command, self.process.pid)
                try:
                    os.killpg(self.process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    # Bridge closes admission, stops owned engineering children,
                    # then lets an in-flight reception finish its bounded turn.
                    self.process.wait(timeout=70)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
                release_feishu_bus(self.bus_command, bus)
            self.process = None
            if report:
                return self.status()


def create_app(config, config_path, workspace, token, agent=None, ready_file=None, *,
               desktop_agent_routing=False, manage_services=False):
    if not token:
        raise ValueError("Desktop API token required")
    if config.agent.type.lower() == "deepagents":
        try:
            require_safe_sqlite()
        except RuntimeError as error:
            raise StartupError(str(error)) from None
    loop_enabled = desktop_agent_routing and config.agent.loop_enabled
    services = DesktopServices(config, config_path, workspace) if manage_services else None
    store = DesktopStore(config)
    manager = BridgeProcess(config_path, workspace,
                            independent_feishu_config=config.independent_feishu_config if desktop_agent_routing else None,
                            managed=manage_services)
    if desktop_agent_routing and manage_services and config.independent_feishu_config:
        from .project_memory import service_ports
        ports = service_ports(config)
        if ports and config.service_token_env:
            manager.memory_profile = {"ports":ports,"token_env":config.service_token_env}
    router = None
    router_lock = threading.Lock()
    attachments = None
    attachment_lock = threading.Lock()
    document_watch = None
    if desktop_agent_routing and config.document_watch_root:
        from .document_watch import DocumentWatchBridge
        document_watch = DocumentWatchBridge(config)
        if services:
            services.add("documents", "文档监听", document_watch.start_checked, document_watch.alive)
    if services and (manager.independent_feishu_config is not None or config.feishu.enabled
                     or config.dingtalk.enabled):
        services.add("im", "IM 接收", manager.start_checked, manager.alive)

    def get_attachments():
        nonlocal attachments
        if config.agent.type.lower() != "deepagents" and not loop_enabled:
            raise HTTPException(409, "当前后端未启用图文接待。")
        with attachment_lock:
            if attachments is None:
                from .attachment_store import AttachmentStore
                attachments = AttachmentStore(config)
                attachments.cleanup()
        return attachments

    def get_router():
        nonlocal router
        with router_lock:
            if router is None:
                router = MessageRouter(config, agent)
        return router

    def authenticate(x_desktop_token: str = Header(default="")):
        if not hmac.compare_digest(x_desktop_token, token):
            raise HTTPException(401, "桌面连接认证失败")

    @asynccontextmanager
    async def lifespan(app):
        stop_memory = threading.Event()
        if desktop_agent_routing:
            from .work_ledger import run_worker
            from .group_context import cleanup_worker
            threading.Thread(target=cleanup_worker, args=(store, stop_memory),
                             daemon=True, name="opensam-group-cleanup").start()
            threading.Thread(target=run_worker, args=(store, stop_memory),
                             daemon=True, name="cybersam-work-memory").start()
        try:
            if document_watch is not None and not services:
                await run_in_threadpool(document_watch.start)
            if config.agent.type.lower() == "deepagents":
                from .engineering_runtime import P5Runtime
                from .reception_dispatcher import ReceptionDispatcher
                active = get_router()
                if active.dispatcher is None:
                    active.dispatcher = ReceptionDispatcher()
                active.runtime = P5Runtime(config, active, recover_desktop_pending=True)
                active.runtime.start()
                app.state.agent_admission.start()
            if services:
                services.open()
            yield
        finally:
            stop_memory.set()
            if services:
                await run_in_threadpool(services.cancel_startup)
            # Send Bridge its signal immediately while our own workers drain.
            bridge_stop = asyncio.create_task(run_in_threadpool(manager.stop, report=False))
            try:
                if document_watch is not None:
                    await run_in_threadpool(document_watch.stop)
                admission = getattr(app.state, "agent_admission", None)
                if admission is not None:
                    await run_in_threadpool(admission.stop)
                dispatcher = getattr(router, "dispatcher", None)
                runtime = getattr(router, "runtime", None)
                if dispatcher is not None:
                    dispatcher.close_admission()
                if runtime is not None:
                    await run_in_threadpool(runtime.stop, timeout=6)
                clean = dispatcher is None or await run_in_threadpool(dispatcher.stop, timeout=60)
                if clean and router is not None and router.registry is not None:
                    router.registry.close()
            finally:
                try:
                    await bridge_stop
                finally:
                    if services:
                        await run_in_threadpool(services.close)
                    if ready_file:
                        Path(ready_file).unlink(missing_ok=True)

    app = FastAPI(title="SAM Desktop", lifespan=lifespan, dependencies=[Depends(authenticate)])
    if document_watch is not None:
        from .document_watch import mount_document_watch
        mount_document_watch(app, document_watch)
    if desktop_agent_routing:
        from .project_workspace import mount_project_workspace
        mount_project_workspace(app, store)
        from .listener_controls import mount_listeners
        mount_listeners(app, store, manager)
    desktop_agents = None
    if desktop_agent_routing and config.agent.type.lower() == "codex" and config.codex.mode == "cli":
        from .desktop_agents import AgentSettings, DesktopAgents
        desktop_agents = DesktopAgents(store, config, get_router)
        from .sam_policy import mount_sam_policy
        from .memory_models import mount_memory_models
        from .work_ledger import mount as mount_work_ledger
        mount_sam_policy(app, store, desktop_agents)
        from . import group_context
        group_context.mount(app, store)
        from . import persona
        persona.mount(app, store, desktop_agents)
        from . import ding_inbox
        ding_inbox.mount(app, store, desktop_agents)
        mount_memory_models(app, store)
        mount_work_ledger(app, store)
        from .entry_permissions import mount_entry_permissions
        mount_entry_permissions(app, desktop_agents, config_path)
        from .component_setup import mount_setup
        mount_setup(app, desktop_agents, services)

        @app.get("/desktop-agents")
        def get_desktop_agents():
            return desktop_agents.public_settings()

        @app.put("/desktop-agents")
        async def save_desktop_agents(request: Request):
            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > 32 * 1024:
                    raise HTTPException(413, "Agent 设置过大。")
                raw.extend(chunk)
            try:
                proposed = AgentSettings.model_validate_json(raw)
            except ValidationError:
                raise HTTPException(422, "Agent 设置格式无效。点名标识使用英文字母、数字、短横线或下划线。") from None
            return await run_in_threadpool(desktop_agents.save, proposed)
        if loop_enabled:
            from .weixin_bot import WeixinPairing
            import httpx
            pairing = WeixinPairing(store)
            weixin_service = None

            def manage_weixin():
                nonlocal weixin_service
                if not services:
                    return
                from .desktop_services import LocalService
                with services.lock:
                    if weixin_service is not None:
                        weixin_service.stop()
                        services.mark("weixin", "failed")
                    else:
                        cwd = Path(__file__).resolve().parent.parent
                        spec = {"name": "个人微信", "command": [sys.executable, "-m", "im_bridge.weixin_bot", str(Path(config_path).resolve())],
                                "cwd": str(cwd)}
                        weixin_service = LocalService(spec, cwd, Path(workspace) / "logs")
                        services.add("weixin", "个人微信", weixin_service.start, weixin_service.alive)
                        services.helpers.append(weixin_service)

            if services:
                services.add("loop", "SAM · DeepSeek", lambda cancel: desktop_agents.loop.provider.check(), lambda: True)
                if not desktop_agents.loop.provider.connection().enabled:
                    services.mark("loop", "stopped", "已在配置引导停用。")
                if pairing.path.is_file():
                    manage_weixin()

            @app.get("/desktop-agents/weixin")
            def weixin_status():
                return {"state": "paired" if pairing.path.is_file() else "unpaired"}

            @app.post("/desktop-agents/weixin/pair")
            def weixin_pair():
                try:
                    return pairing.start()
                except (StartupError, httpx.HTTPError):
                    raise HTTPException(502, "未能获取微信绑定二维码，请检查网络后重试。") from None

            @app.post("/desktop-agents/weixin/poll")
            def weixin_poll(body: dict):
                pin = body.get("pin", "")
                if not isinstance(pin, str) or len(pin) > 12:
                    raise HTTPException(422, "配对数字格式无效。")
                try:
                    result = pairing.poll(pin)
                    if result["state"] == "confirmed" and services:
                        manage_weixin()
                        services.schedule(only="weixin")
                    return result
                except StartupError as error:
                    raise HTTPException(409, str(error)) from None

            @app.put("/desktop-agents/deepseek-key")
            async def set_deepseek_key(request: Request):
                from .deepseek_credentials import CredentialStoreError, LoopError
                raw = bytearray()
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 1024:
                        raise HTTPException(413, "凭据输入过长。")
                    raw.extend(chunk)
                try:
                    value = json.loads(raw)
                    if not isinstance(value, dict) or value.keys() != {"key"}:
                        raise ValueError
                    await run_in_threadpool(desktop_agents.loop.provider.save_key, value["key"])
                except CredentialStoreError as error:
                    raise HTTPException(503, str(error)) from None
                except LoopError as error:
                    raise HTTPException(422, str(error)) from None
                except (ValueError, UnicodeError):
                    raise HTTPException(422, "凭据输入格式无效。") from None
                if services:
                    services.recheck("loop")
                return JSONResponse({"saved": True}, headers={"Cache-Control": "no-store"})
    agent_read_model = None
    if config.agent.type.lower() == "deepagents":
        from .attachment_archive import mount_archive_api
        mount_archive_api(app,store,get_attachments)
        from .desktop_agent_api import mount_agent_api
        agent_read_model = mount_agent_api(app, config, store, get_router)

    @app.get("/capabilities")
    def capabilities():
        enabled = config.agent.type.lower() == "deepagents"
        if enabled:
            from .desktop_agent_api import FEATURES
            features = list(FEATURES)
            if config.agent.deepagents.memory_commit_mode == "deferred":
                features.append("memory_retry")
        features = ["image_attachments", "file_attachments", "attachment_archives", "ordered_message_parts", "paged_history", *features] if enabled else []
        if loop_enabled:
            features.extend(["deepseek_agent_loop", "image_attachments", "ordered_message_parts"])
        features.append("paged_conversations")
        if desktop_agents is not None:
            features.extend(("desktop_agent_routing", "entry_agent_permissions"))
        if document_watch is not None:
            features.append("document_watch")
        return {"history_contract": "paged-v1", "api_contract": "sam-agent-v1", "features": features,
                "limits": {"max_images": 4, "max_image_bytes": 10 * 1024 * 1024,
                           "max_image_pixels": 16_000_000, "max_total_image_bytes": 20 * 1024 * 1024,
                           "supported_image_mime_types": ["image/jpeg", "image/png", "image/webp"]},
                "poll_interval_ms": 2000}

    @app.post("/conversations/{cid}/files")
    @app.post("/conversations/{cid}/attachments")
    async def upload_attachment(cid: str, request: Request):
        # Parse only after the normal token dependency and conversation check.
        # Bound the entire stream before MIME parsing; no untrusted temp spool.
        if not store.conversation(cid):
            raise HTTPException(404, "会话不存在")
        storage = get_attachments()
        maximum = 10 * 1024 * 1024 + 64 * 1024
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise HTTPException(400, "无效上传长度") from None
        if length < 0 or length > maximum:
            raise HTTPException(413, "图片上传超出大小限制")
        content_type = request.headers.get("content-type", "")
        if not content_type.lower().startswith("multipart/form-data;") or "\r" in content_type or "\n" in content_type:
            raise HTTPException(415, "请以 multipart 上传图片和 upload_key")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > maximum:
                raise HTTPException(413, "图片上传超出大小限制")
            body.extend(chunk)
        try:
            parsed = BytesParser(policy=email_policy).parsebytes(
                ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode("ascii") + body)
            if not parsed.is_multipart() or parsed.defects:
                raise ValueError("invalid multipart")
            fields = {}
            for part in parsed.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if name not in {"file", "upload_key"} or name in fields or part.is_multipart() or part.defects:
                    raise ValueError("invalid field")
                fields[name] = part
            if set(fields) != {"file", "upload_key"}:
                raise ValueError("missing field")
            file = fields["file"]
            data = file.get_payload(decode=True)
            key_bytes = fields["upload_key"].get_payload(decode=True)
            if len(key_bytes) > 128 or file.get("content-transfer-encoding", "binary").lower() not in {"binary", "8bit"}:
                raise ValueError("invalid field encoding")
            upload_key = key_bytes.decode("utf-8")
            filename = file.get_filename() or "attachment"
        except (ValueError, TypeError, UnicodeError):
            raise HTTPException(422, "图片上传格式无效") from None
        from .attachment_store import AttachmentError
        try:
            result = await run_in_threadpool(storage.upload_file if request.url.path.endswith("/files") else storage.upload, cid, data, filename, upload_key, file.get_content_type())
        except AttachmentError as error:
            raise HTTPException(error.http_status, str(error)) from None
        return JSONResponse(result, status_code=201 if result.get("created") else 200)

    @app.get("/conversations/{cid}/attachments/{aid}")
    def read_attachment(cid: str, aid: str, mode: str = Query("preview", pattern="^(original|preview)$")):
        if not store.conversation(cid):
            raise HTTPException(404, "会话不存在")
        from .attachment_store import AttachmentError
        try:
            data, mime = get_attachments().read(cid, aid, mode)
        except AttachmentError as error:
            raise HTTPException(error.http_status, str(error)) from None
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
        if mode == "original" and mime == "application/octet-stream":
            headers["Content-Disposition"] = 'attachment; filename="attachment.bin"'
        return Response(data, media_type=mime, headers=headers)

    @app.get("/health")
    def health():
        return {"version": "1.3.0", "session_enabled": config.session.enabled,
                "dingtalk_stream": config.dingtalk.mode == "stream"}

    @app.get("/activity")
    def activity():
        return store.activity()

    @app.get("/bridge")
    def status():
        result = manager.status()
        if services:
            result["services"] = services.snapshot()
        return result

    if services:
        @app.post("/services/retry")
        def retry_services():
            services.schedule()
            return status()

    @app.post("/bridge/stop-external")
    def stop_external(body: ExternalStop):
        with manager.lock:
            try:
                stop_verified(manager.workspace, [p.model_dump() for p in body.processes])
            except ValueError as error:
                raise HTTPException(409, str(error))
        return manager.status()

    @app.post("/bridge/{action}")
    def control(action: str):
        if services and action in ("start", "stop", "restart"):
            with manager.lock:
                row = next((row for row in services.snapshot() if row["id"] == "im"), None)
                if row is None:
                    if action == "stop":
                        return status()
                    raise HTTPException(409, "当前配置未启用 IM 接收，请在连接设置中核对接收配置并重新连接。")
                if row["state"] in ("pending", "starting"):
                    raise HTTPException(409, "IM 正在启动，请稍后查看检查结果。")
                if action == "start" and row["state"] == "ready":
                    return status()
                if action == "stop":
                    manager.stop()
                    services.mark("im", "stopped")
                else:
                    services.mark("im", "failed")
                    services.schedule(only="im")
                return status()
        if action == "start":
            return manager.start()
        if action == "restart":
            return manager.restart()
        if action == "stop":
            return manager.stop()
        raise HTTPException(404)

    @app.get("/permissions/{platform}")
    def permissions(platform: str):
        if platform not in {"dingtalk", "feishu"}:
            raise HTTPException(404)
        return store.policy(platform)

    @app.put("/permissions/{platform}")
    def save_permissions(platform: str, body: dict):
        try:
            store.save_policy(platform, body)
        except (ValueError, TypeError) as error:
            raise HTTPException(422, str(error))
        return {"saved": True}

    @app.get("/directory/{platform}/organizations")
    def directory_organizations(platform: str):
        if platform not in {"dingtalk", "feishu"}:
            raise HTTPException(404)
        try:
            return Directory(config, store).organizations(platform)
        except DirectoryError as error:
            raise HTTPException(422, str(error))

    @app.get("/directory/{platform}/search")
    def directory_search(platform: str, kind: str = Query(pattern="^(user|group)$"),
                         q: str = Query(min_length=1, max_length=100), organization: str = Query(default="", max_length=300)):
        if platform not in {"dingtalk", "feishu"}:
            raise HTTPException(404)
        try:
            return Directory(config, store).search(platform, kind, q, organization)
        except DirectoryError as error:
            raise HTTPException(422, str(error))

    @app.get("/conversations")
    def conversations():
        return store.conversations()

    @app.get("/conversations/page")
    def conversation_page(limit: int = Query(50, ge=1, le=100), before_time: float | None = Query(None, ge=0, allow_inf_nan=False),
                          before_id: str = Query("", max_length=512), q: str = Query("",max_length=200),
                          source: str = Query("all", pattern="^(all|desktop|direct|group)$")):
        if (before_time is None) != (before_id == ""):
            raise HTTPException(422, "分页游标不完整")
        return store.conversation_page(before_time, before_id, q, source, limit)

    @app.post("/conversations")
    def new_conversation():
        if not config.session.enabled:
            raise HTTPException(409, "请先在配置中开启 session.enabled，才能保存并续接上下文。")
        r = get_router()
        msg = IncomingMessage(platform="desktop", text="", msg_type="text", chat_id=uuid.uuid4().hex,
                              sender_id="local-owner", sender_name="我（本机）", is_direct=True)
        cid, _, _ = store.receive(msg)
        session_id = r._get_or_create_default_session_id(msg)
        store.bind(cid, session_id)
        return store.conversation(cid)

    if desktop_agents is not None:
        from .work_board import mount as mount_work_board
        mount_work_board(app, store, desktop_agents, new_conversation)

    def decorate(cid, rows, platform):
        aliases = config.feishu.sender_display_names if platform == "feishu" else {}
        fallback = {"feishu": "飞书用户", "dingtalk": "钉钉用户"}.get(platform, "用户")
        for row in rows:
            if row["role"] == "user":
                identity = row["sender_id"]
                row["sender_display_name"] = (
                    display_name(aliases.get(identity), identity)
                    or display_name(row["sender_name"], identity)
                    or fallback
                )
        if config.agent.type.lower() == "deepagents" or loop_enabled:
            storage = get_attachments()
            attachments = storage.for_messages(cid, [row["message_key"] for row in rows])
            for row in rows:
                row["attachments"] = attachments[row["message_key"]]
            if agent_read_model is not None:
                agent_read_model().annotate_history(cid, rows)
        return rows

    @app.get("/conversations/{cid}/messages")
    def messages(cid: str, before: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
        conversation = store.conversation(cid)
        if not conversation:
            raise HTTPException(404, "会话不存在")
        return decorate(cid, store.messages(cid, before, limit), conversation["platform"])

    @app.get("/conversations/{cid}/history-sync")
    def history_sync(cid: str, cursor: str = Query("",max_length=2048), oldest: int = Query(0,ge=0)):
        from .history_sync import changes
        conversation = store.conversation(cid)
        if not conversation:
            raise HTTPException(404, "会话不存在")
        token, keys = changes(store,cid,cursor)
        rows = store.messages(cid,keys=keys,oldest=oldest) if keys is None or keys else []
        return {"cursor":token, "reset":keys is None, "messages":decorate(cid,rows,conversation["platform"]) if rows else []}

    pending_sends = set()

    def release_send(task):
        pending_sends.discard(task)
        if not task.cancelled():
            task.exception()  # A failed delivery is recorded by DesktopAgents in the original chat.

    @app.post("/conversations/{cid}/messages")
    async def chat(cid: str, request: Request, include_reply: bool = False):
        started = time.monotonic()
        conversation = store.conversation(cid)
        if not conversation:
            raise HTTPException(404, "会话不存在")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 512 * 1024:
                raise HTTPException(413, "消息请求超出大小限制")
            raw.extend(chunk)
        try:
            body = ChatRequest.model_validate_json(raw)
        except (ValidationError, ValueError):
            raise HTTPException(422, "消息请求格式无效") from None
        if conversation["platform"] == "feishu":
            raise HTTPException(409, "请在对应的飞书私聊或群聊中回复。")
        if not config.session.enabled or not conversation["session_id"]:
            raise HTTPException(409, "此记录没有可续接的会话，请新建对话。")
        if desktop_agents is not None and (conversation["platform"] == "desktop" or loop_enabled):
            storage = get_attachments() if loop_enabled else None
            if body.parts and not storage:
                raise HTTPException(422, "本机 Agent 路由需要一条非空文字消息。")
            from .attachment_store import AttachmentError
            try:
                parts = body.parts
                if any(p.get("type") not in ("text", "image", "file") or
                       (p["type"] == "text" and not isinstance(p.get("text"), str)) for p in parts):
                    raise HTTPException(422, "图文消息的内容格式无效。")
                text = "".join(p["text"] for p in parts if p["type"] == "text") if parts else body.text
                if body.text and body.text != text:
                    raise HTTPException(422, "文字与有序内容不一致。")
                if len(text) > 50000 or not (text.strip() or any(p["type"] != "text" for p in parts)):
                    raise HTTPException(422, "请输入有效长度的文字或添加图片。")
                message_id = body.client_message_id or uuid.uuid4().hex
                args = (cid, conversation["session_id"], text, message_id, parts, storage)
                if (conversation["platform"] == "desktop" and body.client_message_id and not include_reply
                        and request.headers.get("prefer") == "respond-async"):
                    # Signal only after durable message + execution admission. Do not tie a running
                    # Harness task to a URLSession deadline or a disconnected HTTP client.
                    loop = asyncio.get_running_loop()
                    admitted = loop.create_future()
                    def notify():
                        loop.call_soon_threadsafe(admitted.set_result, True)
                    send = asyncio.create_task(run_in_threadpool(desktop_agents.send, *args, admitted=notify))
                    pending_sends.add(send)
                    send.add_done_callback(release_send)
                    await asyncio.wait((send, admitted), return_when=asyncio.FIRST_COMPLETED)
                    if not send.done():
                        return JSONResponse({"saved": True, "client_message_id": message_id}, status_code=202)
                    await send
                else:
                    await run_in_threadpool(desktop_agents.send, *args,
                                            bound_session=conversation["session_id"] if conversation["platform"] != "desktop" else "")
            except AttachmentError as error:
                raise HTTPException(error.http_status, str(error)) from None
            if include_reply:
                rows = store.messages(cid, keys=[f"{cid}:{message_id}:reply"])
                reply = decorate(cid, rows, conversation["platform"])[0] if rows else None
                return {"saved": True, "reply": reply}
            return {"saved": True}
        parts = body.parts
        if parts or body.client_message_id:
            if config.agent.type.lower() != "deepagents":
                raise HTTPException(409, "当前后端不支持图文消息契约。")
            from .attachment_store import AttachmentError
            from .reception_store import ReceptionStore, ReceptionStoreError
            try:
                proposed = parts or [{"type": "text", "text": body.text}]
                turns = ReceptionStore(config, get_attachments())
                prior = turns.for_message(cid, cid + ":" + body.client_message_id) if body.client_message_id else None
                if prior:
                    # Identical retries remain valid after an attachment expires.
                    # accept checks immutable ordered-content hash before disk I/O;
                    # the router still owns any recovery and never re-acks a retry.
                    proposed_text = "".join(p.get("text", "") for p in proposed if p.get("type") == "text"
                                            and isinstance(p.get("text", ""), str))
                    retry = IncomingMessage("desktop", body.text or proposed_text, "text", cid, "local-owner",
                        history_conversation_id=cid, platform_msg_id=body.client_message_id, parts=proposed)
                    parts = turns.accept(retry, proposed)["input_parts"]
                else:
                    parts = get_attachments().validate_parts(cid, proposed)
            except (AttachmentError, ReceptionStoreError) as error:
                raise HTTPException(error.http_status, str(error)) from None
            part_text = "".join(p["text"] for p in parts if p["type"] == "text")
            if body.text and body.text != part_text:
                raise HTTPException(422, "文字与有序内容不一致")
        else:
            part_text = body.text
        text_limit = config.agent.deepagents.context_chars if config.agent.type.lower() == "deepagents" else 50000
        if len(part_text) > text_limit:
            raise HTTPException(413, "本轮文字内容超出长度限制，请缩短后重试。")
        if not part_text.strip() and not any(p["type"] in {"image", "file"} for p in parts):
            raise HTTPException(422, "消息不能为空")
        msg = IncomingMessage(platform="desktop", text=part_text, msg_type="image" if parts else "text", chat_id=cid,
                              sender_id="local-owner", sender_name="我（本机）", is_direct=True,
                              platform_msg_id=body.client_message_id or uuid.uuid4().hex, history_conversation_id=cid,
                              parts=parts)
        r = get_router()
        try:
            if config.agent.type.lower() == "deepagents":
                from .reception_store import ReceptionStore
                from .reception_dispatcher import ReceptionBusy
                turns = ReceptionStore(config, get_attachments())
                turn = await run_in_threadpool(turns.accept, msg, msg.parts or [{"type": "text", "text": msg.text}])
                identity = {"client_message_id": msg.platform_msg_id, "turn_id": turn["turn_id"],
                            "message_key": turn["source_message_key"],
                            "status_url": f"/conversations/{cid}/messages/{msg.platform_msg_id}/status"}
                try:
                    future = r.dispatcher.submit(cid, lambda: r.process(msg, target_session_id=conversation["session_id"]))
                except ReceptionBusy:
                    return JSONResponse(status_code=429, content={"saved": False, "accepted": True,
                        "code": "reception_queue_full", "message": "接待队列繁忙，消息已保存；请使用原消息编号查询或重试。", **identity})
                try:
                    # Timeout never cancels the owner thread or releases its lock.
                    await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(future)),
                        timeout=max(0.001, RECEPTION_WAIT_SECONDS - (time.monotonic() - started)))
                except asyncio.TimeoutError:
                    return JSONResponse(status_code=504, content={"saved": False, "accepted": True,
                        "code": "reception_wait_timeout", "message": "等待接待结果超时，消息已保存；请查询状态，勿作为新消息重发。", **identity})
            else:
                await run_in_threadpool(r.process, msg, target_session_id=conversation["session_id"])
        except Exception as error:
            from .attachment_store import AttachmentError
            from .reception_store import ReceptionStoreError
            if isinstance(error, (AttachmentError, ReceptionStoreError)):
                raise HTTPException(error.http_status, str(error)) from None
            raise HTTPException(500, "本轮执行失败，失败状态已记录，请查看日志。")
        return {"saved": True}

    @app.get("/conversations/{cid}/messages/{client_message_id}/status")
    def message_status(cid: str, client_message_id: str):
        if config.agent.type.lower() != "deepagents" or not store.conversation(cid):
            raise HTTPException(404, "接待记录不存在")
        from .reception_store import ReceptionStore
        turn = ReceptionStore(config, get_attachments()).for_message(cid, cid + ":" + client_message_id)
        if not turn:
            raise HTTPException(404, "接待记录不存在")
        return {"turn_id": turn["turn_id"], "client_message_id": turn["client_message_id"],
                "status": turn["status"], "result": turn["result"], "job_id": turn.get("job_id", ""),
                "context_update_id": turn.get("context_update_id", "")}

    def memory_queue(cid):
        if (config.agent.type.lower() != "deepagents" or config.agent.deepagents.memory_commit_mode != "deferred"
                or not store.conversation(cid)):
            raise HTTPException(404, "记忆队列不存在")
        from .memory_queue import MemoryQueue
        from .reception_store import ReceptionStore
        return MemoryQueue(ReceptionStore(config, get_attachments()))

    @app.get("/conversations/{cid}/memory-status")
    def memory_status(cid: str):
        return memory_queue(cid).status(cid)

    @app.post("/conversations/{cid}/memory/{seq}/retry")
    def memory_retry(cid: str, seq: int):
        from .reception_store import ReceptionStoreError
        try:
            memory_queue(cid).retry(cid, seq)
        except ReceptionStoreError as error:
            raise HTTPException(error.http_status, str(error)) from None
        get_router().runtime.wake()
        return {"accepted": True}

    @app.get("/conversations/{cid}/executions/{rid}/steps")
    def execution_steps(cid: str, rid: str, before: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100)):
        page = store.execution_steps(cid, rid, before, limit)
        if page is None:
            raise HTTPException(404, "处理记录不存在")
        return page

    return app


def bind_desktop_socket(port):
    """Keep the chosen socket open, eliminating a probe/rebind race."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        return sock
    except BaseException:
        sock.close()
        raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--port", type=int, default=18791)
    parser.add_argument("--ready-file", help="Private App handshake file; enables port fallback")
    parser.add_argument("--desktop-agent-routing", action="store_true")
    parser.add_argument("--manage-services", action="store_true")
    args = parser.parse_args()
    try:
        run_server(args)
    except Exception as error:
        if not args.ready_file:
            raise
        detail = startup_diagnostic(error)
        publish_startup_failure(args.ready_file, detail)
        raise SystemExit(detail) from None


def startup_diagnostic(error):
    if isinstance(error, StartupError):
        return str(error)
    if isinstance(error, FileNotFoundError):
        return "启动文件不存在，请检查工作区、Python 和配置文件路径。"
    if isinstance(error, PermissionError):
        return "无法访问启动文件或工作区，请检查目录访问权限。"
    if isinstance(error, yaml.YAMLError):
        mark = getattr(error, "problem_mark", None)
        where = f"（第 {mark.line + 1} 行）" if mark else ""
        return f"配置文件 YAML 格式无效{where}，请修正后重新连接。"
    if isinstance(error, LoopProfileError):
        return str(error)
    if isinstance(error, (AttributeError, TypeError, ValueError)):
        return "配置字段格式无效，请检查桌面配置和服务列表。"
    if isinstance(error, ModuleNotFoundError):
        return f"Python 环境缺少依赖 {error.name}。"
    if isinstance(error, OSError):
        return f"本地控制服务启动失败（系统错误 {error.errno}），请检查目录、日志和端口。"
    return f"本地控制服务启动失败（{type(error).__name__}），请检查 logs/desktop-control.log。"


def run_server(args):
    os.chdir(args.workspace)
    config = load_config(args.config)
    from .main import setup_logging
    # Fixed dedicated local log; do not overwrite the user's configuration file.
    config.logging.file = "logs/desktop-control.log"
    setup_logging(config)
    app = create_app(config, args.config, args.workspace, os.environ["HARNESS_DESKTOP_TOKEN"],
                     ready_file=args.ready_file, desktop_agent_routing=args.desktop_agent_routing,
                     manage_services=args.manage_services)
    import uvicorn
    parent = int(os.environ.get("HARNESS_DESKTOP_PARENT", "0"))
    if parent:
        def watch_parent():
            while True:
                time.sleep(2)
                if os.getppid() != parent:
                    os.kill(os.getpid(), signal.SIGTERM)
                    return
        threading.Thread(target=watch_parent, daemon=True).start()
    if not args.ready_file:
        uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, log_config=None,
                    timeout_graceful_shutdown=8)
        return
    with bind_desktop_socket(args.port) as sock:
        ready = Path(args.ready_file)
        # App provides a fresh private directory per launch. Publish atomically.
        temporary = ready.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as output:
            json.dump({"port": sock.getsockname()[1], "pid": os.getpid()}, output)
        os.replace(temporary, ready)
        try:
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None,
                                                  timeout_graceful_shutdown=8))
            server.run(sockets=[sock])
            if not server.started:
                raise StartupError("本地控制服务初始化失败，请查看 logs/desktop-launch.log。")
        finally:
            ready.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
