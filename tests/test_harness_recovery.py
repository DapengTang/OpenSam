import os
import sys
import unittest
from unittest.mock import patch

import pytest

import test_loop_intake as intake
from im_bridge.agent_base import AgentResult
from im_bridge.harness_runner import HarnessError, run
from im_bridge.message_router import IncomingMessage
from im_bridge.progress import report_to
from im_bridge.deepseek_provider import LoopError, DeepSeekProvider

BOOT = """import json,sys,time
sys.stdin.read()
def event(kind, **kw):
    print(json.dumps(dict(type=kind, **kw)),flush=True)
event("session",sessionId="fake")
"""
END = 'event("final",sessionId="fake",reason={"kind":"completed"},text="ok")'


def simulate(root, script, **kw):
    return run([sys.executable, "-uc", BOOT + script], root, os.environ, "hi", **kw)


def test_active_stream_outlives_idle_window(tmp_path):
    events, ids = [], []
    with report_to(lambda *args: events.append(args)):
        result = simulate(
            tmp_path,
            """for i in range(8):
    event("status",step=i+1)
    event("thinking",text="must never be logged")
    time.sleep(.08)
"""
            + END,
            idle=0.4,
            on_session=ids.append,
        )
    assert result.text == "ok" and ids == ["fake"]
    assert "第 8 步" in str(events) and "must never" not in str(events)


@pytest.mark.parametrize(
    "body,code",
    [
        ("time.sleep(30)", "idle"),
        ('print("bad")', "protocol"),
        ('event("error",message="401 secret")', "auth"),
        ('event("error",message="model_not_found")', "model"),
        ('event("error",message="429")', "quota"),
        ('event("error",message="network connection failed")', "network"),
        ('event("error",message="unknown profile")', "profile"),
        ('event("error",message="sandbox permission denied")', "permission"),
        ('event("final",sessionId="wrong")', "session"),
        ("sys.exit(9)", "exit"),
        ("", "incomplete"),
        (END + "\nsys.exit(2)", "exit"),
    ],
)
def test_failures_do_not_echo_raw_output(tmp_path, body, code):
    with pytest.raises(HarnessError) as exc:
        simulate(tmp_path, 'print("secret",file=sys.stderr)\n' + body, idle=0.6)
    assert exc.value.code == code and "secret" not in str(exc.value)


