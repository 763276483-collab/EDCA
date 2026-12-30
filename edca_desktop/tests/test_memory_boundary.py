"""In-memory checks for automatic project boundaries and query-local overrides."""
import os
import unittest
from unittest.mock import patch
from core.db import DesktopDB
from core.memory_boundary import project_boundary
from core.memory_index import MemoryIndexManager
from core.retrieval_service import RetrievalAndMemoryService

NOW = "2026-11-20T12:00:00+08:00"
TEXT = "蓝陶项目默认端口使用 4300。"
QUESTION = "请查《蓝陶》项目的默认端口"


class Boundary(unittest.TestCase):
    def setUp(self):
        self.db = DesktopDB(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_space("红杉", space_id="other")
        self.db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal"])
        self.routes = [RetrievalAndMemoryService(self.db, memory_index=i)
                       for i in (None, MemoryIndexManager())]
        self.env = patch.dict(os.environ, EDCA_AUTO_PROJECT_BOUNDARY="1", EDCA_ENABLE_MEMORY_INDEX="1")
        self.env.start()
        self.addCleanup(self.env.stop)

    def add(self, summary=TEXT, *, quote=None, name="蓝陶", space="personal", **kw):
        opts = dict(recorded_at="2026-10-08T11:00:00+08:00", keywords=[name+"项目", "默认端口"],
                    entities=[name], category="项目约定", confidence=1)
        return self.db.create_memory(space, summary, quote if quote is not None else summary,
                                     **{**opts, **kw})["memory_id"]

    def query(self, text=QUESTION, **kw):
        opts = dict(query=text, allowed_spaces=["personal"], connection_id="unit", agent_type="codex",
                    source_channel="local_assistant", query_time=NOW, record_delivery=False,
                    explicit_search=True, max_k=2, budget_chars=512)
        a,b = [s.retrieve_k2_pack(**{**opts, **kw}) for s in self.routes]
        for k in ("project_boundary_applied","status","memory_sigs","records_text","scope_reason","focus_applied"):
            self.assertEqual(a.get(k), b.get(k), k)
        return b

    def test_single_subject_only(self):
        for q in (QUESTION, "关于项目「蓝陶」，目前的默认端口定多少？",
                  "只查项目 蓝陶 的最新进展", "蓝陶", "项目：蓝陶 的设置是什么？"):
            if q == "蓝陶":
                self.assertIsNone(project_boundary(q))
            else:
                self.assertEqual(project_boundary(q).name, "蓝陶")
        for q in ("对比《蓝陶》项目和《松声》项目的端口", "别查《蓝陶》项目的端口",
                  "项目经理如何设置默认选项", "请问《蓝陶》项目之前的默认端口是多少",
                  "《蓝陶》项目手机和电脑的配置是不是一样？", "《蓝陶》项目的主题只是示例",
                  "项目：以前的蓝陶 的默认端口", "https://host.invalid/《蓝陶》项目",
                  "原本问《蓝陶》项目，现在查别的", "之前提到的项目进度"):
            self.assertIsNone(project_boundary(q), q)

    def test_present_absent_and_query_local_manual_override(self):
        a = self.add()
        b = self.add("蓝陶岛项目默认端口使用 4301。", name="蓝陶岛")
        self.add("蓝陶项目的主题使用暖白色。", keywords=["蓝陶项目","主题"])
        self.add("蓝陶项目默认端口使用 4319。", space="other")
        found = self.query()
        self.assertTrue(found["project_boundary_applied"])
        self.assertEqual(set(found["memory_sigs"]), {a})
        missing = self.query("《蓝陶西》项目的默认端口")
        self.assertEqual(missing["status"], "empty")
        self.assertNotIn("430", str(missing.get("records_text")))
        manual = self.query(source_channel="mcp")
        self.assertFalse(manual.get("project_boundary_applied"))
        self.assertIn(a, manual["memory_sigs"])
        self.assertNotIn("4319", manual["records_text"])
        for opts in ({"explicit_as_of":"2026-10-20"}, {"focus_tags":["蓝陶岛项目"]},
                     {"focus_tags":["蓝陶岛项目"],"source_channel":"mcp"}):
            limited = self.query(**opts)
            self.assertTrue(limited.get("project_boundary_applied"))
            self.assertNotIn(b, limited.get("memory_sigs", {}))
            self.assertEqual(limited["status"], "empty" if "focus_tags" in opts else "ok")
            self.assertEqual(set(limited.get("memory_sigs", {})), set() if "focus_tags" in opts else {a})
        with patch.dict(os.environ, EDCA_AUTO_PROJECT_BOUNDARY="0"):
            self.assertFalse(self.query().get("project_boundary_applied"))
        self.assertEqual(set(self.query()["memory_sigs"]), {a})
        for svc in self.routes:
            self.assertIsNone(svc._project_boundary)

    def test_explicit_tags_narrow_the_named_request_even_on_manual_and_old_views(self):
        from core.recall_rules import allows_public
        ok = self.add(entities=["蓝陶","Moss91"])
        self.add()
        self.add(quote="《松声》项目默认端口使用 9910。", entities=["蓝陶","Moss91"])
        for prefix in ("请只回忆", "只查", "仅检索", "仅看", "只想知道", "只从记忆里找", "仅从本地记忆中提取"):
            q = prefix + "《蓝陶》项目的默认端口。"
            self.assertFalse(allows_public(q))
            for ch in ("local_assistant", "mcp"):
                for date in (None, "2026-10-18"):
                    r = self.query(q, focus_tags=["ＭＯＳＳ91"], source_channel=ch, explicit_as_of=date)
                    self.assertTrue(r.get("project_boundary_applied"))
                    self.assertTrue(r.get("focus_applied"))
                    self.assertEqual(set(r["memory_sigs"]), {ok})
                    self.assertNotIn("9910", r["records_text"])
            self.assertTrue(self.query(q, source_channel="mcp").get("project_boundary_applied"))
        for suffix in ("别引用外部资料", "不要联网", "请不要参考公开信息", "无需使用外部经验",
                       "不需要外部信息", "别上网找", "不用检索互联网", "请勿引用第三方资料", "先别去网上查",
                       "不要接入公共知识库", "只能用本地记录", "不要搜索互联网", "别带外面的内容"):
            q = "《蓝陶》项目的默认端口，" + suffix + "。"
            self.assertFalse(allows_public(q))
            r = self.query(q, source_channel="mcp")
            self.assertTrue(r.get("project_boundary_applied"), suffix)
            self.assertNotIn("9910", r["records_text"])
            self.assertIn(ok, r["memory_sigs"])
        self.assertFalse(allows_public("请帮我回忆项目端口"))
        self.assertTrue(allows_public("数据库怎么优化？"))
        self.assertEqual(project_boundary("仅限《蓝陶》项目，提醒我默认端口").name,"蓝陶")
        for svc in self.routes:
            self.assertFalse(svc._focus_tags)
            self.assertIsNone(svc._project_boundary)

    def test_original_disagrees_after_first_window_or_is_a_retraction(self):
        for wrong in ("我说的是松声项目的端口。", "我是指红杉项目，不是蓝陶。",
                      "这条记录请勿发送给模型。", "我只是转述同事的要求。", "只供本人参考，谢绝外传。",
                      "上次的决定作废。", "这段是项目「松声」的要求。", "这个端口要不要调整？"):
            self.add(quote=TEXT + "无额外约束。" * 110 + wrong)
        self.assertEqual(self.query()["status"],"empty")
        b = self.add(quote="使用之前确定的默认端口 4300。")
        self.assertEqual(set(self.query()["memory_sigs"]), {b})
        self.assertTrue(self.query(source_channel="mcp")["items"])

    def test_project_code_as_a_subject_and_as_a_literal(self):
        self.add(quote="Garden6项目的默认端口是 5410。")
        self.add(quote="配置另有约定。关于Swan14项目当前的默认端口，使用 5400。")
        literal = self.add(quote="请参考 Garden6项目经理的建议，默认端口仍为4300。")
        link = self.add(quote="默认端口为4300。https://invalid.invalid/garden6项目的端口")
        r = self.query(max_k=8, budget_chars=1200)
        self.assertEqual(set(r["memory_sigs"]), {literal,link})
        for code in ("5410", "5400"):
            self.assertNotIn(code,r["records_text"])

    def test_project_scope_cannot_expose_a_withheld_predecessor(self):
        old = self.add("青芽项目默认端口使用 4555。", name="青芽")
        new = self.add(supersedes_id=old, recorded_at="2026-10-09T11:00:00+08:00")
        found = self.query()
        self.assertEqual(set(found["memory_sigs"]), {new})
        self.assertIsNone(found["items"][0]["previous_version"])
        self.assertNotIn("4555", str(found["items"]))

    def test_summary_delivery_never_scans_a_non_delivered_quote_for_hidden_projects(self):
        a = self.add(quote="《另一项》项目的端口设为 9917。", curation={"topic":"端口", "status":"已核实","evidence":[]})
        self.add(curation={"topic":"《松声》项目", "status":"已核实","evidence":[]})
        data = self.query()
        self.assertEqual(set(data["memory_sigs"]), {a})
        self.assertNotIn("9917", str(data["items"]))
        self.assertNotIn("松声", str(data["items"]))

    def test_platform_requires_compatible_evidence_and_resists_a_different_quote(self):
        q = "《蓝陶》项目手机版的默认主题是什么？"
        def add(t, quote=None):
            return self.add("蓝陶项目"+t+"默认主题使用海蓝色。", keywords=["蓝陶项目", "主题",t], quote=quote)
        a = add("手机版")
        add("桌面端")
        add("手机版", "在桌面端使用海蓝色。")
        add("平板端")
        self.assertEqual(set(self.query(q)["memory_sigs"]), {a})

    def test_conversational_title_is_conservative(self):
        from core.memory_context import spoken_question
        for q in ("现在《蓝陶》端口用多少来着？", "「蓝陶」手机版的字号是多少？",
                  "《蓝陶》电脑端的快捷键选了哪个？", "还记得《蓝陶》的导出格式吗？"):
            self.assertEqual(spoken_question(q).name, "蓝陶", q)
        for q in ("蓝陶端口设多少？", "《蓝陶》端口多少？", "现在《蓝陶》电脑和手机的默认端口一样吗？",
                  "别查《蓝陶》，目前默认端口多少？", "现在《蓝陶》和《松声》的默认端口各是多少？",
                  "拿《蓝陶》举例，如何设计端口？", "翻译《蓝陶》现在的默认端口是多少？",
                  "目前的文件名《蓝陶》怎么编码？", "《蓝陶》作为标题有几个字？", "现在《蓝陶》该如何实现同步？",
                  "《蓝陶》里提到新松项目的端口是多少？", "《蓝陶》历史上的默认端口是多少？",
                  "这个默认端口「1234」目前能用吗？", "现在《蓝陶」默认端口是哪个？"):
            self.assertIsNone(spoken_question(q), q)

    def test_spoken_title_stays_bound_to_topic_device_and_delivered_text(self):
        q = "「蓝陶」手机版的字号是多少来着？"
        def add(body, quote=None):
            return self.add(body, keywords=["蓝陶项目", "字号", "手机版"], quote=quote)
        key = add("《蓝陶》手机端默认字号为 18。")
        add("《蓝陶》手机端主题使用海蓝色。")
        add("《蓝陶》桌面端字号为 16。")
        add("《蓝陶》手机端默认字号为 20。", "《松声》手机端默认字号为 20。")
        add("参考《蓝陶》手机端的字号，这次使用 24。")
        add("《蓝陶岛》手机端默认字号为 36。")
        result = self.query(q)
        self.assertTrue(result.get("project_boundary_applied"))
        self.assertEqual(set(result.get("memory_sigs", {})), {key})
        self.assertEqual(self.query(q.replace("蓝陶", "薄荷"))["status"], "empty")
        self.assertFalse(self.query(q, source_channel="mcp").get("project_boundary_applied"))
        self.assertEqual(self.query(q, focus_tags=["导出格式"])["status"], "empty")

    def test_spoken_title_requires_positive_local_subject(self):
        from core.memory_context import spoken_question
        from core.memory_scope import build_scope_features
        focus = spoken_question("现在《蓝陶》端口用多少来着？")
        for text, ok in (("《蓝陶》。默认端口为 1234。", True),
                         ("蓝陶（内部名《蓝陶》），端口为 1234。", True),
                         ("《蓝陶》已归档。另一个工作区的端口为 1234。", False),
                         ("《蓝陶》旧设置已被替换。", False),
                         ("《蓝陶》默认端口 1234，归档备查。", False),
                         ("本工作区默认端口为 1234。", False)):
            features = build_scope_features(summary=text, entities=["蓝陶"], keywords=["蓝陶项目", "端口"])
            self.assertEqual(focus.accepts(features, frozenset(["蓝陶", "端口"])), ok, text)

    def test_unauthorized_space_names_cannot_affect_the_filter(self):
        a = self.add(quote="红杉的端口配置仍按原值。")
        self.assertEqual(set(self.query()["memory_sigs"]), {a})
        self.db.upsert_connection("unit", "codex", "Unit", "1.0", "connected", True, ["personal","other"])
        self.assertEqual(set(self.query()["memory_sigs"]), {a})
        self.assertEqual(self.query(allowed_spaces=["personal","other"])["status"], "empty")
