"""Workflow integration tests. All storage is temporary; mock only the agent transport."""
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from core.daemon import run_daemon_server


def step(kind, sid="a", **extra):
    return dict(id=sid, kind=kind, title=kind, **extra)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, EDCA_MODEL_MODE="on_demand", EDCA_DISABLE_MIRROR_SYNC="1",
                         EDCA_DISABLE_MODEL_AUTOLOAD="1")
        env.start()
        self.addCleanup(env.stop)
        self.server, self.app, _ = run_daemon_server(data_dir=tmp.name)
        self.addCleanup(self.app.close)
        self.addCleanup(self.server.server_close)
        self.base = "/api/workflows"
        self.path = self.base

    def call(self, method, suffix="", code=200, **data):
        status, result = self.app.handle_request(method, self.path + suffix, {}, data)
        self.assertEqual(status, code, result)
        return result

    def create(self, *steps, **extra):
        flow = self.call("POST", name="测试", steps=list(steps), **extra)["flow"]
        self.path += "/" + flow["id"]
        return flow

    def launch(self, value=""):
        return "/runs/" + self.call("POST", "/runs", version=1, input=value, confirmed=True)["id"]

    def wait(self, path, status="complete"):
        for _ in range(150):
            run = self.call("GET", path)["run"]
            if run["status"] == status:
                return run
            time.sleep(.02)
        self.fail(str(run))

    def test_local(self):
        self.create(step("clean"), step("filter", "b", text="A"), step("checklist", "c"),
                    step("text", "d", text="结果\n{{prev}}"))
        run = self.wait(self.launch(" A {{date}}\nA {{date}}\nB"))
        self.assertEqual(run["result"], "结果\n- [ ] A {{date}}")
        self.assertEqual(len(run["trace"]), 4)
        self.call("DELETE", "/runs/" + run["id"])
        self.assertEqual(self.call("GET", "/runs")["runs"], [])

    def test_review(self):
        self.create(step("review"), step("text", "b", text="{{prev}}!"))
        path = self.launch("test")
        self.wait(path, "waiting")
        self.call("POST", "/runs", 400, version=1)
        self.call("POST", path + "/approve", 400, value="bad", index=0)
        self.call("POST", path + "/approve", value="OK", index=1)
        self.assertEqual(self.wait(path)["result"], "OK!")
        path = self.launch()
        self.wait(path, "waiting")
        self.call("POST", path + "/stop")
        self.wait(path, "cancelled")

    def test_branch(self):
        self.create(step("clean"), step("condition", "b", text="retry", yes="a", no="end", limit=1))
        self.assertEqual(self.wait(self.launch("ok"))["result"], "ok")
        self.assertIn("回跳", self.wait(self.launch("retry"), "failed")["error"])

    def test_versions_and_schedule(self):
        flow = self.create(step("clean"), daily="12:34", input="secret\nsecret")
        self.assertEqual(flow["daily"], "")
        self.call("POST", "/schedule", 400, version=1, daily="12:34")
        self.call("POST", "/schedule", version=1, daily="12:34", confirmed=True)
        for _ in range(3):
            self.app.workflows.tick("2000-01-01T12:34")
        runs = self.call("GET", "/runs")["runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(self.wait("/runs/"+runs[0]["id"])["result"], "secret")
        self.assertEqual(self.call("PATCH", **flow)["flow"]["daily"], "")
        self.call("PATCH", "", 400, **flow)
        self.assertEqual(len(self.call("GET", "/versions")["versions"]), 2)
        self.call("DELETE", version=2)
        self.assertEqual(self.call("GET", "/versions")["versions"], [])

    def test_ai_and_secret(self):
        self.create(step("ai", text="rewrite {{prev}}", agent="codex"), step("ai","b",text="review",agent="dsh"))
        self.call("POST", "/runs", 400, version=1)
        with patch.object(self.app.study_chat, "handle", side_effect=[
            (200, dict(state="complete", text="answer")), (200, dict(state="complete", text="reviewed"))]) as invoke:
            self.assertEqual(self.wait(self.launch("password=abcdefgh"))["result"], "reviewed")
            self.assertNotIn("abcdefgh", invoke.call_args_list[0].args[2]["prompt"])
            self.assertIn("answer", invoke.call_args_list[1].args[2]["prompt"])

    def test_validation(self):
        for steps in ([step("shell")], [step("clean"), step("clean")],
                      [step("condition", text="a", no="nonexistent")],
                      [step("brief"), step("ai", "b", text="read", agent="codex")]):
            self.call("POST", code=400, steps=steps, name="test")
        self.call("POST", "/preview", name="draft", steps=[step("checklist")])
        self.assertFalse(self.call("GET")["flows"])

    def test_scope(self):
        self.assertEqual(self.app.handle_request("GET",self.base,{}, {},mobile_peer="mock")[0],403)
        self.create(step("review"))
        path = self.launch()
        self.wait(path, "waiting")
        self.app.main_db.update_settings({"private_mode": True})
        self.call("GET", path, 403)
        time.sleep(.65)
        self.app.main_db.update_settings({"private_mode": False})
        self.wait(path, "cancelled")

    def test_brief(self):
        self.create(step("brief"))
        self.assertIn("学习简报", self.wait(self.launch())["result"])

    def test_patterns_only_reveal_agent_order(self):
        db = self.app.main_db
        gid = db.create_group("测试")["group_id"]
        for rid in ("one", "two"):
            for agent in ("codex", "antigravity"):
                db.add_group_message(gid, "agent", "private", "private text", run_id=rid, agent_type=agent)
        result = self.call("POST", "/patterns", group=gid)
        self.assertEqual(result, {"patterns":[{"agents":["codex","antigravity"], "count":2}]})
        self.call("POST", "/patterns", 400, group="unknown")

    def test_restart_keeps_versions_and_interrupts_unfinished(self):
        from core.workflows import WorkflowService
        flow = self.create(step("clean"))
        rid = self.wait(self.launch("sample"))["id"]
        svc = self.app.workflows
        with svc.lock, svc.db:
            svc.db.execute("UPDATE runs SET status='running' WHERE id=?", (rid,))
        svc.shutdown()
        self.app.workflows = WorkflowService(self.app)
        self.assertEqual(self.call("GET", "/versions")["versions"][0]["name"], flow["name"])
        self.assertEqual(self.call("GET", "/runs/"+rid)["run"]["status"], "interrupted")
        self.assertEqual(self.call("GET", "/runs")["runs"][0]["id"], rid)

    def test_cancelling_agent_stops_next_step(self):
        self.create(step("ai", text="check", agent="codex"),step("checklist","b"))
        with patch.object(self.app.study_chat, "handle", return_value=(200,dict(state="running"))) as invoke:
            path = self.launch()
            for _ in range(100):
                if invoke.called:
                    break
                time.sleep(.02)
            self.call("POST", path+"/stop")
            self.assertEqual(len(self.wait(path, "cancelled")["trace"]), 1)
            self.assertEqual(invoke.call_args.args[0], "DELETE")



    def test_fan_out_and_join_once(self):
        links = [("$in","a"),("a","c"),("a","b"),("a","d"),("b","e"),("c","e"),("d","e"),("e","$out")]
        flow = self.create(step("clean"),step("text","e",text="汇总 {{prev}}"),
                           *[step("text",s,text=s+" {{prev}}") for s in "bcd"],
                           edges=[{"from":a,"to":b} for a,b in links],
                           positions={"a":{"x":-14,"y":32},"$out":{"x":300,"y":420}})
        result = self.wait(self.launch("1\n1"))
        self.assertEqual([i["node"] for i in result["trace"]], list("abcde"))
        self.assertEqual(result["result"],"汇总 【text】\nb 1\n\n【text】\nc 1\n\n【text】\nd 1")
        self.assertEqual(self.call("GET","/versions")["versions"][0]["positions"], flow["positions"])

    def test_conditional_split_skips_unselected_agent(self):
        self.create(step("condition",text="go"),step("clean","b"), step("checklist","c"),
                    step("ai","d",text="do not call",agent="codex"),
                    edges=[{"from":"$in","to":"a"},{"from":"a","port":"yes","to":"b"},
                           {"from":"a","port":"yes","to":"c"},{"from":"a","port":"no","to":"d"},
                           *[{"from":s,"to":"$out"} for s in "bcd"]])
        with patch.object(self.app.study_chat,"handle") as invoke:
            result = self.wait(self.launch("go"))
            self.assertEqual(result["result"],"【clean】\ngo\n\n【checklist】\n- [ ] go")
            invoke.assert_not_called()

    def test_canvas_rejects_invalid_edges(self):
        for links in [[("$in","a"),("a","$out")], [("$in","a"),("a","b"),("b","a"),("b","$out")],
                      [("$in","a"),("a","b"),("a","b"),("b","$out")],
                      [("$in","a"),("a","unknown"),("b","$out")]]:
            self.call("POST",code=400,name="test",steps=[step("clean"),step("clean","b")],
                      edges=[{"from":a,"to":b} for a,b in links])
        self.call("POST",code=400,name="test",steps=[step("clean")],positions={"a":{"x":float("inf"),"y":0}})

    def test_canvas_retry_and_exit(self):
        self.create(step("review"),step("condition","b",text="retry",limit=1),
                    edges=[{"from":"$in","to":"a"},{"from":"a","to":"b"},
                           {"from":"b","to":"a","port":"yes"},{"from":"b","to":"$out","port":"no"}])
        for value, status in [("pass","complete"),("retry","failed")]:
            path = self.launch("retry")
            self.wait(path,"waiting")
            self.call("POST",path+"/approve",index=1,value="retry")
            for _ in range(100):
                run=self.call("GET",path)["run"]
                if run["status"]=="waiting" and len(run["trace"])==3:
                    break
                time.sleep(.02)
            self.call("POST",path+"/approve",index=3,value=value)
            self.assertEqual(len(self.wait(path,status)["trace"]),4)