class HarnessTests(unittest.TestCase):
    restart = intake.IntakeTests.restart
    send = intake.IntakeTests.send

    def setUp(self):
        intake.IntakeTests.setUp(self)
        self.cfg.agent.topic_routing = True
        self.restart()
        form = self.client.get("/component-setup/deepseek-harness").json()
        form.update(native=True, enabled=True, profile="headless")
        self.client.put("/component-setup/deepseek-harness", json=form).raise_for_status()
        self.client.put(
            "/project-workspace", json=dict(path=str(self.dir.resolve()), revision=0)
        ).raise_for_status()
        self.enterContext(patch("im_bridge.desktop_agents.application"))
        self.enterContext(patch.object(DeepSeekProvider, "json_reply", return_value={"choice": 0}))
        self.call = self.enterContext(patch("im_bridge.desktop_agents.execute_native", side_effect=self.fake))

    def fake(self, item, store, path, prompt, sid, *, write=False, on_session=None):
        sid = sid or "fake-" + str(self.call.call_count)
        on_session(sid)
        if "interrupt" in prompt:
            raise HarnessError("idle")
        return AgentResult(True, text="ok", native_session_id=sid, task_completed=True)

    def state(self):
        with self.routes.store.connect() as db:
            return [(r[0][:12], r[1]) for r in db.execute("SELECT topic,state FROM topic_jobs ORDER BY seq")]

    def test_resume_after_restart_and_dedup(self):
        result = self.send("/harness read interrupt", "initial")
        assert "超时" in result["text"]
        [(prefix, state)] = self.state()
        assert state == "review"
        self.restart()
        assert "/topic resume " + prefix in self.send("继续执行", "follow")["text"]
        assert "待核对" in self.send("/topic status " + prefix, "status")["text"]
        assert self.call.call_count == 1
        assert self.send("/topic resume " + prefix, "recover")["text"] == "ok"
        assert self.call.call_args.args[-1] == "fake-1"
        assert "interrupt" not in self.call.call_args.args[-2]
        assert not self.call.call_args.kwargs["write"]
        assert self.state() == [(prefix, "retired"), (prefix, "done")]
        self.send("/topic resume " + prefix, "recover")
        self.send("/topic resume " + prefix, "twice")
        assert self.call.call_count == 2

    def test_pre_upgrade_review_has_reset_without_replay(self):
        self.send("/harness read interrupt", "initial")
        prefix = self.state()[0][0]
        with self.routes.store.connect() as db:
            db.execute("DELETE FROM harness_receipts")
        answer = self.send("继续执行", "continue")["text"]
        assert "/topic reset " + prefix in answer and "/topic resume" not in answer
        self.send("/topic resume " + prefix, "refuse")
        self.send("/topic reset " + prefix, "reset")
        assert self.state()[0][1] == "retired" and self.call.call_count == 1

    def test_change_requires_explicit_desktop_grant(self):
        result = self.send("@deepseek 可以帮我把测试环境的时间窗改成3分钟吗", "change")
        assert "未执行变更" in result["text"]
        self.call.assert_not_called()
        assert self.send("/harness write 修改本地 demo 文件", "do")["text"] == "ok"
        assert self.call.call_args.kwargs["write"] and not self.call.call_args.args[-1]
        self.send("/harness read 查看 demo 文件", "next")
        assert not self.call.call_args.kwargs["write"]
        for platform in ("feishu", "dingtalk", "weixin"):
            msg = IncomingMessage(
                platform, "/harness write 修改文件", "text", "group", "local-owner", is_direct=True
            )
            with pytest.raises(LoopError):
                self.routes.loop.route(msg, self.cid, platform)
        msg = IncomingMessage(
            "desktop", "/harness write 修改生产数据库", "text", "local", "local-owner", is_direct=True
        )
        with pytest.raises(LoopError):
            self.routes.loop.route(msg, self.cid, "external")
        assert self.call.call_count == 2

    def test_interrupted_write_only_resumes_read_only(self):
        self.send("/harness write 修改本地文件 interrupt", "write")
        prefix = self.state()[0][0]
        self.send("/topic resume " + prefix, "check")
        assert self.call.call_args.args[-1] == "fake-1"
        assert not self.call.call_args.kwargs["write"]
        assert "禁止" in self.call.call_args.args[-2]

    def test_workspace_isolation(self):
        self.send("/harness read interrupt", "initial")
        prefix = self.state()[0][0]
        new = self.dir.resolve() / "next"
        new.mkdir()
        self.client.put("/project-workspace", json=dict(path=str(new), revision=1)).raise_for_status()
        result = self.client.post(
            f"/conversations/{self.cid}/messages",
            json={"text": "/topic resume " + prefix, "client_message_id": "other"},
        )
        assert result.status_code == 409
        assert self.call.call_count == 1

    def test_scoped_task_can_resume(self):
        self.send("/task new 例子 / 分析", "task")
        self.send("/harness read interrupt", "initial")
        prefix = self.state()[0][0]
        assert self.send("/topic resume " + prefix, "check")["text"] == "ok"
        assert self.call.call_args.args[-1] == "fake-1"

    def test_early_admission_returns_before_harness_and_saves_once(self):
        import asyncio
        import threading
        import httpx

        entered = threading.Event()
        release = threading.Event()

        def wait(*args, **kw):
            entered.set()
            assert release.wait(6)
            return self.fake(*args, **kw)

        self.call.side_effect = wait

        async def exercise():
            url = f"/conversations/{self.cid}/messages"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.client.app),
                headers={"X-Desktop-Token": "owner", "Prefer": "respond-async"},
                base_url="http://test",
            ) as client:
                payload = {"text": "/harness read example", "client_message_id": "same"}
                try:
                    response = await asyncio.wait_for(client.post(url, json=payload), 3)
                    assert response.status_code == 202 and response.json()["saved"]
                    assert await asyncio.to_thread(entered.wait, 1)
                    assert (await client.get(url)).json()[-1]["execution"]["state"] == "running"
                    assert (await client.post(url, json=payload)).status_code == 200
                finally:
                    release.set()
                for _ in range(50):
                    rows = (await client.get(url)).json()
                    if rows[-1]["role"] == "assistant":
                        break
                    await asyncio.sleep(0.05)
                assert len(rows) == 2 and rows[-1]["text"] == "ok"
                assert self.call.call_count == 1

        asyncio.run(exercise())


def test_dm_hard_limit_even_with_progress(tmp_path):
    with pytest.raises(HarnessError, match="超时"):
        simulate(tmp_path, """for i in range(20):
    event("status",step=i+1)
    time.sleep(.05)
""" + END, idle=1, total=.35)


@pytest.mark.skipif(sys.platform!="darwin",reason="macOS process isolation")
def test_dm_excludes_local_credentials(tmp_path):
    import subprocess
    from types import SimpleNamespace
    from im_bridge.native_clients import restricted_command
    store=SimpleNamespace(path=tmp_path/"app"/"data"/"db")
    probe=tmp_path/".codex"/"synthetic"
    probe.parent.mkdir()
    probe.write_text("test")
    args=restricted_command(["/bin/cat",str(probe)],store,tmp_path)
    result=subprocess.run(args,capture_output=True)
    assert result.returncode and not result.stdout
    allowed=restricted_command(["/bin/echo","ok"],store,tmp_path)
    assert subprocess.check_output(allowed).strip()==b"ok"
