"""Synthetic fixtures only. Exercise the authenticated API and an isolated local model stub."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.daemon import run_daemon_server
from core.db import DesktopDB

TEXT = "我决定松果项目先支持离线阅读。"
OTHER = "已实现离线阅读，测试尚未运行。"


def item(mid="m1", quote=TEXT, **changes):
    data = dict(id="c1", topic="松果", kind="决定", memory="松果项目首版优先支持离线阅读。",
                status="已明确", use_when="确定松果首版的阅读功能", tags=["松果", "离线阅读"],
                effective_at=None, action="新增", existing_id=None,
                evidence=[dict(message_id=mid, quote=quote)], question=None)
    data.update(changes)
    return data


def result(*items, batch="manual", unused=0):
    return dict(batch_id=batch, items=list(items), overviews=[],
                skipped_counts={"重复": 0, "临时过程": 0, "依据不足": 0, "其他": unused})


class CuratorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        with patch.dict(os.environ, EDCA_DISABLE_MODEL_AUTOLOAD="1"):
            self.srv, self.app, port = run_daemon_server(data_dir=str(Path(self.temp.name) / "isolated_db"))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{port}/api/curation/"
        self.db = self.app.main_db
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.app.close()
        self.temp.cleanup()

    def call(self, op, code=200, auth=True, **body):
        req = urllib.request.Request(self.url + op, json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-EDCA-Token": self.app.master_secret if auth else "no"})
        try:
            response = self.opener.open(req, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            payload = json.load(response)
            self.assertEqual(response.code, code, payload.get("error"))
            return payload

    def manual(self, text=TEXT, **kwargs):
        return self.call("prepare", text="用户：" + text, **kwargs)["handle"]

    def review(self, handle, doc, code=200):
        return self.call("review", code, handle=handle, result=json.dumps(doc, ensure_ascii=False))

    def save(self, handle, r, ids=None, code=200, confirmed=True):
        return self.call("save", code, handle=handle, review_id=r["review_id"], confirmed=confirmed,
                         item_ids=ids if ids is not None else ["c1"])

    def message(self, sid, text=TEXT, role="user", key="1", space="personal"):
        return self.db.insert_message_idempotent("a", "codex_cli", sid, space, key, role, text)[0]["message_id"]

    def test_manual_review_save_replay_and_search(self):
        h = self.manual()
        r = self.review(h, result(item()))
        self.assertFalse(self.db.list_memories())
        self.save(h, r, code=400, confirmed=False)
        self.save(h, r, [], 400)
        self.save(h, r, ["fake"], 400)
        mid = self.save(h, r)["memory_ids"][0]
        self.save(h, r, code=400)
        self.assertEqual(self.db.get_memory(mid)["curation"]["evidence"][0]["quote"], TEXT)
        self.assertFalse(self.db.list_sessions())
        pack = self.app.service().retrieve_k2_pack("松果离线阅读", ["personal"])
        self.assertIn("松果 · 已明确", pack["records_text"])
        h = self.manual()
        self.assertEqual(self.save(h, self.review(h, result(item())))["skipped"], ["c1"])

    def test_empty_private_redaction_and_auth(self):
        self.call("prepare", 401, auth=False, text=TEXT)
        self.call("prepare", 400)
        self.call("prepare", 400, text="请不要保存这段。")
        self.call("prepare", 400, text="私密会话")
        h = self.manual("密码：abc12345，验证码 123456，电话 13812345678，住址：测试路23号。\n助手：OK")
        prompt = self.call("prompt", handle=h)["prompt"]
        for secret in ("abc12345", "123456", "13812345678", "测试路23号", h, self.app.master_secret):
            self.assertNotIn(secret, prompt)
        self.assertIn('"id": "m2"', prompt)
        self.review(h, result(unused=2))
        self.app.handle_request("POST", "/api/pause", {}, {"mode": "private"})
        self.call("prepare", 400, text=TEXT)
        self.call("prompt", 400, handle=h)
        self.assertFalse(self.db.list_memories())

    def test_invalid_model_responses(self):
        h = self.manual()
        for raw in ("[]", "null", "not JSON", "{}", '{"items":[],"items":[]}', ' ```json\n{}\n``` '):
            self.call("review", 400, handle=h, result=raw)
        for bad in [result(item(), batch="other"), result(item(), unused=1), result(item(), item()),
                    result(item(quote="我决定离线阅读")), result(item(mid="m2")), result(item(tags=["a"])),
                    result(item(kind="未知")), result(item(status="待确认")), result(item(existing_id="fake")),
                    result(item(action="更新", existing_id="fake")), result(item(memory="验证码 123456")),
                    result(item(effective_at="2026-01-01")), result(item(effective_at="2026-02-30")),
                    result(item(evidence=[])), result(item(topic=None)), result(item(tags=["松果", "松果"]))]:
            self.review(h, bad, 400)
        self.assertFalse(self.db.list_memories())

    def test_sources_isolation_tombstones_and_invalidation(self):
        mid = self.message("s1")
        mid2 = self.message("s1", OTHER, "assistant")
        self.db.create_space("乙", space_id="p")
        self.message("s2", space="p")
        cross = self.db.create_memory("p", "乙", "乙")["memory_id"]
        self.call("prepare", 400, session_ids=["s1", "s2"])
        self.call("prepare", 400, session_ids=["s1"], existing_ids=[cross])
        self.db.conn.execute("UPDATE messages SET tombstoned_no_regen=1 WHERE message_id=?", (mid2,))
        self.db.conn.commit()
        b = self.call("prepare", session_ids=["s1"])
        self.assertEqual([m["id"] for m in b["packet"]["messages"]], [mid])
        h = b["handle"]
        r = self.review(h, result(item(mid), batch=b["packet"]["batch_id"]))
        self.db.set_session_excluded("s1", True)
        self.save(h, r, code=400)
        self.call("prompt", 400, handle=h)
        self.call("prepare", 400, session_ids=["s1"])
        self.db.set_session_excluded("s1", False)
        self.db.delete_session_cascade("s1")
        self.save(h, r, code=400)
        self.assertNotIn("s1", [s["session_id"] for s in self.db.list_sessions()])
        self.message("s3", "我不允许保存这段。")
        self.call("prepare", 400, session_ids=["s3"])

    def test_multiple_evidence_and_secondary_source_cascade(self):
        a, b = self.message("s1"), self.message("s2", OTHER, "assistant")
        p = self.call("prepare", session_ids=["s1", "s2"])
        data = item(a)
        data["evidence"].append(dict(message_id=b, quote=OTHER))
        r = self.review(p["handle"], result(data, batch=p["packet"]["batch_id"]))
        mid = self.save(p["handle"], r)["memory_ids"][0]
        self.assertEqual(len(self.db.get_memory(mid)["curation"]["evidence"]), 2)
        self.db.delete_session_cascade("s2")
        self.assertIsNone(self.db.get_memory(mid))
        self.assertEqual(len(self.db.get_session_messages("s1")), 1)
        self.assertNotIn(OTHER, json.dumps(self.db.export_snapshot(), ensure_ascii=False))

    def test_merge_update_pin_and_stale_version(self):
        old = self.db.create_memory("personal", "松果原方案", "原话", pinned=True)
        for action in ("合并", "更新"):
            target = old["memory_id"]
            h = self.manual(existing_ids=[target])
            h2 = self.manual(existing_ids=[target])
            change = result(item(action=action, existing_id=target, memory=action + "松果阅读功能"))
            r2 = self.review(h2, change)
            mid = self.save(h, self.review(h, change))["memory_ids"][0]
            self.save(h2, r2, code=400)
            old = self.db.get_memory(mid)
            self.assertTrue(old["pinned"])
            self.assertEqual(old["previous_version"]["memory_id"], target)
            self.assertEqual(self.db.get_memory(target)["status"], "superseded")
            self.assertEqual(len(old["curation"]["evidence"]), 2 if action == "合并" else 1)
        self.assertEqual(len(self.db.list_memories()), 1)

    def test_attribution_conflict_and_overview(self):
        h = self.manual(TEXT + "\n助手：" + OTHER)
        self.review(h, result(item("m2", OTHER), unused=1), 400)
        conflict = item("m2", OTHER, status="待确认", action="待确认", id="c2", question="离线阅读是否通过测试？")
        data = result(item(), conflict)
        r = self.review(h, data)
        self.save(h, r, ["c1", "c2"], 400)
        self.assertFalse(self.db.list_memories())
        data["overviews"] = [dict(topic="松果", summary="松果的阅读功能", item_ids=["c1", "c2"])]
        self.review(h, data, 400)
        data["items"][1] = item("m2", OTHER, id="c2", status="助手报告", memory=OTHER, kind="进展")
        r2 = self.review(h, data)
        self.save(h, r, code=400)
        self.save(h, r2, ["c2"])
        self.assertEqual(len(self.db.list_memories()), 1)
        self.assertEqual(self.db.list_memories()[0]["speaker"], "assistant")

    def test_atomic_failure_demo_switch_and_expiry(self):
        h = self.manual()
        doc = result(item(), item(id="c2", memory="松果的另一条决定"))
        r = self.review(h, doc)
        original = DesktopDB.create_memory
        def fail(db, **kw):
            if kw["summary"].endswith("另一条决定"):
                return None
            return original(db, **kw)
        with patch.object(DesktopDB, "create_memory", fail):
            self.save(h, r, ["c1", "c2"], 400)
        self.assertFalse(self.db.list_memories())
        self.app.curator.batches[h].expires = 0
        self.save(h, r, code=400)
        h = self.manual()
        self.app.handle_request("POST", "/api/demo/enter", {}, {})
        self.call("prompt", 400, handle=h)
        self.assertFalse(self.db.list_memories())

    def test_archive_only(self):
        p = Path(self.temp.name) / "history.jsonl"
        p.write_text("\n".join(json.dumps(dict(role=r, content=t)) for r,t in [("user", TEXT), ("assistant", OTHER)]), encoding="utf-8")
        from core.history_importer import import_agent_history
        stats = import_agent_history(self.app.service(), "conn_demo", "codex_cli", custom_path=str(p), archive_only=True)
        self.assertEqual(stats["imported_turns"], 2)
        self.assertEqual(stats["created_memories"], 0)
        self.assertFalse(self.db.list_memories())

    def test_legacy_db_additive_migration_and_deletion(self):
        import sqlite3
        path = Path(self.temp.name) / "legacy.sqlite3"
        # Build the old shape in a separate file. A genuine pre-curator database
        # does not contain views, triggers or provenance from the current schema.
        old = DesktopDB(":memory:")
        mid = old.create_memory("personal", "旧记忆", "原话")["memory_id"]
        columns = [r[1] for r in old.conn.execute("PRAGMA table_info(memories)") if r[1] != "curation_json"]
        row = old.conn.execute(f"SELECT {','.join(columns)} FROM memories WHERE memory_id=?", (mid,)).fetchone()
        old.close()
        with sqlite3.connect(path) as raw:
            raw.execute("CREATE TABLE memories AS SELECT " + ",".join("? AS " + c for c in columns), tuple(row))
            self.assertIsNone(raw.execute("SELECT 1 FROM sqlite_master WHERE name='curation_sources'").fetchone())
        raw.close()
        upgraded = DesktopDB(path)
        try:
            self.assertEqual(upgraded.get_memory(mid)["summary"], "旧记忆")
            self.assertNotIn("curation", upgraded.get_memory(mid))
            self.assertFalse(upgraded.conn.execute("SELECT 1 FROM edca_stale_fusions").fetchone())
            self.assertEqual(upgraded.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            upgraded.close()
        first = self.message("s")
        batch = self.call("prepare", session_ids=["s"])
        h = batch["handle"]
        r = self.review(h, result(item(first), batch=batch["packet"]["batch_id"]))
        mid = self.save(h, r)["memory_ids"][0]
        self.db.delete_memory(mid, "memory_only")
        self.call("prepare", 400, session_ids=["s"])
        self.assertTrue(self.db.get_session_messages("s")[0]["tombstoned_no_regen"])

    def test_no_feedback_through_hooks_or_imports(self):
        from core.hook_bridge import process_hook_event
        from core.history_importer import scan_agent_history
        from unittest.mock import Mock
        client = Mock()
        client.call.return_value = {"ok": True, "allowed_spaces": ["personal"]}
        prompt = self.call("prompt", handle=self.manual())["prompt"]
        for event, body in (("UserPromptSubmit", {"prompt": prompt}),
                            ("Stop", {"final_response": json.dumps(result(item()))})):
            client.reset_mock()
            self.assertEqual(process_hook_event("codex_cli", event, "test", body, client), {})
            self.assertEqual(client.call.call_count, 1)
        p = Path(self.temp.name) / "turns.jsonl"
        for message in [{"content": "别保存"}, {"content": "敏感", "is_private": True}]:
            p.write_text(json.dumps(dict(role="user", content=TEXT)) + "\n" +
                         json.dumps(dict(role="user", **message)), encoding="utf-8")
            self.assertEqual(scan_agent_history("codex_cli", custom_path=str(p))["total_turns_found"], 0)
        self.assertFalse(self.db.list_memories())

    def test_unknown_and_historical_attribution(self):
        h = self.call("prepare", text=TEXT)["handle"]
        self.save(h, self.review(h, result(item())))
        pack = self.app.service().retrieve_k2_pack("松果阅读", ["personal"])
        # The record came from a pasted document without a known speaker.
        # The delivered body is a curated summary, not a verbatim quotation.
        self.assertIn("|来源未知|", pack["records_text"])
        self.assertNotIn("|用户", pack["records_text"])
        self.assertNotIn("|助手", pack["records_text"])
        self.assertNotIn("|原文|", pack["records_text"])
        self.assertEqual(pack["total_records_chars"], len(pack["records_text"]))
        h = self.manual()
        r = self.review(h, result(item(memory="松果首版旧方案。", status="历史")))
        history_id = self.save(h, r)["memory_ids"][0]
        now = self.app.service().retrieve_k2_pack("松果阅读", ["personal"])
        self.assertNotIn(history_id, [it["memory_id"] for it in now["items"]])
        before = self.app.service().retrieve_k2_pack("松果之前的旧方案", ["personal"])
        self.assertIn(history_id, [it["memory_id"] for it in before["items"]])

    def test_archive_route_requires_prior_authorization(self):
        path = Path(self.temp.name) / "long.jsonl"
        long_text = TEXT + "测试" * 700 + "最终方案"
        path.write_text(json.dumps(dict(role="user", content=long_text)), encoding="utf-8")
        payload = dict(agent_type="codex_cli", connection_id="a", archive_only=True, custom_path=str(path))
        def archive():
            return self.app.handle_request("POST", "/api/connections/history/import", {}, payload)
        self.assertEqual(archive()[0], 403)
        self.db.upsert_connection("a", "codex_cli", "test")
        self.assertEqual(archive()[1]["imported_turns"], 1)
        sid = self.db.list_sessions()[0]["session_id"]
        self.assertEqual(self.db.get_session_messages(sid)[0]["text"], long_text)
        self.assertFalse(self.db.list_memories())

    def test_loopback_model_never_receives_edca_credentials(self):
        captured = []
        class Model(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def reply(self, data):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())
            def do_GET(self):
                self.reply({"data": [{"id": "fixture"}]})
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                captured.append((self.path, dict(self.headers), payload))
                self.reply({"choices": [{"message": {"content": json.dumps(result(item()))}}]})
        srv = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            port = srv.server_port
            self.call("models", 400, port="https://invalid.example")
            self.assertEqual(self.call("models", port=port)["models"], ["fixture"])
            h = self.manual()
            data = self.call("run", handle=h, port=port, model="fixture")
            self.call("review", handle=h, **data)
            self.assertFalse(self.db.list_memories())
            self.assertNotIn(self.app.master_secret, str(captured))
            self.assertNotIn(h, str(captured))
            self.assertEqual(captured[0][0], "/v1/chat/completions")
            self.assertEqual(json.loads(captured[0][2]["messages"][1]["content"])["messages"][0]["text"], TEXT)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
