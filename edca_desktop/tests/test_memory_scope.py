"""Synthetic scope regression cases. No model, database, network or production data."""
from __future__ import annotations

import random
import unittest
from typing import NamedTuple

from core.memory_scope import ScopeFeatures, build_scope_features, rerank_scope


class Row(NamedTuple):
    ident: int
    score: float
    info: ScopeFeatures
    conflict: bool


def row(number, score, text, subject="远桥", *, category="项目进展", confirmed=False,
        day=2, conflict=False, **kw):
    metadata = {
        "summary": text, "entities": [subject], "space_id": "work",
        "category": category, "status": "active", "speaker": "user", "modality": "actual",
        "recorded_at": f"2026-08-{day:02d}T12:00:00+08:00",
        "curation_status": "user_confirmed" if confirmed else "llm_curated",
    }
    return Row(number, score, build_scope_features(**{**metadata, **kw}), conflict)


def select(query, *hits, k=2, history=(), seed=None):
    top = sorted(hits, key=lambda r: (-r.score, r.ident))[:k]
    pool = list(hits)
    if seed is not None:
        random.Random(seed).shuffle(pool)
    return rerank_scope(query, pool, top, features=lambda r: r.info, score=lambda r: r.score,
                        recent_history=history, conflicted=lambda r: r.conflict)


