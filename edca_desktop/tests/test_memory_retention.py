"""Confirmed answers, repeated drafts and the actual K=2 switch. Synthetic only."""
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.memory_retention import reserve_current_answer


NOW = datetime(2026, 11, 22, 11, 20, tzinfo=timezone(timedelta(hours=8)))
QUERY = "岩影的导出格式具体怎么设置"


def at(days, micros=0):
    return (NOW - timedelta(days=days, microseconds=micros)).astimezone(timezone.utc).isoformat()


def entry(key, text, days, **kw):
    row = dict(memory_id=key, space_id="personal", summary=text, verbatim_quote=text,
               recorded_at=at(days), effective_at=at(days), status="active", source_agent="manual",
               speaker="user", kind="fact", modality="actual", category="项目约定",
               curation_status="user_confirmed", confidence=.9, keywords=["岩影项目", "导出格式"],
               entities=["岩影"])
    return {**row, **kw}


def echo(key, suffix, days):
    return entry(key, QUERY + suffix, days, source_agent="gemini", speaker="assistant",
                 category="其他事实", curation_status="pending_semantic")


def plan(key, days, suffix="暂定选EPS。"):
    return entry(key, QUERY + "？" + suffix, days, source_agent="codex", kind="plan",
                 category="项目进展", modality="planned", curation_status="pending_semantic")


def select(*rows, query=QUERY, indexed=False, reverse=False, conflict=None, **opts):
    entries = [SimpleNamespace(**r) if indexed else r for r in rows]
    order = list(range(len(entries)))
    args = dict(ordinary=True, now=NOW, origin=entries.__getitem__, score=lambda _: .42,
                lexical=lambda _: .35, conflicted=lambda i: i == conflict,
                scope_reason="unchanged", budget_chars=256)
    return reserve_current_answer(query, order[::-1] if reverse else order, order[:2], **{**args, **opts})


