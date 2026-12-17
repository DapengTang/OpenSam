"""Credential-free, process-scoped runtime health for desktop observers."""
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time


def process_started(pid):
    return subprocess.run(['ps', '-p', str(pid), '-o', 'lstart='], capture_output=True,
                          text=True, timeout=3).stdout.strip()


class ChannelStatus:
    def __init__(self, workspace, *, store=None, scope=None):
        self.store = store
        self.applied = {}
        self.direct_allowed = None
        self.listener_store = str(store.path) if store else None
        self.listener_scope = scope
        self.path = Path(workspace) / 'data' / 'channel-status.json'
        self.pid, self.started = os.getpid(), process_started(os.getpid())
        self.channels = {}
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        threading.Thread(target=self._heartbeat, daemon=True, name='channel-health').start()

    def set(self, platform, state, detail):
        with self.lock:
            self.channels.setdefault(platform, {}).update(platform=platform, state=state, detail=detail, changed_at=time.time())
            self._write()

    def activity(self, platform, *, result=None):
        with self.lock:
            row = self.channels.get(platform)
            if row is not None:
                if result is None:
                    row["event_at"] = time.time()
                else:
                    row.update(result=result, result_at=time.time())
                # The periodic heartbeat publishes these fields with the connection state.

    def _write(self):
        data = dict(direct_allowed=self.direct_allowed, applied=self.applied, listener_store=self.listener_store, listener_scope=self.listener_scope, pid=self.pid, started=self.started, updated_at=time.time(), channels=list(self.channels.values()))
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as file:
                temp = file.name
                json.dump(data, file)
            os.replace(temp, self.path)
        finally:
            if temp and os.path.exists(temp): os.unlink(temp)

    def _heartbeat(self):
        while not self.done.wait(5):
            applied = {}
            direct_allowed = None
            if self.store is not None:
                from .listener_controls import read_rule
                try:
                    with self.store.connect() as db:
                        policy = self.store.policy("feishu", db)
                        cfg = self.store.config.feishu
                        if policy["direct_mode"] == "allowlist":
                            direct_allowed = any(not cfg.private_only or user["id"] == cfg.owner_open_id for user in policy["users"])
                        else:
                            direct_allowed = policy["direct_mode"] == "all"
                        applied = {"direct": read_rule(db, "direct").revision}
                except (OSError, sqlite3.Error, ValueError):
                    logging.getLogger(__name__).warning("Listener settings could not be confirmed")
            with self.lock:
                self.direct_allowed = direct_allowed
                self.applied = applied
                try: self._write()
                except OSError: logging.getLogger(__name__).warning('Unable to update channel health file')

    def close(self):
        self.done.set()
        with self.lock:
            for row in self.channels.values():
                if row['state'] != 'disabled':
                    row.update(state='stopped', detail='接收进程已停止', changed_at=time.time())
            self._write()


def read_channels(workspace, pids):
    unknown = [dict(platform=p, state='unknown' if pids else 'stopped',
                    detail='尚无当前进程的通道状态，请重试连接' if pids else 'IM 接收未开启', changed_at=0)
               for p in ('dingtalk', 'feishu')]
    data = read_snapshot(workspace, pids)
    rows = {c['platform']: c for c in data.get('channels', [])}
    standard = [rows.get(row['platform'], row) for row in unknown]
    return standard + [rows[key] for key in sorted(rows) if key.startswith('dingtalk-personal:')]


def read_snapshot(workspace, pids):
    try:
        data = json.loads((Path(workspace) / 'data' / 'channel-status.json').read_text())
        if data['pid'] in pids and 0 <= time.time() - data['updated_at'] < 20:
            if data['started'] and data['started'] == process_started(data['pid']):
                return data
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        pass
    return {}


class SafeStreamLog(logging.Handler):
    """Do not forward raw SDK records, URLs, connection tickets or exceptions."""
    def __init__(self, report):
        super().__init__(logging.ERROR)
        self.report = report

    def emit(self, record):
        if record.msg == "open connection failed": return  # reported by bounded connection request
        kind = record.exc_info[0].__name__ if record.exc_info else ''
        # SDK passes some failures as text, which is inspected but never emitted.
        try: raw = record.getMessage()
        except (TypeError, ValueError): raw = str(record.msg)
        if kind == 'ImportError' or 'python-socks' in raw:
            code, detail = 'dependency', '缺少代理依赖，请运行 macos/setup.sh 安装依赖，再重试连接。'
        elif '401' in raw or 'authFailed' in raw:
            code, detail = 'auth', '钉钉鉴权失败，请检查应用凭证后重试连接。'
        else:
            code, detail = 'connection', '钉钉连接失败，正在自动重试；请检查网络、系统代理和应用配置。'
        self.report('failed', detail)
        logging.getLogger(__name__).warning('DingTalk channel error: %s', code)
