"""P6 asynchronous contract using temporary stores and synthetic models only."""
import importlib.util
if importlib.util.find_spec('langgraph') is None:
    import unittest
    raise unittest.SkipTest('Optional Deep Agents dependencies required')
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.desktop_server import create_app
from im_bridge.engineering_cancel import cancel_queued_job
from im_bridge.engineering_store import EngineeringStore, EngineeringStoreError
from im_bridge.message_router import MessageRouter
from im_bridge.reception_dispatcher import ReceptionBusy
from im_bridge.reception_store import TurnOwner


@dataclass
class ReceptionResult(AgentResult):
    engineering_job_id: str = ""


class SyntheticReception:
    name = 'synthetic-reception'
    def __init__(self):
        self.calls, self.entered, self.release = [], threading.Event(), threading.Event()
    def execute_reception(self, prompt, *, context, **kwargs):
        self.calls.append((prompt, context))
        if prompt=='slow':
            self.entered.set()
            if not self.release.wait(10): raise RuntimeError('synthetic timeout')
        if prompt.startswith('engineering'):
            receipt = context.engineering_submit({'goal':'只读检查合成项目'}, 'synthetic-tool')
            return ReceptionResult(True, text='工程任务已接收：'+receipt['job_id'],
                reception_status='engineering_queued', engineering_job_id=receipt['job_id'])
        return AgentResult(True, text='合成答复 '+prompt, reception_status='awaiting_user' if prompt=='missing' else 'answered')


class AsyncAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(self.root/'sessions.db')))
        self.config.agent.type='deepagents'; self.config.codex.cli_working_dir=str(self.root)
        self.agent = SyntheticReception(); self.routers=[]
        def router(*args):
            current=MessageRouter(*args);self.routers.append(current);return current
        p=patch('im_bridge.desktop_server.MessageRouter',side_effect=router);p.start();self.addCleanup(p.stop)
        # No lifespan means no engineering/outbox process can start during tests.
        self.app=create_app(self.config,'unused',self.root,'synthetic-token',self.agent)
        self.client=TestClient(self.app)
        self.app.state.agent_admission.interval=.03
        self.app.state.agent_admission.start()
        self.client.headers['X-Desktop-Token']='synthetic-token'
        self.addCleanup(self.client.close)
        self.addCleanup(self.close)
        self.cid=self.client.post('/conversations').json()['id']
        self.store=EngineeringStore(self.config)

    def close(self):
        self.agent.release.set()
        self.app.state.agent_admission.stop()
        for router in self.routers:
            router.dispatcher.stop(timeout=5);router.registry.close()

    def post(self,text='hello',key='one',cid=None,parts=None):
        return self.client.post(f'/conversations/{cid or self.cid}/turns',json={
            'client_message_id':key,'parts':parts if parts is not None else [{'type':'text','text':text}]})

    def completed(self,receipt):
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            response=self.client.get(receipt['status_url'])
            self.assertEqual(response.status_code,200,response.text)
            row=response.json()
            if row['status'] not in ('accepted','interpreting'):return row
            time.sleep(.01)
        self.fail('synthetic turn did not complete')

    def job(self,key='engineering',cid=None):
        response=self.post('engineering '+key,key,cid)
        self.assertEqual(response.status_code,202,response.text)
        turn=self.completed(response.json());self.assertEqual(turn['status'],'engineering_queued',turn)
        return turn,self.store.get(turn['job_ids'][0])

    def finish_job(self,job):
        claim=self.store.claim_for_execution(job['job_id'],TurnOwner.current(),execution_lock_held=True)
        claim=self.store.mark_launch_intent(claim)
        self.store.progress(claim,'step','status','合成公开步骤','只读检查中')
        claim=self.store.observe_native(claim,'synthetic-thread',self.routers[0].registry)
        return self.store.complete(claim,AgentResult(True,text='合成工程实际结果',native_session_id='synthetic-thread'))

    def test_async_accept_returns_before_model_and_preserves_fifo(self):
        start=time.monotonic();first=self.post('slow','first');elapsed=time.monotonic()-start
        self.assertEqual(first.status_code,202,first.text);self.assertLess(elapsed,1)
        self.assertTrue(self.agent.entered.wait(2))
        second=self.post('following','second');self.assertEqual(second.status_code,202)
        self.assertEqual(len(self.agent.calls),1)
        self.assertEqual(self.client.get(second.json()['status_url']).json()['status'],'accepted')
        self.agent.release.set()
        self.assertEqual(self.completed(first.json())['status'],'answered')
        self.assertEqual(self.completed(second.json())['status'],'answered')
        self.assertEqual([p for p,c in self.agent.calls],['slow','following'])

    def test_duplicate_identity_conflict_and_expired_image_retry(self):
        image=io.BytesIO();Image.new('RGB',(10,10),'red').save(image,format='PNG')
        uploaded=self.client.post(f'/conversations/{self.cid}/attachments',files={'file':('synthetic.png',image.getvalue(),'image/png')},data={'upload_key':'image'})
        aid=uploaded.json()['attachment_id'];parts=[{'type':'image','attachment_id':aid}]
        first=self.post(key='stable',parts=parts);self.assertEqual(first.status_code,202,first.text)
        self.completed(first.json())
        storage=self.store.reception.attachments
        (storage.root/(aid+'.preview')).unlink()
        retry=self.post(key='stable',parts=parts)
        self.assertEqual(retry.status_code,200,retry.text)
        self.assertEqual(retry.json()['turn_id'],first.json()['turn_id'])
        self.assertEqual(len(self.agent.calls),1)
        conflict=self.post('different','stable');self.assertEqual(conflict.status_code,409)

    def test_legacy_messages_and_activity_remain_decodable(self):
        response=self.client.post(f'/conversations/{self.cid}/messages',json={'text':'hello'})
        self.assertEqual(response.status_code,200,response.text);self.assertEqual(response.json(),{'saved':True})
        activity=self.client.get('/activity');self.assertEqual(activity.status_code,200)
        self.assertIsInstance(activity.json(),dict)
        messages=self.client.get(f'/conversations/{self.cid}/messages').json()
        self.assertEqual([m['role'] for m in messages],['user','assistant'])
        for row in messages:self.assertTrue({'text','files','status','created_at'}<=row.keys())
        self.assertEqual(messages[0]['reception']['status'],'answered')
        self.assertEqual(messages[0]['jobs'],[])
        self.assertIn('async_turns',self.client.get('/capabilities').json()['features'])

    def test_history_and_task_results_stay_with_origin_conversation(self):
        turn,job=self.job();self.finish_job(job)
        other=self.client.post('/conversations').json()['id']
        foreign=self.post('other conversation','other',other);self.completed(foreign.json())
        task=self.client.get(f'/conversations/{self.cid}/tasks/{job["job_id"]}').json()
        self.assertEqual(task['status'],'succeeded');self.assertIn('合成工程实际结果',task['result']['text'])
        self.assertEqual(task['progress'][0]['title'],'合成公开步骤')
        original=self.client.get(f'/conversations/{self.cid}/messages').json()
        self.assertTrue(any(r['jobs'] and r['jobs'][0]['job_id']==job['job_id'] for r in original))
        self.assertTrue(any(r['message_key']==task['result_message_key'] for r in original))
        self.assertNotIn(job['job_id'],json.dumps(self.client.get(f'/conversations/{other}/messages').json()))

    def test_cross_conversation_ids_and_private_fields_denied(self):
        turn,job=self.job();other=self.client.post('/conversations').json()['id']
        for path in (f'/conversations/{other}/turns/{turn["turn_id"]}',f'/conversations/{other}/tasks/{job["job_id"]}'):
            self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.post(f'/conversations/{other}/tasks/{job["job_id"]}/cancel',json={'request_id':'foreign'}).status_code,404)
        task=self.client.get(f'/conversations/{self.cid}/tasks/{job["job_id"]}').json()
        encoded=json.dumps(task)
        for field in ('owner_id','owner_pid','native_session_id','working_dir','request_json','identity_ref','destination_ref'):
            self.assertNotIn(field,encoded)
        self.assertNotIn(str(self.root),encoded)
        self.client.headers.pop('X-Desktop-Token')
        self.assertEqual(self.client.get(turn['status_url']).status_code,401)
        self.assertEqual(self.client.get('/activities').status_code,401)

    def test_events_are_ordered_paginated_and_public(self):
        turn,job=self.job();self.finish_job(job)
        secret='sk-'+'syntheticprivate'*3
        with self.store.reception.connect() as db:
            db.execute("INSERT INTO agent_events(event_id,conversation_id,turn_id,job_id,kind,payload_json,created_at) VALUES (?,?,?,?,?,?,?)",('synthetic-private-event',self.cid,turn['turn_id'],job['job_id'],'job.progress',json.dumps({'key':'x','kind':'status','title':'public','text':secret,'owner_pid':123,'provider_payload':secret,'api_key':secret}),time.time()))
        cursor,seen=0,[]
        while True:
            page=self.client.get(f'/conversations/{self.cid}/events',params={'after_seq':cursor,'limit':2}).json()
            self.assertLessEqual(len(page['events']),2)
            seen.extend(page['events']);cursor=page['next_seq']
            if not page['has_more']:break
        self.assertEqual([e['event_seq'] for e in seen],sorted({e['event_seq'] for e in seen}))
        encoded=json.dumps(seen);self.assertNotIn(secret,encoded);self.assertNotIn('provider_payload',encoded);self.assertNotIn('owner_pid',encoded)
        empty=self.client.get(f'/conversations/{self.cid}/events',params={'after_seq':cursor}).json()
        self.assertEqual(empty,{'events':[],'next_seq':cursor,'has_more':False})
        self.assertEqual(self.client.get(f'/conversations/{self.cid}/events?limit=101').status_code,422)

    def test_queue_full_keeps_stable_receipt_and_can_retry_same_identity(self):
        with patch.object(self.routers[0].dispatcher,'submit',side_effect=ReceptionBusy('synthetic full')):
            response=self.post('hello','stable')
        self.assertEqual(response.status_code,429,response.text)
        self.assertTrue(response.json()['accepted'])
        retry=self.post('hello','stable');self.assertEqual(retry.status_code,200)
        self.assertEqual(retry.json()['turn_id'],response.json()['turn_id'])
        self.assertEqual(self.completed(retry.json())['status'],'answered')
        self.assertEqual(len(self.agent.calls),1)

    def test_queue_full_without_retry_is_resumed_when_capacity_returns(self):
        from im_bridge.reception_dispatcher import ReceptionDispatcher
        old=self.routers[0].dispatcher;old.stop()
        self.routers[0].dispatcher=ReceptionDispatcher(workers=1,capacity=1)
        first=self.post('slow','occupies-slot');self.assertTrue(self.agent.entered.wait(2))
        other=self.client.post('/conversations').json()['id']
        pending=self.post('hello','overloaded',other)
        self.assertEqual(pending.status_code,429,pending.text)
        self.assertTrue(pending.json()['accepted'])
        self.agent.release.set();self.completed(first.json())
        # No second POST, no new message and no process restart.
        self.assertEqual(self.completed(pending.json())['status'],'answered')
        self.assertEqual(len(self.agent.calls),2)


    def test_read_queries_do_not_create_new_authority_tables(self):
        # A separate old desktop-only DB has no reception/engineering schema.
        from im_bridge.desktop_store import DesktopStore
        from im_bridge.agent_read_model import AgentReadModel, ReadModelNotFound
        config=Config(session=SessionConfig(db_path=str(self.root/'old'/'sessions.db')))
        config.agent.type='deepagents'
        desktop=DesktopStore(config)
        model=AgentReadModel(config,desktop)
        self.assertEqual(model.activities(),{'items':[],'has_more':False})
        with self.assertRaises(ReadModelNotFound):model.turn('unknown','unknown')
        with desktop.connect() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='agent_turns'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='engineering_jobs'").fetchone())

    def test_strict_parts_and_request_budgets(self):
        endpoint=f'/conversations/{self.cid}/turns'
        for body in ({'parts':[{'type':'text','text':'hi'}]}, {'client_message_id':'a','parts':[]},
                     {'client_message_id':'a','parts':[{'type':'image','attachment_id':'file:///private'}]},
                     {'client_message_id':'a','parts':[{'type':'text','text':'hi'}],'native_session_id':'forbidden'}):
            self.assertEqual(self.client.post(endpoint,json=body).status_code,422)
        self.assertEqual(self.post('x'*24001).status_code,413)
        self.assertEqual(self.client.post(endpoint,content=b' '*(512*1024+1)).status_code,413)
        self.assertFalse(self.agent.calls)

    def test_queued_cancel_is_idempotent_and_dispatching_is_rejected(self):
        _,job=self.job();path=f'/conversations/{self.cid}/tasks/{job["job_id"]}/cancel'
        result=self.client.post(path,json={'request_id':'stable-cancel'})
        self.assertEqual(result.status_code,200,result.text);self.assertEqual(result.json()['status'],'cancelled')
        self.assertFalse(result.json()['can_cancel'])
        self.assertEqual(self.client.post(path,json={'request_id':'stable-cancel'}).json(),result.json())
        with self.store.reception.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM engineering_results WHERE job_id=?',(job['job_id'],)).fetchone()[0],1)
        _,second=self.job('second');other=f'/conversations/{self.cid}/tasks/{second["job_id"]}/cancel'
        self.assertEqual(self.client.post(other,json={'request_id':'stable-cancel'}).status_code,409)
        claim=self.store.claim_for_execution(second['job_id'],TurnOwner.current(),execution_lock_held=True)
        self.assertEqual(self.client.post(other,json={'request_id':'busy'}).status_code,409)
        self.store.mark_launch_intent(claim)
        self.assertEqual(self.client.post(other,json={'request_id':'running'}).status_code,409)
        self.assertEqual(self.store.get(second['job_id'])['status'],'running')

    def test_cancellation_rolls_back_result_history_event_and_outbox_together(self):
        _,job=self.job();jid=job['job_id']
        with self.store.reception.connect() as db:
            db.execute("CREATE TRIGGER synthetic_cancel_failure BEFORE INSERT ON delivery_outbox BEGIN SELECT RAISE(ABORT,'synthetic storage failure'); END")
        path=f'/conversations/{self.cid}/tasks/{jid}/cancel'
        failed=self.client.post(path,json={'request_id':'retry'})
        self.assertEqual(failed.status_code,500)
        self.assertEqual(failed.json()['code'],'agent_api_failed')
        self.assertEqual(self.store.get(jid)['status'],'queued')
        self.assertIsNone(self.store.result(jid))
        with self.store.reception.connect() as db:
            self.assertFalse(db.execute("SELECT 1 FROM agent_events WHERE job_id=? AND kind IN ('job.result','job.cancelled')",(jid,)).fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM chat_messages WHERE message_key=?',('job:'+jid+':result',)).fetchone())
            db.execute('DROP TRIGGER synthetic_cancel_failure')
        self.assertEqual(self.client.post(path,json={'request_id':'retry'}).json()['status'],'cancelled')

    def test_activities_supersede_old_questions_and_do_not_expose_body(self):
        first=self.post('missing','question');question=self.completed(first.json())
        items=self.client.get('/activities').json()['items']
        self.assertTrue(any(i['turn_id']==question['turn_id'] and i['status']=='awaiting_user' for i in items))
        next_turn=self.post('hello','answer');self.completed(next_turn.json())
        self.assertFalse(any(i['turn_id']==question['turn_id'] for i in self.client.get('/activities').json()['items']))
        slow=self.post('slow','slow');self.assertTrue(self.agent.entered.wait(2))
        items=self.client.get('/activities').json()['items']
        self.assertTrue(any(i['turn_id']==slow.json()['turn_id'] for i in items))
        for item in items:
            self.assertEqual(set(item),{'kind','conversation_id','turn_id','job_id','status','delivery_status','updated_at'})
        self.agent.release.set();self.completed(slow.json())

    def test_delivery_failure_is_separate_from_successful_engineering(self):
        _,job=self.job();self.finish_job(job)
        with self.store.reception.connect() as db:
            db.execute("UPDATE delivery_outbox SET status='unknown',error_code='synthetic_unknown',updated_at=? WHERE job_id=?",(time.time()+1,job['job_id']))
        task=self.client.get(f'/conversations/{self.cid}/tasks/{job["job_id"]}').json()
        self.assertEqual(task['status'],'succeeded');self.assertEqual(task['delivery_status'],'unknown')
        self.assertGreater(task['updated_at'],self.store.get(job['job_id'])['updated_at'])
        self.assertEqual(task['deliveries'][0]['error_code'],'synthetic_unknown')
        self.assertTrue(any(item['job_id']==job['job_id'] and item['delivery_status']=='unknown' for item in self.client.get('/activities').json()['items']))

    def test_materialized_supplement_advances_public_dto_version(self):
        from im_bridge.engineering_service import materialize_context_updates
        _,parent=self.job();self.finish_job(parent)
        old_task=self.client.get(f'/conversations/{self.cid}/tasks/{parent["job_id"]}').json()
        response=self.post('/continue '+parent['job_id']+' 补充只读检查','supplement')
        turn=self.completed(response.json())
        self.assertEqual(turn['status'],'answered');self.assertTrue(turn['context_update_id'])
        self.assertEqual(turn['job_ids'],[])
        updated_task=self.client.get(f'/conversations/{self.cid}/tasks/{parent["job_id"]}').json()
        self.assertGreater(updated_task['updated_at'],old_task['updated_at'])
        materialize_context_updates(self.routers[0],self.store)
        materialized=self.client.get(turn['status_url']).json()
        self.assertEqual(len(materialized['job_ids']),1)
        self.assertGreater(materialized['updated_at'],turn['updated_at'])
        # The business receipt itself is still immutable; only this public
        # projection incorporates the later association's timestamp.
        self.assertEqual(self.store.reception.get(turn['turn_id'])['updated_at'],turn['updated_at'])

    def test_cancel_and_worker_claim_cannot_both_win(self):
        for index in range(4):
            _,job=self.job('race'+str(index));barrier=threading.Barrier(2)
            def cancel():
                barrier.wait()
                try:return cancel_queued_job(self.store,self.cid,job['job_id'],'cancel'+str(index))['status']
                except EngineeringStoreError as error:return error.code
            def claim():
                owner=TurnOwner.current();barrier.wait()
                return self.store.claim_for_execution(job['job_id'],owner,execution_lock_held=True)
            with ThreadPoolExecutor(max_workers=2) as pool:
                c=pool.submit(cancel);w=pool.submit(claim);cancelled,claimed=c.result(5),w.result(5)
            if cancelled=='cancelled':self.assertEqual(claimed['status'],'cancelled')
            else:
                self.assertEqual(cancelled,'job_not_cancellable');self.assertEqual(claimed['status'],'dispatching')
                self.store.shutdown(claimed)
                cancel_queued_job(self.store,self.cid,job['job_id'],'after-race'+str(index))


if __name__=='__main__':unittest.main()