class TestMemoryScope(unittest.TestCase):
    def setUp(self):
        self.rule = row(1, .41, "远桥移动版，菜单布局固定为网格。", day=1,
                        category="项目约定", confirmed=True)
        self.progress = row(2, .83, "远桥手机端默认菜单布局的测试正在进行，最新进展是修复对齐。", day=14)
        self.done = row(3, .52, "远桥的手机菜单布局已测试完成。", day=28)
        self.desktop = row(4, .97, "远桥电脑版的菜单布局最新进展。", day=29)
        self.similar = row(5, .96, "远桥集手机端的菜单布局。", "远桥集", day=30)
        self.pool = (self.rule, self.progress, self.done, self.desktop, self.similar)

    def test_subject_and_device_must_both_match(self):
        for q in ("远桥手机端的菜单布局？", "《远桥》移动端菜单布局", "远桥项目，手机菜单布局如何？"):
            with self.subTest(q=q):
                out = select(q, *self.pool)
                self.assertEqual(out.reason, "scope")
                self.assertEqual(out.top, [self.progress, self.done])

    def test_purpose_changes_priority_without_mutating_scores(self):
        generic = select("远桥手机版菜单布局？", *self.pool)
        decision = select("远桥手机版的默认菜单布局是什么？", *self.pool)
        latest = select("远桥手机版的菜单布局最新进展？", *self.pool)
        self.assertEqual(generic.top, [self.progress, self.done])
        self.assertEqual(decision.reason, "user_confirmed")
        self.assertEqual(latest.reason, "latest_progress")
        self.assertIs(decision.top[0], self.rule)
        self.assertIs(latest.top[0], self.done)
        self.assertEqual(self.rule.score, .41)
        self.assertEqual(self.done.score, .52)

    def test_confirmation_needs_authority_not_age_or_mentions(self):
        q = "远桥手机的默认菜单布局是什么？"
        for kw in (dict(speaker="assistant"), dict(status="pending"), dict(modality="hypothetical"),
                   dict(category="项目进展"), dict(curation_status="local_auto"), dict(curation_status="llm_curated")):
            with self.subTest(kw=kw):
                candidate = row(6, .79, "远桥手机版的菜单布局确定用列表。", confirmed=True,
                                **{"category": "长期偏好", **kw})
                self.assertIs(select(q, self.progress, candidate, k=1).top[0], self.progress)
        old = row(7, .27, "远桥的手机菜单布局固定用列表。", confirmed=True, category="长期偏好",
                  recorded_at="2011-02-15T00:20:00Z")
        self.assertIs(select(q, old, self.progress, k=1).top[0], old)

    def test_weak_topic_cannot_overrule_a_specific_question(self):
        partial = row(6, .79, "远桥的手机控件布局已经确认。", category="项目决策", confirmed=True)
        unrelated = row(7, .90, "远桥手机版菜单颜色定为灰色。", category="项目决策", confirmed=True)
        exact = row(8, .94, "远桥手机回复菜单布局尚待验证。")
        self.assertIs(select("远桥手机的默认菜单布局？", partial, unrelated, exact, k=1).top[0], exact)
        self.assertIs(select("远桥手机的通知按钮布局是什么？", self.desktop, partial, k=1).top[0], self.desktop)

    def test_current_confirmation_is_not_a_license_to_ignore_changes(self):
        newer = row(6, .9, "远桥手机版菜单布局改为新的分组方案。", day=27)
        self.assertIs(select("远桥手机的默认菜单布局？", self.rule, newer, k=1).top[0], newer)

    def test_progress_uses_actual_time_only_for_freshness_requests(self):
        old = row(6, .9, "远桥手机菜单布局测试", recorded_at="2026-06-11T00:10:00+08:00")
        new = row(7, .6, "远桥手机菜单布局完成", recorded_at="2026-06-10T17:00:00Z")
        missing = row(8, .3, "远桥手机菜单布局完成", recorded_at=None)
        assistant = row(9, .5, "远桥手机菜单布局刚刚更新", speaker="assistant", day=29)
        self.assertIs(select("远桥手机菜单布局最近更新了什么？", old, new, missing, assistant).top[0], new)
        self.assertIs(select("远桥手机菜单布局？", old, new, missing, assistant).top[0], old)

    def test_switch_focus_and_scope_denial(self):
        for q in ("从远桥集换到远桥手机版菜单布局。",
                  "别查远桥集手机，我问的是远桥手机的菜单布局。",
                  "不是电脑版，是远桥手机版的菜单布局。",
                  "我说的不是远桥电脑版，是远桥手机的菜单布局。",
                  "只查远桥移动端的菜单布局，不要远桥集的。",
                  "换到《远桥》手机端，菜单布局呢？"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool).top, [self.progress, self.done])

    def test_action_negation_keeps_the_subject_and_does_not_invert_content(self):
        negative = row(6, .31, "远桥桌面有语音识别，手机上不启用语音识别。",
                       category="项目决策", confirmed=True)
        other = row(7, .88, "远桥集手机有语音识别。", "远桥集")
        q = "远桥手机不启用语音识别，对吗？"
        self.assertEqual(select(q, other, negative).top, [negative])

    def test_no_silent_project_from_history_ambiguity_or_ordinary_chat(self):
        for q in ("这个项目的菜单布局？", "目前这个项目的手机版菜单布局？", "那款应用的默认菜单布局呢？",
                  "手机端的菜单布局是什么？", "我用手机看过菜单布局的文章。", "手机为什么会发热？",
                  "我的电脑买了多久？", "看看菜单布局。", "上一版的菜单布局？", "远桥集群手机的菜单布局",
                  "只查别的项目", "别查远桥手机菜单布局。", "不要切换到远桥手机菜单布局。",
                  "远桥手机菜单布局最早怎么定的？", "远桥手机在 2024 年的菜单布局",
                  "回顾远桥手机菜单布局的变更。", "远桥项目最初的菜单布局",
                  "对比远桥手机和电脑菜单布局。", "远桥与远桥集的手机菜单布局。", "《远桥》和《远桥集》",
                  "远桥手机和桌面版的菜单布局区别", "远桥手机菜单布局历史记录", "远桥手机菜单布局原文"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool, history=["我们说的是远桥手机版。"]).top,
                                 [self.desktop, self.similar])

    def test_same_name_in_two_spaces_cannot_steer_ranking(self):
        other = row(6, .15, "远桥的手机版菜单布局已上线。", space_id="personal")
        self.assertEqual(select("远桥手机版菜单布局最新进展？", *self.pool, other).top,
                         [self.desktop, self.similar])
        other_system = row(7, .21, "远桥电脑端菜单布局已上线。", space_id="personal")
        self.assertEqual(select("远桥手机版菜单布局？", *self.pool, other_system).top,
                         [self.desktop, self.similar])

    def test_omitting_device_does_not_silently_choose_between_platforms(self):
        out = select("远桥的默认菜单布局是什么？", self.rule, self.desktop, self.progress)
        self.assertEqual(out.top, [self.desktop, self.progress])

    def test_explicit_device_can_narrow_one_unambiguous_group(self):
        out = select("手机版菜单布局？", self.desktop, self.progress, self.done)
        self.assertEqual(out.top, [self.progress, self.done])

    def test_android_ios_and_tablet_are_not_interchangeable(self):
        iphone = row(6, .92, "远桥 iPhone 上的离线功能已完成。")
        ipad = row(7, .90, "远桥 iPad 上的离线功能已完成。")
        android = row(8, .61, "远桥安卓手机支持离线功能。")
        for q, target in (("远桥安卓手机的离线功能？", android),
                          ("远桥 iPad 的离线功能？", ipad),
                          ("远桥 iOS 手机的离线功能？", iphone)):
            with self.subTest(q=q):
                self.assertIs(select(q, iphone, ipad, android, k=1).top[0], target)

    def test_name_normalization_is_exact_not_substring(self):
        small = row(10, .42, "Indigo 手机开启提醒。", "Indigo Mobile")
        large = row(11, .93, "IndigoX 在手机上开启提醒", "IndigoX")
        for q in ("ＩＮＤＩＧＯ 手机端提醒", "indigo Mobile 提醒", "《Indigo》的手机提醒"):
            with self.subTest(q=q):
                self.assertEqual(select(q, large, small).top, [small])

    def test_no_route_when_other_feature_or_no_positive_scope(self):
        for q in ("远桥手机版字体用什么？", "远桥集群的默认菜单布局", "手机", "远桥手机的快捷键是什么？",
                  "请看 D:\\assets\\远桥手机\\菜单布局", "https://example.com/远桥手机菜单布局"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool).top, [self.desktop, self.similar])

    def test_conflicts_keep_the_original_pack(self):
        for n in (1, 4):
            hits = [r._replace(conflict=True) if r.ident == n else r for r in self.pool]
            out = select("远桥手机默认菜单布局？", *hits)
            self.assertEqual(out.reason, "conflict")
            self.assertEqual(out.top, hits[-2:])

    def test_stable_ties_original_objects_and_no_side_effects(self):
        candidates = (self.progress, self.done._replace(score=self.progress.score), self.desktop)
        for seed in range(12):
            out = select("远桥手机版菜单布局", *candidates, seed=seed)
            self.assertEqual(out.top, list(candidates[:2]))
            self.assertTrue(all(a is b for a, b in zip(out.top, candidates)))
        self.assertEqual(len(select("远桥手机菜单布局", *self.pool, k=1).top), 1)
        self.assertEqual(select("远桥手机菜单布局", *self.pool, k=4).top,
                         [self.desktop, self.similar, self.progress, self.done])
        self.assertEqual(select("远桥手机菜单布局").top, [])

    def test_malformed_fields_are_inert_and_records_are_immutable(self):
        for bad in (None, 0, {}, object()):
            f = build_scope_features(summary=bad, entities=bad, keywords=bad, recorded_at=bad)
            self.assertFalse(f.confirmed or f.progress)
            self.assertFalse(f.names)
            with self.assertRaises(AttributeError):
                f.space = "another"


    def test_missing_or_corrupted_labels_cannot_invert_a_direct_heading(self):
        mislabeled = row(6, .88, "远桥集手机版默认菜单布局采用分层。", category="项目决策",
                         confirmed=True, entities=["远桥集", "远桥"])
        explicit = row(7, .30, "远桥的手机端菜单布局已完成。", entities=[])
        for pool in ((mislabeled, explicit), (self.desktop, mislabeled, explicit)):
            with self.subTest():
                out = select("远桥手机版默认菜单布局？", *pool)
                self.assertEqual(out.top, [explicit])
        longer = row(8, .89, "远桥 Plus 手机版菜单布局已更新。", "远桥 Plus")
        self.assertEqual(select("远桥手机版菜单布局？", longer, explicit).top, [explicit])

    def test_explicit_subject_agrees_with_structured_labels_when_prose_is_short(self):
        for summary in ("菜单布局采用网格。", "手机端菜单布局采用网格。"):
            with self.subTest(summary=summary):
                brief = row(6, .32, summary, entities=["远桥", "移动端"],
                            category="项目决策", confirmed=True)
                self.assertIs(select("远桥手机默认菜单布局？", self.progress, brief).top[0], brief)

    def test_stray_platform_tag_cannot_override_an_explicit_body(self):
        stray = row(6, .91, "远桥手机端菜单布局已发布。", keywords=["桌面端"])
        desktop = row(7, .31, "远桥电脑版菜单布局还在测试。")
        self.assertEqual(select("远桥电脑版菜单布局？", stray, desktop).top, [desktop])

    def test_project_marker_disambiguates_entity_with_the_same_name(self):
        person = row(6, .98, "远桥负责手机端的菜单布局。", entities=["远桥", "近山项目"])
        target = row(7, .50, "远桥负责手机端的菜单布局。", entities=["远桥项目"])
        self.assertEqual(select("远桥项目的手机端菜单布局？", person, target).top, [target])
        self.assertEqual(select("远桥的手机端菜单布局？", person, target).top, [person, target])

    def test_corrected_device_does_not_lose_the_project_in_the_same_question(self):
        for q in ("远桥项目的菜单布局，只看手机端。",
                  "远桥的菜单布局，不是电脑端，是手机端。",
                  "远桥桌面版菜单布局，切换到手机版。"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool).top, [self.progress, self.done])

    def test_correction_cannot_import_an_intent_from_the_rejected_clause(self):
        q = "不是远桥集的最新进展，是远桥手机的默认菜单布局。"
        self.assertIs(select(q, *self.pool).top[0], self.rule)
        q = "不是远桥集的默认约定，是远桥手机菜单布局。"
        self.assertIs(select(q, *self.pool).top[0], self.progress)

    def test_dates_and_prohibited_switches_never_trigger_priority(self):
        for q in ("远桥手机版上个版本菜单布局", "远桥手机去年的菜单布局", "远桥手机菜单布局改动前",
                  "远桥手机版菜单布局 2025-12-30", "不要再切换到远桥手机菜单布局",
                  "别去切换到远桥手机版，我不查菜单布局", "请不要只查远桥手机菜单布局。"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool).top, [self.desktop, self.similar])

    def test_old_change_does_not_veto_a_later_confirmation(self):
        past = row(6, .83, "远桥手机的菜单布局曾改为分组。", day=2)
        verified = row(7, .52, "远桥手机的菜单布局固定为列表。", category="长期偏好",
                       confirmed=True, day=15)
        self.assertIs(select("远桥手机默认菜单布局？", past, verified).top[0], verified)

    def test_punctuation_and_english_slot_boundaries(self):
        wrong = row(6, .93, "Minty mobile default menu layout", "Minty")
        confirmed = row(7, .52, "Mint mobile menu layout is a grid.", "Mint",
                        category="长期偏好", confirmed=True)
        for q in ("Mint mobile default menu layout?", "What is the default menu layout for Mint mobile?"):
            with self.subTest(q=q):
                self.assertEqual(select(q, wrong, confirmed).top, [confirmed])
        build = row(8, .70, "Mint mobile build status", "Mint")
        self.assertEqual(select("Mint mobile UI", wrong, build).top, [wrong, build])


    def test_no_entity_or_scope_when_only_ordinary_text_overlaps(self):
        first = row(6, .92, "我昨天收到说明书，准备读操作顺序。", entities=[])
        echo = row(7, .54, "说明书的操作顺序需要修改。", entities=[])
        self.assertEqual(select("说明书的操作顺序？", first, echo).top, [first, echo])

    def test_exact_entity_cue_can_route_without_a_platform(self):
        other = row(6, .85, "另一人的预约地点是北门。", "石南")
        subject = row(7, .38, "虹桥的预约地点在西门。", "虹桥")
        self.assertEqual(select("虹桥的预约地点？", other, subject).top, [subject])

    def test_ordinary_in_scope_question_does_not_prune_an_incumbent(self):
        first = row(6, .95, "手机端菜单布局为网格。")
        second = row(7, .75, "远桥手机桌面图标也使用网格。")
        exact = row(8, .48, "远桥手机端开启菜单布局。")
        self.assertEqual(select("远桥手机菜单布局？", first, second, exact).top, [first, second])


    def test_body_and_label_agreement_is_independent_of_sentence_position(self):
        direct = row(6, .88, "远桥手机端菜单布局正在核对。", day=3)
        embedded = row(7, .44, "追加测试日志显示远桥已经在手机版更新了菜单布局。", day=25)
        confirmed = row(8, .36, "用户给出的长期方案涵盖远桥手机版的菜单布局，采用网格。",
                        category="项目决策", confirmed=True)
        for seed in range(4):
            first = select("远桥手机端菜单布局最新状态？", direct, embedded, self.similar, seed=seed)
            second = select("远桥手机端菜单布局的长期偏好？", direct, confirmed, self.similar, seed=seed)
            self.assertIs(first.top[0], embedded)
            self.assertIs(second.top[0], confirmed)

    def test_older_direct_heading_cannot_demote_a_supported_newer_fact(self):
        old = row(6, .82, "远桥手机版菜单布局仍在测试。", day=4)
        new = row(7, .98, "手机端已经部署菜单布局，相关实体在标签里。", day=25)
        self.assertIs(select("远桥手机菜单布局最新进度？", new, old, self.similar).top[0], new)

    def test_explicit_platform_limits_the_scope_of_recency(self):
        generic = row(6, .99, "远桥手机版菜单布局最近一次更新已交付。", day=27)
        precise = row(7, .55, "远桥安卓手机的菜单布局已完成。", day=11)
        self.assertIs(select("远桥安卓手机的菜单布局最新进展？", generic, precise, self.similar).top[0], precise)

    def test_opaque_stray_label_cannot_outweigh_a_corroborated_subject(self):
        reliable = row(6, .98, "远桥移动端的菜单布局是网格。", day=5)
        wrong = row(7, .83, "《近山》安卓手机的菜单布局为分组。", entities=["远桥", "近山"])
        self.assertIs(select("远桥安卓手机的菜单布局？", reliable, wrong, self.similar).top[0], reliable)

    def test_relative_time_and_negative_scope_operators(self):
        for q in ("远桥手机版的菜单布局，六周前是什么？", "远桥手机端三小时之前的菜单布局",
                  "远桥手机菜单布局 3 months ago", "请勿切换到远桥手机版的菜单布局。",
                  "不希望切到远桥手机端，看看菜单布局。", "我没有要求换到《远桥》手机端菜单布局。"):
            with self.subTest(q=q):
                self.assertEqual(select(q, *self.pool).top, [self.desktop, self.similar])

    def test_request_local_platform_evidence_is_isolated(self):
        for other in ("iPhone", "Android 手机", "PC端"):
            with self.subTest(platform=other):
                body = "菜单布局已完成。"
                one = row(6, .90, body, entities=["远桥", other])
                two = row(7, .71, body, entities=["远桥", "平板端"])
                phone = row(8, .52, body, entities=["远桥", "手机端"])
                self.assertIs(select("远桥平板端的菜单布局？", one, two, phone, k=1).top[0], two)

    def test_device_words_in_unrelated_fields_are_not_positive_platform_tags(self):
        contact = row(6, .94, "远桥的手机号用于收取通知。")
        neutral = row(7, .82, "近山收取通知。", "近山")
        self.assertEqual(select("远桥手机端的收取通知？", contact, neutral).top, [contact, neutral])
        desktop = row(8, .53, "远桥桌面端的推送选项已确认。")
        mobile = row(9, .96, "远桥手机上的推送选项已确认。")
        for q in ("远桥笔记本电脑的推送选项？", "远桥 laptop 的推送选项？"):
            with self.subTest(q=q):
                self.assertEqual(select(q, mobile, desktop).top, [desktop])


if __name__ == "__main__":
    unittest.main()
