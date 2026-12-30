"""Proof-by-oracle for window selection and conflict-safe rendering (synthetic only)."""
import os
import random
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from edca.tokenizer import tokenize_terms
from edca_m13.packer import extract_safe_window, pack_candidates_shared_prefix
from core.memory_windows import best_sentence, prepare, excerpt, WindowCache, windowed_rows
from core.privacy import sanitize_for_agent_boundary


class WindowTests(unittest.TestCase):
    def test_broadword_counts_equal_intersection(self):
        rng = random.Random(912)
        for count in (1, 2, 3, 8, 29, 31, 33, 67, 209, 721):
            for size in (0, 1, 2, 5, 17, 61, 148):
                masks = {k: rng.getrandbits(count) for k in range(size)}
                overlap = [sum(bits >> i & 1 for bits in masks.values()) for i in range(count)]
                self.assertEqual(best_sentence(masks, set(range(size + 2)), count),
                                 max(range(count), key=overlap.__getitem__))

    def test_exact_spans_against_frozen_packer(self):
        rng = random.Random(88)
        pieces = ["大海蓝色", "不要改成橙黄", "05-17", "开头……", "「问过了吗？」", "a_b-10W",
                  "。\n", "✦", "e\u0301", "。", "！", "甲？", " \t \r\n\n", "    ", "ab.c", "[r3|用户]"]
        documents = ["", "x"*221, " "*310, "一。" * 780, "a"*48005]
        for _ in range(106):
            documents.append("".join(rng.choice(pieces) for _ in range(rng.randrange(62, 290))))
        for body in documents:
            idx = prepare(body)
            for q in ("", "蓝色 不要 黄色", "甲说过什么 e\u0301 a_b-10W"):
                for limit in (1, 18, 79, 194, 220):
                    self.assertEqual(excerpt(idx, q, tokenize_terms(q), limit),
                                     extract_safe_window(body, q, max_chars=limit)[0])

    def test_end_to_end_pack_identity_on_two_calls(self):
        rng = random.Random(57)
        cache = WindowCache()
        for size in (1, 2, 8):
            rows = []
            for i in range(size):
                rows.append(dict(actor="user", status="active", memory_id=str(i), source_turn_id=str(i),
                    recorded_at="2025-12-11", _text_cache=cache,
                    body=(("甲方的计划。\n乙方计划是什么！" * 58) + " [r7|坏边界] 终点。") * (i + 1),
                    conflict_peer_ids=["demo"] if i % 2 else []))
            for q in ("", "计划", "终点", "乙方计划", "拉姆达演算"):
                cap = rng.choice((80, 134, 220))
                args = dict(max_single_record_chars=cap, max_k=size, budget_chars=900, request_seed=q or "ok")
                frozen = [dict(row, body=("[冲突待确认] " if row["conflict_peer_ids"] else "")
                                        + sanitize_for_agent_boundary(row["body"])) for row in rows]
                old = pack_candidates_shared_prefix(frozen, q, **args)
                now = pack_candidates_shared_prefix(windowed_rows(rows, q, cap), q, **args)
                for k in ("records_text", "sent_count", "budget_blocked", "char_accounting", "short_id_map"):
                    self.assertEqual(old[k], now[k])
                self.assertEqual([s["raw_excerpt"] for s in old["sent_items"]],
                                 [s["raw_excerpt"] for s in now["sent_items"]])
        self.assertGreater(cache.hits, 20)

    def test_cache_bound_thread_isolation(self):
        cache = WindowCache(limit=24000)
        def retrieve(i):
            k = i % 18
            body = ("条目" + str(k) + "的目标位置。") * 48
            return cache.get((k, i%2), body, i%2).text == ("[冲突待确认] " if i%2 else "") + body
        with ThreadPoolExecutor(8) as pool:
            self.assertTrue(all(pool.map(retrieve, range(480))))
        self.assertLessEqual(cache.cost, cache.limit)
        self.assertGreater(cache.misses, 18)
        with patch.dict(os.environ, EDCA_ENABLE_WINDOW_CACHE="0"):
            self.assertEqual(WindowCache().limit, 0)
