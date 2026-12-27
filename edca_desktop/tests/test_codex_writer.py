"""Run real child pipes with a simulated Codex CLI, never a paid model."""
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_p2d_r3_smart_collab as harness
from core.group_chat import _ActiveRun

SID = "11111111-2222-4333-a444-555555555555"
CHILD = r"""
import json,sys,time
from pathlib import Path
mode,sid=sys.argv[1:]
sys.stdin.buffer.read()
flag=Path('writer')
with open('attempts','a') as f:f.write(mode+'\n')
n=len(Path('attempts').read_text().splitlines())
if flag.exists() or mode=='busy' or (mode=='race' and n==1) or mode in ('partial','wrong','network'):
    if mode=='partial':print(json.dumps(dict(type='turn.started')))
    if mode=='wrong':sid='another'
    if mode!='network':
        print('ERROR codex_core::session: Failed to create session: thread-store conflict: thread '+sid+' already has an active writer',file=sys.stderr)
    print('ERROR codex_models_manager::manager: failed to refresh available models: request timed out',file=sys.stderr)
    sys.exit(1)
flag.touch()
print(json.dumps(dict(type='thread.started',thread_id=sid)))
print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text='done'))))
print(json.dumps(dict(type='turn.completed')),flush=True)
time.sleep(.55 if mode=='linger' else .01)
flag.unlink()
"""

class WriterTest(unittest.TestCase):
    def setUp(self):
        self.h=harness.TestP2DR3SmartCollaboration()
        self.h.setUp()
        self.addCleanup(self.h.tearDown)
        self.gid=self.h._create_team()['gid']
        self.db=self.h.app.active_db
        self.chat=self.h.app.group_chat
        self.group=self.db.get_group(self.gid)
        self.member=next(m for m in self.db.list_group_members(self.gid) if m['role']=='lead')
        self.db.update_group_member(self.member['member_id'],{'session_id':SID})
        self.member['session_id']=SID
        self.run1=_ActiveRun('test',self.gid)
        self.mode='linger'
        self.work=self.h.work_dir
        for p in (patch.object(self.chat,'_resolve_agent_info_fast',return_value={}),
                  patch('core.group_chat.build_group_agent_argv',side_effect=lambda **kw:([sys.executable,'-c',CHILD,self.mode,SID],b'test',None))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.drain)

    def drain(self):
        for _ in range(120):
            if not (self.work/'writer').exists():break
            time.sleep(.01)

    def attempts(self):
        f=self.work/'attempts'
        return len(f.read_text().splitlines()) if f.exists() else 0

    def invoke(self):
        return self.chat._invoke_member(self.group,self.member,'test',self.run1,timeout_sec=10)

    def test_fast_followup(self):
        self.assertTrue(self.invoke()['ok'])
        self.mode='normal'
        second=self.invoke()
        self.assertTrue(second['ok'],second)
        self.assertEqual(self.attempts(),2)

    def test_startup_conflict_under_one_call_budget(self):
        self.mode='race'
        res=self.chat.send_user_message(self.gid,'test',target_member_id=self.member['member_id'],budget={'max_calls':1})
        self.h._wait_idle(self.gid,timeout=12)
        mission=self.db.get_group_mission(res['mission_id'])
        self.assertEqual(self.attempts(),2)
        self.assertEqual((mission['status'],mission['calls_used'],mission['calls_reserved']),('completed',1,0))

    def test_no_replay_after_start_or_unrelated_failure(self):
        for i,mode in enumerate(['partial','wrong','network'],1):
            self.mode=mode
            self.assertFalse(self.invoke()['ok'])
            self.assertEqual(self.attempts(),i)

    def test_bounded_conflict(self):
        self.mode='busy'
        res=self.invoke()
        self.assertFalse(res['ok'])
        self.assertIn('占用',res['error'])
        self.assertEqual(self.attempts(),3)

    def test_cancellable_backoff(self):
        self.mode='busy'
        t=threading.Timer(.2,self.run1.cancel_event.set)
        t.start()
        try:
            res=self.invoke()
            self.assertFalse(res['ok'])
            self.assertEqual(self.attempts(),1)
            self.assertTrue(res.get('cancelled'))
        finally:t.join()

    def test_new_session_then_resume(self):
        self.member['session_id']=''
        self.assertTrue(self.invoke()['ok'])
        self.assertEqual(self.member['session_id'],SID)
        self.mode='normal'
        self.assertTrue(self.invoke()['ok'])
        self.assertEqual(self.attempts(),2)
