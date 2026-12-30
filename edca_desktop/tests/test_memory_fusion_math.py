"""Synthetic safety, accounting and complexity checks. No live data or models."""

from copy import deepcopy
import itertools
import json
import math
import random
import unittest
from unittest.mock import patch

from core import memory_fusion_math as fusion


NOW = "2026-10-02T12:00:00+08:00"
THEN = "2026-10-01T13:30:00+08:00"
PORT = "琥珀项目端口设为8000"
THEME = "琥珀项目主题设为深色"
SIZE = "琥珀项目字号设为16"


def row(index, text=PORT, **options):
    result = dict(
        memory_id=f"hidden_mid_{index}", owner_id="local_user", space_id="personal",
        source_message_id=f"hidden_msg_{index}", session_id=f"hidden_session_{index}",
        turn_key=f"hidden_turn_{index}", source_agent="manual", speaker="user",
        status="active", kind="fact", category="项目约定", modality="actual",
        recorded_at=THEN, effective_at=THEN, summary=text, verbatim_quote=text,
        entities=["琥珀项目"], keywords=["琥珀项目", "配置管理"],
        curation_status="user_confirmed", importance=0.7, confidence=1, pinned=False,
    )
    result.update(options)
    return result


def assess(*rows, **options):
    return fusion.assess_fusion(list(rows), now=NOW, **options)