class TestConfirmedAnswer(unittest.TestCase):
    def setUp(self):
        self.echoes = (echo("a", "？我还没确认。", 2), echo("b", "？", 1))
        self.drafts = (plan("a", 420), plan("b", 260))
        self.rule = entry("r", "岩影项目的导出格式采用SVG。", 860)
        self.new = entry("r", self.rule["summary"], 4)

    def check(self, expected, *rows, **opts):
        # SQL dictionaries and index entries need not arrive in the same order.
        for indexed in (False, True):
            for reverse in (False, True):
                self.assertEqual(select(*rows, indexed=indexed, reverse=reverse, **opts), expected)

    def test_durable_answer_keeps_one_echo_but_never_overrides_protections(self):
        rows = (*self.echoes, self.rule)
        self.check([2, 0], *rows)
        required = len(rows[0]["summary"]) + len(rows[2]["summary"]) + 49
        self.check([2, 0], *rows, budget_chars=required)
        for opts in (dict(budget_chars=required - 1), dict(conflict=0), dict(conflict=2), dict(ordinary=False),
                     dict(lexical=lambda _: .2999), dict(score=lambda _: .2999), dict(scope_reason="latest_progress")):
            self.check([0, 1], *rows, **opts)
        for change in (dict(pinned=True), dict(status="pending_confirm"), dict(speaker="assistant"),
                       dict(space_id="other"), dict(entities=[]), dict(supersedes_id="old"),
                       dict(valid_to=at(-1)), dict(confidence=.749), dict(verbatim_quote="转述")):
            self.check([0, 1], *self.echoes, {**self.rule, **change})

    def test_subject_status_and_competing_value_are_not_same_claim(self):
        for text in ("同事的岩影项目的导出格式采用SVG。", "岩影项目手机端的导出格式采用SVG。",
                     "岩影项目的导出格式不是SVG。", "岩影项目的导出格式是还没定。",
                     "岩影项目的导出格式是待核对。", "岩影项目的导出格式是pending-v2。"):
            self.check([0, 1], *self.echoes, entry("r", text, 4))
        other = entry("s", "岩影项目的导出格式采用EPS。", 8)
        self.check([0, 1], *self.echoes, self.rule, other)

    def test_all_copies_obey_both_clocks_including_outside_k(self):
        rows = (*self.drafts, self.new)
        self.check([2, 0], *rows, plan("p", 120))
        for change in (dict(recorded_at=at(120, -1)), dict(effective_at=at(120, -1)),
                       dict(effective_at=at(-5)), dict(speaker="assistant"), dict(modality="actual")):
            self.check([0, 1], *rows, {**plan("p", 120), **change})
        for field in ("recorded_at", "effective_at"):
            for micros in (1, 0, -1):
                rule = {**self.new, field: at(140, micros)}
                self.check([2, 0] if micros < 0 else [0, 1], *self.drafts, rule, plan("p", 140))
        self.check([0, 1], *rows, plan("p", 140), entry("s", self.new["summary"], 180))
        self.check([0, 1], plan("a", 420, "暂定每周选EPS。"), plan("b", 260, "暂定每周选EPS。"), self.new)
        self.check([0, 1], self.drafts[0], plan("b", 260, "暂定选PDF。"), self.new)

    def test_short_answer_needs_a_value_and_a_matching_field(self):
        for text in ("停用", "多端通用", "Legacy", "同上", "见附件"):
            self.check([0, 1], *self.echoes, entry("r", "岩影项目的导出格式是" + text + "。", 4))
        labels = ["岩影项目", "导出格式", "导出"]
        self.check([2, 0], *self.echoes, {**self.rule, "keywords": labels})
        for field, value in (("兼容模式", "Legacy"), ("同步范围", "多端通用"), ("上传开关", "停用")):
            query = QUERY.replace("导出格式", field)
            answer = entry("r", "岩影项目的" + field + "是" + value + "。", 4)
            rows = [{**r, "keywords": ["岩影项目", field],
                     "summary": r["summary"].replace("导出格式", field),
                     "verbatim_quote": r["verbatim_quote"].replace("导出格式", field)}
                    for r in (*self.echoes, answer)]
            self.check([2, 0], *rows, query=query)

    def test_platform_scope_is_not_evidence_for_a_model_name(self):
        # Asking for a name and asking about sharing across devices
        # are distinct even if exactly the same short phrase is used.
        for field, value, expected in (
            ("模型名称", "多端通用", [0, 1]), ("模型名称", "全平台", [0, 1]),
            ("模型代号", "跨端一致", [0, 1]), ("模型名称", "停用", [0, 1]),
            ("模型名称", "Legacy", [2, 0]), ("模型名称", "Voyage-3", [2, 0]),
            ("同步范围", "多端通用", [2, 0]), ("同步策略", "跨端一致", [2, 0]),
        ):
            with self.subTest(field=field, value=value):
                query = QUERY.replace("导出格式", field)
                rows = [dict(r, keywords=["岩影项目", field],
                             summary=r["summary"].replace("导出格式", field),
                             verbatim_quote=r["verbatim_quote"].replace("导出格式", field))
                        for r in (*self.echoes, entry("r", "岩影项目的导出格式采用" + value + "。", 4))]
                self.check(expected, *rows, query=query)

    def test_partial_correction_can_block_but_never_supply_an_answer(self):
        rows = (*self.echoes, self.rule)
        for other in (entry("s", "导出格式已换成EPS。", 1, curation_status="pending_semantic"),
                      entry("s", "岩影项目的导出类型为EPS。", 1),
                      entry("s", "岩影项目的导出格式采用EPS。", 1, verbatim_quote="选EPS。"),
                      entry("s", "改成EPS。", 1)):
            self.check([0, 1], *rows, other)
            self.check([0, 1], *self.echoes, other)
        self.check([2, 0], *rows, entry("s", "岩影项目今天开了会。", 1))
        self.check([2, 0], *rows, entry("s", "雪庭项目的导出格式为EPS。", 1, entities=["岩影", "雪庭"]))

    def test_many_identical_confirmations_do_not_displace_or_outvote(self):
        copies = [{**self.new, "memory_id": f"s{i:02d}"} for i in range(36)]
        self.check([2, 0], *self.drafts, *copies)
        self.check([0, 1], *self.drafts, *copies, conflict=37)
        self.check([0, 1], *self.drafts, *copies, deadline=-1)
        for tail in ({**self.new, "pinned": True}, {**self.new, "pending_before_revision": True},
                     {**self.new, "effective_at": at(400)}, {**self.new, "recorded_at": at(400)},
                     {**self.new, "keywords": []}, entry("x", "岩影项目的导出格式采用EPS。", 1)):
            self.check([0, 1], *self.drafts, *copies, tail)

    def test_switch_and_delivery_on_both_service_paths(self):
        from core.db import DesktopDB
        from core.memory_index import MemoryIndexManager
        from core.retrieval_service import RetrievalAndMemoryService
        db = DesktopDB(":memory:")
        self.addCleanup(db.close)
        db.upsert_connection("unit", "codex", "Synthetic", "1", "connected", True, ["personal"])
        ids = [db.create_memory(**{k: v for k, v in row.items() if k != "memory_id"})["memory_id"]
               for row in (*self.echoes, self.rule)]
        for index in (None, MemoryIndexManager()):
            worker = RetrievalAndMemoryService(db, memory_index=index)
            for enabled, expected in (("0", ids[:2]), ("1", [ids[2], ids[0]])):
                flags = {"EDCA_PRESERVE_CONFIRMED_ANSWER": enabled, "EDCA_ENABLE_MEMORY_INDEX": "1"}
                with patch.dict(os.environ, flags):
                    result = worker.retrieve_k2_pack(QUERY, ["personal"], connection_id="unit", agent_type="codex",
                        query_time=NOW.isoformat(), explicit_search=True, record_delivery=True, auto_inject=True,
                        source_channel="hook", max_k=2, budget_chars=256)
                self.assertEqual([r["memory_id"] for r in result["items"]], expected)
                self.assertEqual(result["scope_reason"] == "confirmed_answer", enabled == "1")
                self.assertTrue(result["delivery_recorded"])
            if index is not None:
                self.assertGreaterEqual(index.stats()["hits"], 1)
        self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM memory_deliveries").fetchone()[0], 8)


if __name__ == "__main__":
    unittest.main()
