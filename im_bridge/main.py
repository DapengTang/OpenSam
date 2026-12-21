"""IM Bridge - connects DingTalk & Feishu to a local Codex tool.

Usage:
    python -m im_bridge                       # start bots + API server
    python -m im_bridge --dingtalk-only        # start only DingTalk bot
    python -m im_bridge --feishu-only           # start only Feishu bot
    python -m im_bridge --api-only              # start only the API server
    python -m im_bridge --config /path/to/config.yaml
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config_loader import load_config, validate_config


def setup_logging(config) -> None:
    level = getattr(logging, config.logging.level.upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]

    if config.logging.file:
        log_path = Path(config.logging.file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                str(log_path),
                maxBytes=config.logging.max_size_mb * 1024 * 1024,
                backupCount=config.logging.backup_count,
                encoding="utf-8",
            )
        )

    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


def start_dingtalk(config, router) -> threading.Thread | None:
    if not config.dingtalk.enabled:
        logging.info("DingTalk bot disabled, skipping")
        return None

    if config.dingtalk.mode == "stream":
        from .dingtalk_stream_bot import DingTalkStreamBot as DingTalkBot
    else:
        from .dingtalk_bot import DingTalkBot

    bot = DingTalkBot(
        config.dingtalk,
        router,
        config.server.file_storage,
    )

    def _run():
        status = getattr(router, "channel_status", None)
        if status: status.set("dingtalk", "connecting" if config.dingtalk.mode == "stream" else "unverified", "正在启动接收器，等待平台连接确认")
        try:
            bot.start()
        except Exception:
            logging.error("%s receiver failed", "dingtalk")
        finally:
            if status: status.set("dingtalk", "failed", "接收器已退出，请检查平台 CLI 登录与配置后重试连接")

    t = threading.Thread(target=_run, name="dingtalk-bot", daemon=True)
    t.receiver = bot
    t.start()
    logging.info("DingTalk bot thread started")
    return t


def start_feishu(config, router) -> threading.Thread | None:
    if not config.feishu.enabled:
        logging.info("Feishu bot disabled, skipping")
        return None

    from .feishu_bot import FeishuBot

    bot = FeishuBot(
        config.feishu,
        router,
        config.server.file_storage,
    )

    def _run():
        status = getattr(router, "channel_status", None)
        if status: status.set("feishu", "unverified", "飞书接收器启动中，尚未确认平台连接")
        try:
            bot.start()
        except Exception:
            logging.error("Feishu receiver failed")
        finally:
            if status: status.set("feishu", "failed", "飞书接收器已退出，请检查 lark-cli 版本、登录和配置后重试")

    t = threading.Thread(target=_run, name="feishu-bot", daemon=True)
    t.receiver = bot
    t.start()
    logging.info("Feishu bot thread started")
    return t


def start_api_server(config) -> threading.Thread | None:
    if not config.api.enabled:
        logging.info("API server disabled, skipping")
        return None

    from .api_server import init_app
    import uvicorn
    from .api_server import app

    init_app(config)

    def _run():
        uvicorn.run(
            app,
            host=config.api.host,
            port=config.api.port,
            log_level=config.logging.level,
            log_config=None,
        )

    t = threading.Thread(target=_run, name="api-server", daemon=True)
    t.start()
    logging.info("API server thread started on %s:%d", config.api.host, config.api.port)
    return t


def main():
    parser = argparse.ArgumentParser(description="IM Bridge - DingTalk & Feishu to Codex")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--dingtalk-only", action="store_true", help="Start only DingTalk bot")
    parser.add_argument("--feishu-only", action="store_true", help="Start only Feishu bot")
    parser.add_argument("--api-only", action="store_true", help="Start only the API server (no bots)")
    parser.add_argument("--no-api", action="store_true", help="Use an already running API control panel")
    args = parser.parse_args()

    receiver_lock = None
    if not args.api_only:
        from .process_control import ReceiverLock, discover_receivers
        # All receiver entry points share the same per-workspace singleton.
        try:
            receiver_lock = ReceiverLock(Path.cwd())
            if discover_receivers(Path.cwd()):
                raise RuntimeError("检测到同项目旧接收进程，请先停止旧进程。")
        except RuntimeError as error:
            parser.exit(1, str(error) + "\n")

    config = load_config(args.config)
    if args.no_api:
        config.api.enabled = False
    setup_logging(config)

    logger = logging.getLogger("main")
    logger.info("=== IM Bridge starting ===")

    errors = validate_config(config)
    if errors:
        for e in errors:
            logger.error("Config error: %s", e)
        logger.error("Fix config errors before starting. See config.example.yaml for reference.")
        sys.exit(1)

    threads: list[threading.Thread] = []
    channel_status = None
    router = None

    stop_event = threading.Event()

    def _signal_handler(sig, frame):
        logger.info("Received signal %s, shutting down...", sig)
        stop_event.set()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    logger.info("IM Bridge running. Press Ctrl+C to stop.")
    try:
        if args.api_only:
            t = start_api_server(config)
            if t:
                threads.append(t)
        else:
            from .message_router import MessageRouter

            # MessageRouter auto-creates agent via agent_factory based on config.agent.type
            router = MessageRouter(config)
            if config.agent.type.lower() == "deepagents":
                from .engineering_runtime import P5Runtime
                from .reception_dispatcher import ReceptionDispatcher
                if router.dispatcher is None:
                    router.dispatcher = ReceptionDispatcher()
                router.runtime = P5Runtime(config, router)
                router.runtime.start()
            from .channel_status import ChannelStatus
            from .listener_controls import receiver_scope
            channel_status = ChannelStatus(Path.cwd(), store=router.desktop_store, scope=receiver_scope(config))
            router.channel_status = channel_status
            for platform in ("dingtalk", "feishu"):
                enabled = getattr(config, platform).enabled and not (args.feishu_only if platform == "dingtalk" else args.dingtalk_only)
                channel_status.set(platform, "connecting" if enabled else "disabled", "等待连接" if enabled else "未启用")
            logger.info("Using agent: %s", router.agent.name)

            if args.dingtalk_only and args.feishu_only:
                logger.warning("--dingtalk-only and --feishu-only both set; starting both")

            start_dt = not args.feishu_only
            start_fs = not args.dingtalk_only

            replies = None
            if config.agent.type.lower() == "deepagents":
                from .reply_runtime import ReplyRuntime
                channels = [name for name, selected in (("dingtalk", start_dt), ("feishu", start_fs))
                            if selected and getattr(config, name).enabled]
                replies = router.reply_runtime = ReplyRuntime(config, router, channels)
            if start_dt:
                from .ding_inbox_runtime import start as start_inbox
                threads.extend(start_inbox(config, router))
                t = start_dingtalk(config, router)
                if t:
                    threads.append(t)
                from .personal_reply_bot import start_personal_replies
                threads.extend(start_personal_replies(config, router))
            if start_fs:
                t = start_feishu(config, router)
                if t:
                    threads.append(t)
            if replies is not None:
                replies.start()

            # Always start API server alongside bots (unless --api-only which already handled)
            t = start_api_server(config)
            if t:
                threads.append(t)

        if not threads:
            logger.error("Nothing to start. Check config.yaml enabled flags.")
            sys.exit(1)
        while not stop_event.is_set():
            dead_threads = []
            for t in threads:
                if not t.is_alive():
                    logger.warning("Thread %s died (continuing with remaining threads)", t.name)
                    dead_threads.append(t)
            # Remove dead threads but continue running as long as at least one is alive
            for t in dead_threads:
                threads.remove(t)
            if not threads:
                logger.error("All threads have died, shutting down")
                stop_event.set()
            stop_event.wait(timeout=5)
    finally:
        dispatcher = getattr(router, "dispatcher", None)
        runtime = getattr(router, "runtime", None)
        if dispatcher is not None:
            dispatcher.close_admission()
        replies = getattr(router, "reply_runtime", None)
        if replies is not None:
            replies.stop()
        if runtime is not None:
            runtime.stop(timeout=6)
        for thread in threads:
            stop = getattr(getattr(thread, "receiver", None), "stop", None)
            if stop:
                try:
                    stop()
                except Exception:
                    logger.exception("Receiver cleanup failed")
        clean = dispatcher is None or dispatcher.stop(timeout=60)
        if clean and router is not None and router.registry is not None:
            router.registry.close()
        if channel_status: channel_status.close()
        logger.info("IM Bridge stopped.")
        if receiver_lock:
            receiver_lock.close()


if __name__ == "__main__":
    main()
