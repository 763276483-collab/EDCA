"""Phone actions over the real device gateway and disposable host/client DBs."""
import unittest
import secrets
from unittest.mock import patch
import test_p2d_r3_smart_collab as harness


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.t=harness.TestP2DR3SmartCollaboration()
        self.t.setUp()
        self.addCleanup(self.t.tearDown)
        self.app=self.t.app
        self.gid=self.t._create_team()["gid"]
        self.gw=self.app.device_link.gateway
        self.chat=self.app.group_chat
        self.calls=[]
        def answer(group,member,prompt,run):
            self.calls.append(member['member_id'])
            return {"ok":True,"text":"done"}
        self.chat._custom_executor=answer
        self.gw.grants={'p':['control','memory','chat'],'old':['memory','chat'],'control':['control'],'chat':['chat']}
        self.path='/api/groups/'+self.gid
        self.mobile='/api/mobile/v1/groups/'+self.gid+'/'
        self.members=self.app.active_db.list_group_members(self.gid)

    def call(self,method,path,body=None,peer='p',expected=200):
        code,res=self.gw.route(peer,dict(method=method,path=path,body=body or {}))
        self.assertEqual(code,expected,(path,res))
        return res

    def test_explicit_local_grant_and_revocation(self):
        for path in ('/api/settings','/api/connections/catalog','/api/sessions','/api/experience/overview'):
            self.call('GET',path,peer='old',expected=403)
        self.call('GET','/api/sessions',peer='control',expected=403)
        self.call('POST','/api/pause',{'mode':'private'},peer='chat',expected=403)
        self.gw.grant({'peer_id':'old','scopes':['control']},{'mode':'tsnet','peers':[{'id':'old'}]})
        self.assertIn('control',self.call('GET','/api/health',peer='old')['scopes'])
        self.assertTrue(self.call('POST','/api/pause',{'mode':'private'},peer='old')['settings']['private_mode'])
        self.gw.grant({'peer_id':'old','scopes':[]},{})
        self.call('POST','/api/pause',{'mode':'resume'},peer='old',expected=403)
        self.assertTrue(self.app.main_db.get_settings()['private_mode'])

    def test_no_unrelated_operations_or_local_secrets(self):
        settings=self.call('GET','/api/settings')['settings']
        self.assertNotIn('bge_model_dir',settings)
        self.assertNotIn('experience_config',settings)
        self.call('PATCH','/api/settings',{'bge_model_dir':'bad'},expected=400)
        self.call('PATCH','/api/settings',{'active_db_mode':'demo'},expected=400)
        self.call('PATCH','/api/settings',{'theme':'light'})
        self.assertEqual(self.call('GET','/api/settings')['settings']['theme'],'light')
        for path in ('/api/fs/open','/api/system/shutdown','/api/device-link/grant','/api/voice/tts/secret','/api/connections/config-apply'):
            self.call('POST',path,{},expected=403)
        self.call('GET','/api/export',expected=403)
        self.call('PATCH',self.path+'/policy',{'full_access_confirmed':True},expected=400)
        self.call('PATCH',self.path+'/policy',{'allow_network':True},peer='old',expected=403)
        self.call('PATCH',self.path+'/policy',{'confirm_tool_install':True})
        self.call('PATCH',self.mobile+'policy',{'agent_timeout_minutes':2},expected=400)
        self.call('PATCH',self.mobile+'policy',{'watchdog_check_minutes':2,'agent_timeout_minutes':120})

    def test_goal_lifecycle_and_scheduled_target(self):
        goal=self.call('POST',self.path+'/goals',{'title':'Release','acceptance':'Checks','assignee_member_id':self.members[0]['member_id']})['goal']
        path=self.path+'/goals/'+goal['goal_id']
        self.call('PATCH',path,{'status':'in_progress','progress_note':'abc'})
        self.assertEqual(self.call('GET',self.path)['goals'][0]['progress_note'],'abc')
        sched=self.call('POST',self.path+'/schedules',dict(schedule_type='interval',interval_minutes=1000,prompt='goals',advance_goals=True,enabled=False))['schedule']
        self.assertTrue(sched['advance_goals'])
        target=self.members[-1]['member_id']
        spath=self.path+'/schedules/'+sched['schedule_id']
        self.call('PATCH',spath,{'target_member_id':target,'advance_goals':False})
        self.assertEqual(self.call('GET',self.path)['schedules'][0]['target_member_id'],target)
        self.call('DELETE',spath)
        self.call('DELETE',path)
        self.assertFalse(self.call('GET',self.path)['goals'])

    def test_client_never_routes_group_to_host_and_request_is_idempotent(self):
        self.app.device_link.role_config.update(role='client', target_host='100.65.0.1')
        with patch.object(self.app.device_link,'call_host',side_effect=AssertionError('unexpected host request')) as remote:
            self.assertEqual(self.call('GET','/api/health')['device_role'],'client')
            self.assertIn('goal',self.call('GET',self.mobile+'capabilities')['modes'])
            body=dict(client_id='c'*32,request_id=secrets.token_hex(16),mode='council',council_rounds=1,content='test',budget={'max_calls':4})
            res=self.call('POST',self.mobile+'messages',body)
            again=self.call('POST',self.mobile+'messages',body)
            self.assertEqual(res,again)
            self.t._wait_idle(self.gid)
            self.assertEqual(len(self.calls),4)
            self.assertEqual(self.app.active_db.get_group_mission(res['mission_id'])['mode'],'council')
            remote.assert_not_called()

    def test_reject_bad_mode_and_parameters_before_dispatch(self):
        for patch_ in ({'mode':'bad'},{'mode':'goal','budget_minutes':500},{'mode':'council','target_member_id':self.members[0]['member_id']},
                       {'mode':'goal','delivery_mode':'interject'},{'max_steps':True},{'council_rounds':3}):
            req=dict(client_id='c'*32,request_id=secrets.token_hex(16),content='test',**patch_)
            self.call('POST',self.mobile+'messages',req,expected=400)
        self.assertFalse(self.calls)

    def test_handoff_and_controls(self):
        member=self.members[0]['member_id']
        self.call('POST',self.path+'/summarize-handoff',{'member_id':member},peer='chat',expected=403)
        self.call('POST',self.path+'/summarize-handoff',{'member_id':member})
        self.t._wait_idle(self.gid)
        self.assertEqual(self.calls,[member])
        self.call('POST',self.path+'/members/'+member+'/reset-session')
        self.call('GET','/api/sessions')
        self.call('GET','/api/recuration/jobs')
        self.call('GET','/api/experience/overview')


    def test_reconnect_after_local_reset_no_duplicate_start(self):
        from core.tsnet_bridge import TsnetHelperClient
        from unittest.mock import Mock
        cli=Mock()
        cli._request.side_effect=ConnectionResetError()
        cli.status.return_value={"state":"running"}
        self.assertEqual(TsnetHelperClient.start_engine(cli)["state"],"running")
        self.assertEqual(cli._request.call_count,1)
        cli._request.side_effect=[ConnectionAbortedError(),{"state":"running"}]
        cli.status.return_value={"state":"stopped"}
        self.assertEqual(TsnetHelperClient.start_engine(cli)["state"],"running")
        self.assertEqual(cli._request.call_count,3)

        cli._request.side_effect=ConnectionResetError()
        self.assertEqual(TsnetHelperClient.stop_engine(cli)["state"],"stopped")
        self.assertEqual(cli._request.call_count,4)
        cli.status.return_value={"state":"running"}
        cli._request.side_effect=[ConnectionAbortedError(),{"state":"stopped"}]
        self.assertEqual(TsnetHelperClient.stop_engine(cli)["state"],"stopped")
        self.assertEqual(cli._request.call_count,6)
