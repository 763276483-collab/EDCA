import base64
import json
import secrets
import unittest
import zlib
from pathlib import Path
import test_p2d_r3_smart_collab as fixtures
from core.mobile_chat import CHUNK, MAX_FILE, PREFIX


class MobileTest(unittest.TestCase):
    def setUp(self):
        self.t = fixtures.TestP2DR3SmartCollaboration()
        self.t.setUp()
        self.addCleanup(self.t.tearDown)
        self.app = self.t.app
        self.team = self.t._create_team()
        self.gid = self.team["gid"]
        self.gw = self.app.device_link.gateway
        self.gw.grants = {"a": ["chat"], "b": ["chat"], "c": ["memory"]}
        self.calls = []
        def agent(**kw):
            self.calls.append(kw)
            return {"ok": True, "text": "OK"}
        self.app.group_chat._custom_executor = agent

    def call(self, op, body=None, status=200, peer="a", gid=None, method="POST"):
        path = PREFIX + (gid or self.gid) + "/" + op
        payload = {"client_id": "b"*32, **(body or {})}
        req = dict(path=path, method=method, body=payload if method=="POST" else body or {})
        self.assertLess(len(json.dumps(req).encode()), 131072)
        if peer:
            code, res = self.gw.route(peer, req)
        else:
            code, res = self.app.handle_request(method, path, {}, req["body"])
        self.assertEqual(code, status, res)
        return res

    def start(self, name, size, peer="a"):
        args = dict(size=size, name=name, upload_key=secrets.token_hex(16))
        uid = self.call("uploads", args, peer=peer)["upload_id"]
        self.assertEqual(self.call("uploads", args, peer=peer)["upload_id"], uid)
        return "uploads/"+uid+"/"

    def upload(self, name, data, peer="a"):
        op = self.start(name, len(data), peer)
        for offset in range(0, len(data), CHUNK):
            chunk = data[offset:offset+CHUNK]
            args = dict(offset=offset, data=base64.b64encode(chunk).decode())
            result = self.call(op+"chunk", args, peer=peer)
            if not offset:
                self.assertEqual(self.call(op+"chunk", args, peer=peer), result)
        args = dict(crc32=zlib.crc32(data))
        att = self.call(op+"finish", args, peer=peer)
        self.assertEqual(att, self.call(op+"finish", args, peer=peer))
        return att["attachment_id"]

    def test_video_and_photo(self):
        blobs=[secrets.token_bytes(16*1024*1024+7),b"photo",b"doc"]
        ids=[self.upload(n,b) for n,b in zip(["演示.mp4","图片.jpg","项目.pdf"],blobs)]
        q=dict(attachment_ids=ids, request_id="e"*32, budget={"max_calls":1},
               effort_mode="manual",manual_effort="high")
        r=self.call("messages",q)
        self.assertEqual(r,self.call("messages",q))
        self.t._wait_idle(self.gid)
        mission=self.app.active_db.get_group_mission(r["mission_id"])
        self.assertEqual((mission["calls_used"],mission["max_calls"],mission["status"]),(1,1,"completed"))
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]["member"]["_cli_effort_arg"],"high")
        self.assertEqual([Path(a["path"]).read_bytes() for a in mission["attachments"]],blobs)
        self.assertIn("演示.mp4",self.calls[0]["prompt"])

    def test_scope_and_cancel(self):
        op=self.start("测试.jpg",2)
        self.call(op+"cancel",status=404,peer="b")
        self.call(op+"cancel",status=404,peer=None)
        self.call(op+"cancel",status=404,gid=self.t._create_team()["gid"])
        self.gw.grants["a"]=[]
        self.call(op+"cancel",status=403)
        self.gw.grants["a"]=["chat"]
        self.call(op+"cancel")
        self.assertFalse(list(self.app.mobile_chat.root.glob("*.part")))
        self.call("capabilities",method="GET",peer="c",status=403)

    def test_size_and_replay(self):
        for size in [0,MAX_FILE+1]:
            self.call("uploads",dict(size=size),413)
        op=self.start("数据",2)
        self.call(op+"chunk",dict(offset=1,data="YQ=="),409)
        self.call(op+"chunk",dict(offset=0,data="YQ=="))
        self.call(op+"chunk",dict(offset=0,data="Yg=="),409)
        self.call(op+"finish",dict(crc32=0),409)
        self.call(op+"chunk",dict(offset=1,data="Yg=="))
        self.call(op+"finish",dict(crc32=1),409)
        self.app.mobile_chat.next_gc=0
        for item in self.app.mobile_chat.items.values(): item["touched"]-=4000
        self.app.mobile_chat.cleanup()
        self.assertFalse(list(self.app.mobile_chat.root.glob("*.part")))

    def test_policy_and_direct(self):
        r=self.call("policy",dict(auto_effort_enabled=True,quota_max_retries=2),method="PATCH")
        self.assertEqual(r["policy"]["quota_max_retries"],2)
        uid=self.upload("资料.txt",b"abc",None)
        body=dict(request_id="c"*32,content="检查文本",attachment_ids=[uid])
        self.call("messages",body,409)
        self.call("messages",dict(body,request_id="a"*32,budget={"max_calls":0}),400,peer=None)
        self.call("messages",dict(body,request_id="b"*32,attachments=[{"path":"invalid"}]),400,peer=None)
        self.call("messages",body,peer=None)
        self.t._wait_idle(self.gid)
        self.assertEqual(len(self.calls),1)
        self.assertEqual(self.calls[0]["member"]["_cli_effort_arg"],"low")


    def test_max_file(self):
        op=self.start("容量验证.mp4", MAX_FILE)
        block=bytes(range(256))*(CHUNK//256)
        encoded=base64.b64encode(block).decode()
        crc=0
        for pos in range(0,MAX_FILE,CHUNK):
            self.call(op+"chunk",dict(offset=pos,data=encoded))
            crc=zlib.crc32(block,crc)
        r=self.call(op+"finish",dict(crc32=crc))
        sent=self.call("messages",dict(request_id="2"*32,attachment_ids=[r["attachment_id"]]))
        self.t._wait_idle(self.gid)
        att=self.app.active_db.get_group_mission(sent["mission_id"])["attachments"][0]
        with open(att["path"],"rb") as f:
            for pos in range(0,MAX_FILE,CHUNK):
                self.assertEqual(f.read(CHUNK),block)
            self.assertEqual(f.read(1),b'')

    def test_queue(self):
        import threading
        entered,finish=threading.Event(),threading.Event()
        def block(**kw):
            self.calls.append(kw)
            entered.set()
            finish.wait(5)
            return dict(ok=True,text="OK")
        self.app.group_chat._custom_executor=block
        self.call("messages",dict(request_id="a"*32,content="first"))
        try:
            self.assertTrue(entered.wait(3))
            uid=self.upload("排队.txt",b"queue")
            r=self.call("messages",dict(request_id="b"*32,content="second",attachment_ids=[uid],budget={"max_calls":1}))
            self.assertTrue(r["queued"])
        finally:
            finish.set()
        import time
        for i in range(250):
            m=self.app.active_db.get_group_mission(r["mission_id"])
            if m["status"]=="completed":break
            time.sleep(.02)
        self.assertEqual((m["calls_used"],m["max_calls"],m["status"]),(1,1,"completed"))
        self.assertEqual(Path(m["attachments"][0]["path"]).read_bytes(),b"queue")
        self.assertIn("排队.txt",self.calls[-1]["prompt"])

    def test_wakeup_policy_and_pool(self):
        self.call("policy",dict(quota_max_retries=31),400,method="PATCH")
        self.call("policy",dict(quota_auto_wakeup=True,quota_max_retries=3),method="PATCH")
        self.call("messages",dict(request_id="f"*32,content="invalid",budget=dict(window_budgets=[dict(agent_type="codex",pool="gemini",window_key="5h",max_pct_points=2)])),400)
        self.assertFalse(self.calls)
        r=self.call("messages",dict(request_id="1"*32,content="check",
              budget=dict(window_budgets=[dict(agent_type="antigravity",pool="gemini",window_key="weekly",max_pct_points=8)])))
        self.t._wait_idle(self.gid)
        m=self.app.active_db.get_group_mission(r["mission_id"])
        self.assertEqual(m["budget_state"]["windows"]["antigravity:gemini:weekly"]["max_pct_points"],8)
        self.assertEqual(m["status"],"completed")


    def test_authenticated_transports(self):
        from core import daemon
        from http.client import HTTPConnection
        from unittest.mock import patch
        import threading
        with patch.object(daemon, "EDCACoreApp", return_value=self.app):
            srv,_,port=daemon.run_daemon_server(data_dir=str(self.t.data_dir))
        thread=threading.Thread(target=srv.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        gateway_port,key=self.gw.start()
        for private in [True,False]:
            def post(action, data, auth=True):
                path=PREFIX+self.gid+"/"+action
                body=dict(client_id="a"*32, **data)
                headers={"Content-Type":"application/json"}
                if private:
                    headers.update({"X-Link-Key":key if auth else "bad","X-Link-Peer":"a"})
                    body=dict(method="POST",path=path,body=body)
                    path="/request"
                else:
                    headers["X-EDCA-Token"]=self.app.master_secret if auth else "bad"
                conn=HTTPConnection("127.0.0.1",gateway_port if private else port,timeout=5)
                try:
                    payload=json.dumps(body).encode()
                    self.assertLessEqual(len(payload),131072)
                    conn.request("POST",path,payload,headers)
                    resp=conn.getresponse()
                    result=json.loads(resp.read())
                    self.assertEqual(resp.status,200 if auth else (403 if private else 401),result)
                    return result
                finally:
                    conn.close()
            args=dict(size=CHUNK,name="phone.mp4",upload_key=secrets.token_hex(16))
            post("uploads",args,False)
            uid=post("uploads",args)["upload_id"]
            prefix="uploads/"+uid+"/"
            raw=secrets.token_bytes(CHUNK)
            post(prefix+"chunk",dict(offset=0,data=base64.b64encode(raw).decode()))
            post(prefix+"finish",dict(crc32=zlib.crc32(raw)))
            mid=post("messages",dict(request_id=secrets.token_hex(16),attachment_ids=[uid]))["mission_id"]
            self.t._wait_idle(self.gid)
            att=self.app.active_db.get_group_mission(mid)["attachments"][0]
            self.assertEqual(Path(att["path"]).read_bytes(),raw)
        self.assertEqual(len(self.calls),2)

