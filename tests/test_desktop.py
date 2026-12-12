import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig, CodexConfig
from im_bridge.desktop_server import create_app, BridgeProcess
from im_bridge.desktop_store import DesktopStore
from im_bridge.message_router import IncomingMessage, MessageRouter


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(Path(self.tmp.name) / 'sessions.db')),
                             codex=CodexConfig(cli_working_dir=self.tmp.name))
        self.agent = Mock()
        self.agent.name = 'codex'
        self.agent.working_dir = self.tmp.name
        self.agent.execute.return_value = AgentResult(True, text='回答', native_session_id='native-test')
        self.store = DesktopStore(self.config)
        self.client = TestClient(create_app(self.config, 'unused.yaml', self.tmp.name, 'test-token', self.agent))
        self.client.headers['X-Desktop-Token'] = 'test-token'

    def message(self, ident='first'):
        return IncomingMessage(platform='dingtalk', text='你好', msg_type='text', chat_id='group',
                               sender_id='u1', sender_name='张三', sender_corp_id='corp', platform_msg_id=ident)

    def test_auth_every_desktop_route(self):
        client = TestClient(create_app(self.config, 'unused', self.tmp.name, 'secret', self.agent))
        for method, path in [('get', '/health'), ('get', '/activity'), ('get', '/bridge'), ('post', '/bridge/start'), ('post', '/bridge/stop-external'),
                             ('get', '/permissions/dingtalk'), ('put', '/permissions/dingtalk'),
                             ('get', '/conversations'), ('post', '/conversations'),
                             ('get', '/conversations/x/messages'), ('post', '/conversations/x/messages'),
                             ('get', '/conversations/x/executions/y/steps'),
                             ('get', '/conversations/x/memory-status'), ('post', '/conversations/x/memory/1/retry')]:
            response = getattr(client, method)(path)
            self.assertEqual(response.status_code, 401, path)

    def test_conversation_keyset_ties_filters_global_counts_and_legacy_response(self):
        with self.store.connect() as db:
            for cid, platform, direct in (("aaa","desktop",1),("bbb","feishu",0),("ccc","dingtalk",1),("ddd","desktop",1)):
                db.execute("INSERT INTO conversations VALUES (?,?,?,?,?,?,?,?)",(cid,platform,"",cid,"Example "+cid,direct,"",8))
        first = self.client.get("/conversations/page",params={"limit":2}).json()
        self.assertEqual([r["id"] for r in first["items"]],["ddd","ccc"])
        self.assertTrue(first["has_more"])
        second = self.client.get("/conversations/page",params={"before_time":8,"before_id":"ccc","limit":2}).json()
        self.assertEqual([r["id"] for r in second["items"]],["bbb","aaa"])
        self.assertFalse(second["has_more"])
        filtered = self.client.get("/conversations/page",params={"q":"EXAMPLE","source":"direct"}).json()
        self.assertEqual([r["id"] for r in filtered["items"]],["ccc"])
        self.assertEqual(filtered["counts"],{"all":4,"group":1,"direct":1,"desktop":2})
        self.assertEqual(len(self.client.get("/conversations").json()),4)
        self.assertEqual(self.client.get("/conversations/page?before_id=ccc").status_code,422)


    def test_feishu_history_is_read_only_and_comment_threads_are_hidden(self):
        features = self.client.get("/capabilities").json()["features"]
        self.assertNotIn("document_comment_history", features)
        self.assertNotIn("feishu_local_followups", features)
        chat = IncomingMessage("feishu", "正常私聊", "text", "oc_test", "ou_test", is_direct=True)
        cid, _, _ = self.store.receive(chat)
        self.store.bind(cid, "existing-session")
        route = f"/conversations/{cid}/messages"
        for payload in ({"text": "本机续问"}, {"text": "本机续问", "local_followup": True}):
            self.assertIn(self.client.post(route, json=payload).status_code, (409, 422))
        self.assertEqual([r["text"] for r in self.client.get(route).json()], ["正常私聊"])
        legacy = IncomingMessage("feishu", "旧评论", "text", "comment:doc:thread", "ou_test")
        old_id, _, _ = self.store.receive(legacy)
        self.assertEqual(self.client.get(f"/conversations/{old_id}/document-link").status_code, 404)
        self.assertEqual(self.client.get(f"/conversations/{old_id}/messages").status_code, 404)
        self.assertEqual(self.client.get("/conversations/page?source=document_comment").status_code, 422)
        page = self.client.get("/conversations/page").json()
        self.assertEqual(page["counts"], {"all": 1, "direct": 1})
        self.assertEqual([r["id"] for r in self.client.get("/conversations").json()], [cid])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0], 2)
        self.agent.execute.assert_not_called()

    def test_readable_im_titles_cover_existing_rows_and_late_names(self):
        group = IncomingMessage("feishu", "确认发布安排\n周五发版", "text", "oc_group", "ou_alice")
        direct = IncomingMessage("feishu", "", "image", "oc_private", "ou_alice",
                                 is_direct=True, local_files=["/private/attachment.jpg"])
        gid, _, _ = self.store.receive(group)
        did, _, _ = self.store.receive(direct)
        self.assertEqual(self.store.conversation(gid)["title"], "oc_group")
        self.assertEqual(self.store.conversation(did)["title"], "ou_alice")
        legacy = {row["id"]:row["title"] for row in self.client.get("/conversations").json()}
        self.assertEqual(legacy, {gid:"确认发布安排", did:"图片对话"})

        def search(q):
            return {r["id"]:r["title"] for r in self.client.get("/conversations/page",params={"q":q}).json()["items"]}

        self.assertEqual(search("图片对话"), {did:"图片对话"})
        self.assertEqual(search("ou_alice"), {did:"图片对话"})
        group.chat_title = "产品发布群"
        self.store.receive(group)
        self.assertEqual(search("产品发布群"), {gid:"产品发布群"})
        with self.store.connect() as db:
            db.execute("UPDATE chat_messages SET sender_name='小林' WHERE conversation_id=?", (did,))
        self.assertEqual(search("小林"), {did:"小林"})


    def test_history_sync_keeps_edits_paginates_and_recovers_from_missing_cursor(self):
        cid,key,_ = self.store.receive(self.message())
        url = "/conversations/"+cid+"/history-sync"
        first = self.client.get(url).json()
        self.assertTrue(first["reset"])
        self.assertEqual(first["messages"],self.client.get("/conversations/"+cid+"/messages").json())
        cursor = first["cursor"]
        self.assertEqual(self.client.get(url,params={"cursor":cursor}).json()["messages"],[])
        with self.store.connect() as db:
            db.execute("UPDATE chat_messages SET text='late' WHERE message_key=?",(key,))
        edit = self.client.get(url,params={"cursor":cursor}).json()
        self.assertFalse(edit["reset"])
        self.assertEqual([(r["message_key"],r["text"]) for r in edit["messages"]],[(key,"late")])
        hidden = self.client.get(url,params={"cursor":cursor,"oldest":first["messages"][0]["id"]+1}).json()
        self.assertEqual(hidden["messages"],[])
        with self.store.connect() as db:
            for n in range(300):
                db.execute("UPDATE chat_messages SET text=? WHERE message_key=?",(str(n),key))
            self.assertEqual(db.execute("SELECT count(*) FROM desktop_history_changes").fetchone()[0],256)
        self.assertTrue(self.client.get(url,params={"cursor":edit["cursor"]}).json()["reset"])
        other = self.client.post("/conversations").json()["id"]
        self.assertTrue(self.client.get(f"/conversations/{other}/history-sync",params={"cursor":cursor}).json()["reset"])
        for invalid in ("bad","e30=","bnVsbA=="):
            self.assertTrue(self.client.get(url,params={"cursor":invalid}).json()["reset"])
        self.assertEqual(self.client.get(url,headers={"X-Desktop-Token":"incorrect"}).status_code,401)

    def test_history_projects_sender_names_without_rewriting_messages(self):
        self.config.feishu.sender_display_names = {"ou_person": "示例用户"}
        first = IncomingMessage("feishu", "图片", "image", "oc_direct", "ou_person", is_direct=True)
        cid, _, _ = self.store.receive(first)
        url = f"/conversations/{cid}/messages"
        user = self.client.get(url).json()[0]
        self.assertEqual((user["sender_id"], user["sender_name"], user["sender_display_name"]),
                         ("ou_person", "", "示例用户"))
        synced = self.client.get(f"/conversations/{cid}/history-sync").json()["messages"][0]
        self.assertEqual(synced["sender_display_name"], "示例用户")
        self.assertEqual(self.store.messages(cid)[0]["sender_name"], "")
        self.config.feishu.sender_display_names = {}
        self.assertEqual(self.client.get(url).json()[0]["sender_display_name"], "飞书用户")

    def test_external_stop_validates_identity_request(self):
        self.assertEqual(self.client.post('/bridge/stop-external', json={'processes': []}).status_code, 422)
        identity = {'pid': 999999, 'fingerprint': 'a' * 64}
        with patch('im_bridge.desktop_server.stop_verified', side_effect=ValueError('identity changed')):
            self.assertEqual(self.client.post('/bridge/stop-external', json={'processes': [identity]}).status_code, 409)

    def test_long_reply_history_keeps_full_markdown(self):
        text = '# 完整报告\n' + '**内容**\n' * 1200
        self.agent.execute.return_value = AgentResult(True, text=text, native_session_id='native-long')
        router = MessageRouter(self.config, self.agent)
        self.addCleanup(router.registry.close)
        response = router.process(self.message())
        cid = self.store.conversations()[0]['id']
        self.assertEqual(response.text, text)
        self.assertEqual(self.store.messages(cid)[-1]['text'], text)

    def test_permission_hot_reload_and_revoke(self):
        router = MessageRouter(self.config, self.agent)
        policy = self.client.get('/permissions/dingtalk').json()
        policy['group_mode'] = 'deny'
        self.assertEqual(self.client.put('/permissions/dingtalk', json=policy).status_code, 200)
        router.process(self.message())
        self.agent.execute.assert_not_called()
        policy['group_mode'] = 'allowlist'; policy['groups'] = [{'id': 'group', 'name': '研发'}]
        self.client.put('/permissions/dingtalk', json=policy)
        router.process(self.message('second'))
        self.agent.execute.assert_called_once()
        restarted = DesktopStore(self.config)
        self.assertTrue(restarted.allows('dingtalk', False, 'group', 'u1'))
        self.assertFalse(restarted.allows('dingtalk', False, 'other', 'u1'))

    def test_stream_corporation_scope_and_no_allow_all(self):
        self.config.dingtalk.mode = 'stream'
        policy = self.store.policy('dingtalk')
        policy['direct_mode'] = 'allowlist'
        policy['users'] = [{'id': 'u1', 'corp_id': 'corp', 'name': '张三'}]
        self.store.save_policy('dingtalk', policy)
        self.assertTrue(self.store.allows('dingtalk', True, 'dm', 'u1', 'corp'))
        self.assertFalse(self.store.allows('dingtalk', True, 'dm', 'u1', 'other'))
        policy['direct_mode'] = 'all'
        with self.assertRaises(ValueError): self.store.save_policy('dingtalk', policy)

    def test_sender_history_dedup_and_desktop_continuation(self):
        router = MessageRouter(self.config, self.agent)
        router.process(self.message()); router.process(self.message())
        cid = self.client.get('/conversations').json()[0]['id']
        rows = self.client.get(f'/conversations/{cid}/messages').json()
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]['sender_id'], rows[0]['sender_name'], rows[0]['corp_id']), ('u1', '张三', 'corp'))
        self.assertEqual((rows[1]['role'], rows[1]['sender_id'], rows[1]['sender_name']), ('assistant', 'assistant', 'SAM'))
        response = self.client.post(f'/conversations/{cid}/messages', json={'text': '继续'})
        self.assertEqual(response.status_code, 200, response.text)
        ctx = self.agent.execute.call_args.kwargs['session_ctx']
        self.assertEqual(ctx.native_session_id, 'native-test')
        rows = self.client.get(f'/conversations/{cid}/messages').json()
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2]['sender_id'], 'local-owner')
        self.assertEqual(len(self.client.get('/conversations').json()), 1)
        older = self.client.get(f'/conversations/{cid}/messages?before={rows[2]["id"]}&limit=1').json()
        self.assertEqual(older[0]['id'], rows[1]['id'])

    def test_new_conversation_isolated_and_persists(self):
        one = self.client.post('/conversations').json()
        two = self.client.post('/conversations').json()
        self.assertNotEqual(one['session_id'], two['session_id'])
        self.assertEqual(self.client.post(f'/conversations/{one["id"]}/messages', json={'text': 'hi'}).status_code, 200)
        self.assertEqual(self.store.conversation(one['id'])['title'], 'hi')
        self.assertEqual(self.client.post(f'/conversations/{one["id"]}/messages', json={'text': ' '}).status_code, 422)
        self.assertEqual(len(DesktopStore(self.config).conversations()), 2)

    def test_failed_execution_recorded(self):
        self.agent.execute.side_effect = RuntimeError('failure')
        item = self.client.post('/conversations').json()
        response = self.client.post(f'/conversations/{item["id"]}/messages', json={'text': 'hello'})
        self.assertEqual(response.status_code, 500)
        rows = self.client.get(f'/conversations/{item["id"]}/messages').json()
        self.assertEqual(rows[-1]['status'], 'failed')

    def test_process_start_refuses_existing_bridge_without_killing(self):
        manager = BridgeProcess('config.yaml', self.tmp.name)
        with patch('im_bridge.desktop_server.discover_receivers', return_value=[{'pid': 123}]):
            with self.assertRaises(Exception) as error: manager.start()
            self.assertEqual(error.exception.status_code, 409)
        self.assertFalse(manager.stop()['running'])

    def test_owned_process_lifecycle_without_real_platform(self):
        # A temporary fake module exercises actual process groups and stop/wait.
        package = Path(self.tmp.name) / "im_bridge"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "__main__.py").write_text("import time; time.sleep(60)")
        config = Path(self.tmp.name) / "managed.yaml"
        config.write_text("dingtalk: {enabled: false}\nfeishu: {enabled: true}\n")
        manager = BridgeProcess(config, self.tmp.name)
        self.addCleanup(manager.stop)
        with patch('im_bridge.desktop_server.subprocess.run', return_value=Mock(stdout='')):
            started = manager.start()
            self.assertTrue(started['running'])
            self.assertEqual(manager.start()['pid'], started['pid'])
        child = manager.process
        self.assertFalse(manager.stop()['running'])
        self.assertIsNotNone(child.poll())

    def test_start_with_no_im_channels_explains_configuration_before_spawn(self):
        config = Path(self.tmp.name) / "desktop.yaml"
        config.write_text("dingtalk: {enabled: false}\nfeishu: {enabled: false}\napi: {enabled: true}\n")
        manager = BridgeProcess(config, self.tmp.name)
        with patch.object(manager, "status", return_value={"running": False, "external": []}), \
             patch("im_bridge.desktop_server.subprocess.Popen") as spawn:
            with self.assertRaises(HTTPException) as error:
                manager.start()
            self.assertEqual(error.exception.status_code, 409)
            self.assertIn("未启用任何 IM", error.exception.detail)
            spawn.assert_not_called()

    def test_agent_failure_marks_task_failed(self):
        router = MessageRouter(self.config, self.agent)
        self.addCleanup(router.registry.close)
        self.agent.execute.side_effect = RuntimeError('synthetic failure')
        with self.assertRaises(RuntimeError): router.process(self.message())
        self.assertEqual(router.registry.list_active_tasks(), [])
        self.assertEqual(self.store.messages(self.store.conversations()[0]['id'])[-1]['status'], 'failed')

    def test_permission_rechecked_after_stream_enqueue(self):
        from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
        self.config.dingtalk.mode = 'stream'
        self.config.dingtalk.robot_code = 'bot'
        router = MessageRouter(self.config, self.agent)
        self.addCleanup(router.registry.close)
        bot = DingTalkStreamBot(self.config.dingtalk, router, self.tmp.name)
        self.addCleanup(bot._feedback.shutdown)
        bot._set_status = Mock()
        event = dict(robotCode='bot', conversationId='group', msgId='queued', conversationType='2',
                     senderStaffId='u1', msgtype='text', text={'content':'hello'})
        self.assertTrue(bot.accept(event))
        policy = self.store.policy('dingtalk'); policy['group_mode'] = 'deny'
        self.store.save_policy('dingtalk', policy)
        bot._process(*bot._pending.get_nowait())
        self.agent.execute.assert_not_called()


if __name__ == '__main__': unittest.main()