class FusionSafetyTests(unittest.TestCase):
    def test_compound_negation_and_deictic_statements_need_review(self):
        for statement in (
                "琥珀项目允许保存原文并禁止保存原文", "琥珀项目允许登录，但禁止登录",
                "我偏好用它作为背景", "我喜欢用这套快捷键", "琥珀项目本轮负责人设为张三",
                "琥珀项目这批机器的端口设为8080", "琥珀项目下季度预算设为5000元",
                "琥珀项目后天预算设为300元", "琥珀项目下个月预算设为300元", "琥珀项目明年预算设为300元",
                "琥珀项目今晚预算设为300元", "琥珀项目现在预算设为300元"):
            result = assess(row(1, statement), row(2, statement))
            self.assertFalse(result["can_supersede"], statement)
            self.assertIn(result["state"], ("review", "blocked"), statement)

    def test_attributes_with_bound_values_cannot_cross_fuse(self):
        for a, b in (("唯一服务地址设为localhost:8080", "唯一服务端口设为9090"),
                     ("热线工作时段设为九点到十七点", "热线开放时间设为十八点到二十二点")):
            result = assess(row(1, "琥珀项目"+a), row(2, "琥珀项目"+b))
            self.assertIn(result["state"], ("review", "blocked"))

    def test_exact_and_canonical_assignments(self):
        a, b = row(1), row(2)
        result = assess(a, b)
        self.assertEqual(result["state"], "equivalent")
        self.assertTrue(result["can_supersede"])
        self.assertEqual(result["proposed_summary"], PORT)
        self.assertEqual(result["effective_support"], 1)
        self.assertFalse(assess(row(1, pinned=True), row(2, pinned=True))["can_supersede"])
        self.assertNotIn("hidden_", json.dumps(result))
        b = row(2, "琥珀项目的端口设置为 8000。")
        self.assertTrue(fusion.same_claim(a, b, now=NOW))
        self.assertFalse(assess(a, b)["can_supersede"])
        for change in (dict(pinned=True), dict(importance=1), dict(curation_status="local_auto"),
                       dict(source_agent="collector"), dict(recorded_at="2026-10-01T16:30:00+08:00")):
            self.assertFalse(assess(a, row(2, **change))["can_supersede"])

    def test_collapse_requires_confirmed_and_lossless_replacement(self):
        for confidence in (None, 1):
            pair = [row(i, confidence=confidence) for i in (1, 2)]
            self.assertTrue(assess(*pair)["can_supersede"])
        for change in (
            dict(confidence=0.9999), dict(curation_status="pending_semantic"),
            dict(curation_status="llm_curated"), dict(curation_status="local_auto"),
            dict(pinned=True), dict(kind="experience"), dict(category="项目进展"),
            dict(previous_version={"memory_id": "old"}), dict(owner_id=None),
            dict(valid_to="2026-10-03T12:00:00+08:00"), dict(curation={"topic": "排版"}),
        ):
            with self.subTest(change=change):
                result = assess(row(1, **change), row(2, **change))
                self.assertFalse(result["can_supersede"])
        self.assertFalse(assess(row(1, confidence=None), row(2))["can_supersede"])
        same_text = "琥珀项目支持导出文档"
        self.assertFalse(assess(row(1, same_text), row(2, same_text))["can_supersede"])
        preference = [row(i, "我喜欢简洁的界面", category="长期偏好", entities=[]) for i in (1, 2)]
        self.assertTrue(assess(*preference)["can_supersede"])
        one_hour = row(2, recorded_at="2026-10-01T14:30:00+08:00")
        self.assertTrue(assess(row(1), one_hour)["can_supersede"])
        after = row(2, recorded_at="2026-10-01T14:30:01+08:00")
        self.assertFalse(assess(row(1), after)["can_supersede"])
        midnight = [row(i, recorded_at=t) for i, t in enumerate(
            ("2026-10-01T23:58:00+08:00", "2026-10-02T00:01:00+08:00"))]
        self.assertFalse(assess(*midnight)["can_supersede"])

    def test_no_cross_scope_or_derived_inputs(self):
        for change in (
            dict(space_id="other"), dict(owner_id="other"), dict(status="deleted"),
            dict(status="superseded"), dict(status="pending_confirm"), dict(deleted_at=THEN),
            dict(authorized=False), dict(excluded=True), dict(is_private=True),
            dict(private_mode=True), dict(session_excluded=True), dict(space_excluded=True),
            dict(tombstoned_no_regen=True), dict(kind="fused"), dict(source_agent="edca_fusion"),
            dict(fusion={"source_ids": ["hidden_mid_9"]}), dict(is_fused=True),
            dict(summary="【融合】旧摘要"), dict(supersedes_id="hidden_mid_1"),
            dict(curation={"fusion": {"source_ids": ["hidden_mid_8"]}}),
            dict(verbatim_quote="【融合摘要，非逐字引用】" + PORT),
            dict(has_unresolved_conflict=True), dict(unresolved_conflict_ids=["peer"]),
        ):
            with self.subTest(change=change):
                pair = [row(1), row(2, **change)]
                result = assess(*pair)
                self.assertEqual(result["state"], "blocked")
                self.assertFalse(result["allowed"] or result["can_supersede"])
                self.assertEqual(result["source_weights"], [])
                self.assertEqual(result["proposed_summary"], "")
                self.assertFalse(fusion.suggest_fusions(pair, now=NOW))
        self.assertFalse(assess(row(1), row(2), target_space="other")["allowed"])
        self.assertFalse(assess(row(1), row(2), conflict_ids={"hidden_mid_1"})["allowed"])
        self.assertFalse(assess(row(1), row(2), conflict_ids="hidden_mid_1")["allowed"])

    def test_malformed_or_incomplete_selection(self):
        for rows in ([], [row(1)], [row(1), row(1)], [row(1), None],
                     [row(1), row(2, "")], [row(i) for i in range(33)]):
            self.assertEqual(assess(*rows)["state"], "blocked")
        for value in (False, float("inf"), float("nan"), 0, -1, 1.5, "1", {}):
            result = assess(row(1), row(2, confidence=value))
            self.assertEqual(result["state"], "review")
            self.assertEqual(result["source_weights"], [1, 0])
            json.dumps(result, allow_nan=False)

    def test_time_interval_and_version_boundaries(self):
        for change in (
            dict(valid_to=NOW), dict(valid_to="2026-10-01T13:35:00+08:00"),
            dict(valid_to="invalid"), dict(valid_to=0), dict(effective_at="2026-10-02T12:00:01+08:00"),
            dict(recorded_at="2026-10-03T01:00:00Z"), dict(effective_at="yesterday"),
            dict(recorded_at="9999-12-31T23:59:59-11:00"),
        ):
            self.assertEqual(assess(row(1), row(2, **change))["reason_code"], "time")
        for change in (dict(effective_at="2026-09-29T13:30:00+08:00"), dict(recorded_at=None),
                       dict(supersedes_id="older"), dict(modality="historical"),
                       dict(valid_to="2026-10-04T15:00:00+08:00")):
            self.assertEqual(assess(row(1), row(2, **change))["state"], "review")
        utc = row(2, recorded_at="2026-10-01T05:30:00Z", effective_at="2026-10-01T05:30:00Z")
        self.assertTrue(assess(row(1), utc)["can_supersede"])

    def test_same_subject_explicit_conflicts_and_reversals(self):
        for a, b in (
            (PORT, "琥珀项目的端口改为9000"), (PORT, "琥珀项目端口由8000改为9000"),
            ("端口从8000切换到9000", "端口从9000切换到8000"),
            ("甲组负责采购，乙组负责验收", "甲组负责验收，乙组负责采购"),
            ("琥珀项目缓存上限为4MB", "琥珀项目缓存上限为4Mb"),
            ("琥珀项目阈值设为-0.1", "琥珀项目阈值设为0.1"),
            ("琥珀项目开放时间为09:00-17:00", "琥珀项目开放时间为17:00-09:00"),
            ("琥珀项目需要同步", "琥珀项目不需要同步"),
            ("手机端启用字幕", "手机端禁用字幕"), ("保留索引文件", "删除索引文件"),
            ("项目使用云缓存", "项目不得使用云缓存"), ("项目预算为1,500元", "项目预算为1,000元"),
            ("如果断网，开启离线模式", "如果断网，关闭离线模式"),
            ("手机开启字幕，电脑禁用录音", "手机禁用字幕，电脑开启录音"),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(assess(row(1, a), row(2, b))["reason_code"], "contradiction")
        # An unrelated third context cannot hide a contradictory subset.
        self.assertFalse(assess(row(1), row(2, "琥珀项目端口设为7000"), row(3, device="手机"))["allowed"])
        self.assertFalse(assess(row(1), row(2, summary="琥珀项目端口设为9000"))["allowed"])

    def test_related_sources_require_human_review_and_preservation(self):
        for a, b in (
            (row(1), row(2, "青玉项目端口设为8000")),
            (row(1), row(2, conditions={"network": "office"})),
            (row(1), row(2, speaker="assistant")), (row(1), row(2, project_id="secondary")),
            (row(1), row(2, device_id="tablet")), (row(1), row(2, subject_id="team")),
            (row(1), row(2, entities=["青玉项目"])), (row(1), row(2, verbatim_quote="")),
            (row(1, "手机端启用字幕"), row(2, "电脑端禁用字幕")),
            (row(1, "禁止上传文档"), row(2, "允许上传日志")),
            (row(1, "如果联网，启用同步"), row(2, "如果断网，禁用同步")),
            (row(1, "昨天巡检琥珀项目"), row(2, "今天巡检琥珀项目")),
            (row(1, "每周一，启动提醒"), row(2, "每周二，关闭提醒")),
            (row(1, "琥珀项目使用了一包纸"), row(2, "琥珀项目使用了一包纸")),
            (row(1), row(2, "青玉项目端口设为8000", summary=PORT)),
            (row(1, THEME), row(2, "琥珀项目配色设为深色")),
        ):
            with self.subTest(a=a["summary"], b=b["summary"]):
                result = assess(a, b)
                self.assertEqual(result["state"], "review")
                self.assertTrue(result["allowed"])
                self.assertFalse(result["can_supersede"])
                self.assertLessEqual(result["effective_support"], 1)
                self.assertFalse(fusion.same_claim(a, b, now=NOW))

    def test_same_event_review_never_rewrites_occurrences(self):
        event = "琥珀项目完成了缓存验证。"
        pair = [row(i, event, kind="experience", source_agent=f"agent_{i}") for i in (1, 2)]
        result = assess(*pair)
        self.assertEqual((result["state"], result["reason_code"]), ("review", "replay"))
        self.assertEqual(result["source_groups"], [1, 1])
        self.assertFalse(result["can_supersede"])
        self.assertEqual(fusion.suggest_fusions(pair, now=NOW)[0]["proposed_summary"], event)
        for change in (dict(recorded_at="2026-10-01T13:31:00+08:00"),
                       dict(source_message_id=None), dict(summary="摘要不同")):
            self.assertFalse(fusion.suggest_fusions([pair[0], {**pair[1], **change}], now=NOW))

    def test_input_duplicate_guard_preserves_meaning(self):
        safe = fusion.safe_duplicate_input
        self.assertTrue(safe(PORT, PORT + "。"))
        self.assertTrue(safe(PORT, "琥珀项目的端口设置为 8000。"))
        framed = ("团队决定将琥珀项目端口固定在 8000", "项目约定：琥珀项目端口固定为8000。")
        self.assertTrue(safe(*framed))
        unframed = "琥珀项目端口固定为8000"
        self.assertFalse(safe(framed[0], unframed))
        self.assertTrue(safe(framed[0], unframed, same_origin=True))
        self.assertFalse(safe(framed[0], "项目约定：琥珀项目测试端口固定为8000。"))
        for a, b in (
            ("", ""), ("缓存为4MB", "缓存为4Mb"), ("指定ABC项目", "指定Abc项目"),
            ("琥珀项目阈值设为0.08", "琥珀项目阈值设为0.8"),
            ("使用 C++ 编译", "使用 C 编译"), ("仅离线时启用", "启用"),
            ("启用外置索引器", "启用索引器"), ("甲负责采购", "乙负责采购"),
            ("周一上线", "周二上线"), ("我决定保留文件", "我决定不保留文件"),
            ("先编译再测试", "先测试再编译"), ("甲从A切换到B", "甲从B切换到A"),
            ("琥珀项目阈值=+2", "琥珀项目阈值=-2"),
        ):
            self.assertFalse(safe(a, b))
            self.assertFalse(safe(b, a, same_origin=True))


class FusionEvidenceTests(unittest.TestCase):
    def test_heterogeneous_evidence_is_fractional(self):
        a, b = row(1), row(2, confidence=0.6)
        self.assertEqual(assess(a, b)["source_weights"], [0.7, 0.3])
        b = row(2, THEME, confidence=0.6)
        self.assertEqual(assess(a, b)["effective_support"], 1.6)
        b["session_id"] = a["session_id"]
        self.assertEqual(assess(a, b)["source_weights"], [0.7, 0.3])
        c = row(3, THEME, curation_status="llm_curated", confidence=0.6, pinned=True)
        self.assertEqual(assess(a, c)["source_weights"], [1, 0.3])
        self.assertEqual(assess(a, row(2, speaker="assistant"))["source_weights"], [1, 0])

    def test_correlated_origin_is_transitive_but_fact_identity_is_not(self):
        a, b, c = row(1), row(2, THEME), row(3, SIZE)
        a["session_id"] = b["session_id"]
        b["source_message_id"] = c["source_message_id"]
        result = assess(a, b, c)
        self.assertEqual(result["state"], "complementary")
        self.assertEqual(result["source_groups"], [1, 1, 1])
        self.assertEqual(result["source_claims"], [1, 2, 3])
        self.assertEqual(result["effective_support"], 1)
        for i, item in enumerate([a, b, c]):
            item.update(session_id=None, source_message_id=None, turn_key=str(i))
        self.assertEqual(assess(a, b, c)["evidence_groups"], 1)
        c["entities"].append("另一项目")
        self.assertEqual(assess(a, b, c)["state"], "review")

    def test_pool_weights_and_independent_unknown_floor_are_distinct(self):
        rows = [row(i, session_id=s) for i, s in enumerate(("a", "a", "b", "b"))]
        rows += [row(i, source_message_id="", session_id="", turn_key="") for i in (4, 5)]
        claims = [1, 2, 3, 4, 1, 3]
        for order in (range(6), [1, 5, 3, 2, 4, 0], range(5, -1, -1)):
            out = fusion._coverage([rows[i] for i in order], [claims[i] for i in order])
            self.assertAlmostEqual(out["effective_support"], 1.5)
            self.assertAlmostEqual(out["support_floor"], 4 / 3)
            self.assertAlmostEqual(math.fsum(out["source_weights"]), 1.5)
        rows[-1]["confidence"] = 0.3
        out = fusion._coverage(rows, claims)
        self.assertAlmostEqual(out["support_floor"], .3 * 4 / 3 + .7 * 1.5)
        self.assertAlmostEqual(out["effective_support"], 1.5)
        out = fusion._coverage([rows[0], rows[2], rows[4]], [1, 2, 3])
        self.assertEqual(out["support_floor"], 2)
        self.assertEqual(out["effective_support"], 2)
        self.assertEqual(fusion._coverage(rows, claims, replay=True)["support_floor"], 1)
        self.assertEqual(fusion._coverage([row(1, speaker="assistant")], [1])["support_floor"], 0)

    def test_unattributed_bound_with_exact_small_assignment_oracle(self):
        # Every unknown observation can use a different carrier. Enumerate
        # new origins, shared origins and existing origins independently.
        for known in ([1, 1, 2], [1, 2, 1], [1, 2, 3]):
            for unknown in itertools.product((1, 2, 3, 4), repeat=3):
                claims = list(known) + list(unknown)
                origins = [1, 1, 2, 0, 0, 0]
                _, f = fusion.pooled_layer(claims, origins, range(6), 0)
                exact = min(
                    math.fsum(fusion._layer(claims, origins[:3] + list(rest), range(6)))
                    for rest in itertools.product(range(1, 6), repeat=3)
                )
                self.assertLessEqual(f, exact + 1e-10)
                for c in set(claims):
                    _, more = fusion.pooled_layer(claims + [c], origins + [0], range(7), 0)
                    self.assertLessEqual(more, f + 1e-10)

    def test_counts_caps_and_peak_constraints_for_large_missing_batches(self):
        from collections import Counter
        from core.memory_coverage import split_floor
        singles = [{c} for c in range(16)]
        self.assertEqual(split_floor(singles, {0:1}), 15)
        self.assertEqual(split_floor(singles, {0:15}), 8)
        self.assertEqual(split_floor([set(range(31))], {0:1}), 1)
        self.assertEqual(split_floor([{0}], {i:1 for i in range(1,32)}), 1)
        graph = [{0,1,2},{2,3},{4},{5},{6}]
        missing = [0,0,1,1,1]
        self.assertEqual(split_floor(graph,Counter(missing)),split_floor(graph,Counter(missing+[7])))
        self.assertLessEqual(split_floor(graph,Counter(missing)),2.5)
        self.assertEqual(split_floor([],Counter()),0)
        self.assertEqual(split_floor([],Counter(missing)),1)

    def test_fractional_growth_caps_do_not_inflate_on_copied_claims(self):
        from core.memory_coverage import split_floor
        # Pricing only the claims absent from the peak can increase the
        # bound when an unknown clone makes a priced claim disappear.
        groups = [{20, 100, 101}] + [{0, i} for i in range(1, 8)]
        old = split_floor(groups, {20:4})
        # Four pairs can grow to triples. The original triple contributes
        # 1, the hub and four leaves 5/3 and the three other leaves 3/2.
        self.assertAlmostEqual(old, 25/6)
        for fact in (0, 100, 101):
            self.assertAlmostEqual(split_floor(groups, {20:4, fact:1}), 10/3)
        graph = [{0, 3, 4}, {3}, {0, 2, 4}, {2}, {2, 4}, {1}]
        self.assertAlmostEqual(split_floor(graph, {2:1, 3:1}), 1.5)

    def test_sparse_incidence_exact_after_dominance_and_singleton_reduction(self):
        from core.memory_coverage import split_floor
        from collections import Counter
        examples = [
            ([{0, 2, 4}, {0, 3}, {1}], [0, 5, 5], 11/6),
            ([{0, 1, 2}, {1, 2, 5}, {1, 3}, {1, 4}, {1, 6}], [7, 7], 8/3),
            ([{0, 3, 6}, {1, 3}, {1, 3, 6}, {2, 7}, {4, 5, 7}, {5, 7}], [0, 5], 13/6),
        ]
        for g, u, expect in examples:
            for groups in (g, list(reversed(g)), g + [g[0].copy(), {0}]):
                self.assertAlmostEqual(split_floor(groups, Counter(u)), expect)
                self.assertAlmostEqual(split_floor(groups, Counter(u + [100])), expect)

    def test_fast_pooled_layer_agrees_with_enumeration_and_copy_bounds(self):
        from core.memory_coverage import pooled_layer
        rng = random.Random(312078)
        for _ in range(700):
            m = rng.randrange(2,32)
            claims = [rng.randint(0,11) for _ in range(m)]
            origins = [0,1]+[rng.randrange(7) for _ in range(m-2)]
            layer,floor = pooled_layer(claims,origins,range(m),0)
            options = [fusion._layer(claims,origins,range(m),0,dest) for dest in set(origins)-{0}]
            value = min(map(math.fsum,options))
            tied = [v for v in options if math.fsum(v) <= value + 1e-12]
            self.assertEqual(layer,[math.fsum(v)/len(tied) for v in zip(*tied)])
            self.assertLessEqual(floor,value+1e-10)
            self.assertGreaterEqual(floor,1)
            for dest in (0,1,8):
                _,larger = pooled_layer(claims+[rng.choice(claims)],origins+[dest],range(m+1),0)
                self.assertLessEqual(larger,floor+1e-10)

    def test_unknown_provenance_does_not_supply_an_extra_vote(self):
        a, b = row(1), row(2, THEME)
        c = row(3, SIZE, session_id=None, source_message_id=None)
        self.assertEqual(assess(a, c)["effective_support"], 1)
        result = assess(a, b, c)
        self.assertIn("出处不完整", result["labels"])
        self.assertEqual(result["effective_support"], 2)
        self.assertEqual(result["source_weights"], [0.75, 0.75, 0.5])
        self.assertEqual(assess(c, a, b)["source_weights"], [0.5, 0.75, 0.75])

    def test_repeated_rewrites_and_joined_quotes_do_not_create_votes(self):
        for n in (2, 4, 8, 16, 32):
            for echo in (THEME, "琥珀项目的主题设置为深色", "琥珀项目配色设为深色",
                         "琥珀项目使用深色调", THEME + "，" + THEME):
                rows = [row(i, echo if i else THEME, source_agent=f"agent{i}",
                            curation_status="llm_curated") for i in range(n)]
                result = assess(*rows)
                self.assertLessEqual(result["effective_support"], 0.5)
                self.assertFalse(result["can_supersede"])
        rows = [row(1), row(2), row(3, THEME)]
        before = deepcopy(rows)
        result = assess(*rows)
        self.assertEqual(result["source_claims"], [1, 1, 2])
        self.assertEqual(result["source_weights"], [0.5, 0.5, 1])
        self.assertEqual(result["proposed_summary"].count(PORT), 1)
        self.assertEqual(rows, before)

    def test_allocations_are_permutation_invariant_and_obey_both_caps(self):
        rows = [row(1), row(2, THEME, session_id="hidden_session_1"), row(3, THEME, confidence=0.3),
                row(4, SIZE, confidence=0.8, session_id="hidden_session_3")]
        initial = assess(*rows)
        for order in itertools.permutations(range(len(rows))):
            result = assess(*(rows[i] for i in order))
            self.assertEqual(result["effective_support"], initial["effective_support"])
            self.assertEqual(result["source_weights"], [initial["source_weights"][i] for i in order])
        rng = random.Random(512)
        for _ in range(80):
            group = [row(i, rng.choice((PORT, THEME, SIZE)), session_id=f"session{rng.randrange(4)}",
                         confidence=rng.choice((0.2, 0.5, 0.7, 1))) for i in range(rng.randint(2, 10))]
            result = assess(*group)
            weights = result["source_weights"]
            self.assertAlmostEqual(math.fsum(weights), result["effective_support"])
            for key in ("source_groups", "source_claims"):
                for label in set(result[key]):
                    ids = [i for i, v in enumerate(result[key]) if v == label]
                    self.assertLessEqual(sum(weights[i] for i in ids),
                                         max(group[i]["confidence"] for i in ids) + 1e-9)
            clone = dict(rng.choice(group), memory_id="clone", source_message_id="new",
                         session_id="new", turn_key="new")
            self.assertLessEqual(assess(*group, clone)["effective_support"], result["effective_support"])

    def test_no_quadratic_expansion_or_candidate_chain(self):
        a, b, c = row(1), row(2, SIZE), row(3, "琥珀项目端口设为80")
        self.assertFalse(fusion.suggest_fusions([a, b, c], now=NOW))
        def many():
            for i in range(50_000):
                yield {**a, "memory_id": str(i)}
        def pairs():
            for i in range(1000):
                yield row(i, f"虚构应用{i // 2}端口设为8500", entities=[])
        with patch.object(fusion, "assess_fusion", wraps=fusion.assess_fusion) as check:
            self.assertFalse(fusion.suggest_fusions(many(), now=NOW))
            check.assert_not_called()
            proposals = fusion.suggest_fusions(pairs(), now=NOW, limit=100)
            self.assertEqual(len(proposals), 16)
            self.assertLessEqual(check.call_count, 64)
            mids = [mid for p in proposals for mid in p["memory_ids"]]
            self.assertEqual(len(mids), len(set(mids)))

    def test_hydrated_defaults_and_plain_untagged_settings(self):
        from core.db import DesktopDB
        db = DesktopDB(":memory:")
        try:
            for _ in range(2):
                db.create_memory("personal", PORT, PORT, recorded_at=THEN)
            before = db.conn.total_changes
            rows = db.list_memories("personal")
            self.assertEqual(assess(*rows)["state"], "equivalent")
            proposal = fusion.suggest_fusions(rows, now=NOW)[0]
            self.assertEqual(proposal["shared_terms"], [])
            self.assertEqual(proposal["assessment"]["effective_support"], 1)
            self.assertEqual(db.conn.total_changes, before)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
