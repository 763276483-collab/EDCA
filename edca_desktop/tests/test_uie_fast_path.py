"""Integration test with the original local PaddleNLP Taskflow as the oracle."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from core.retrieval_service import _UIESingleThreadWorker
from core.uie_onnx import load_bundled_uie


ROOT = Path(__file__).resolve().parents[1] / "models" / "uie-nano"
SCHEMA = ["人物", "地点", "时间", "金额"]
CASES = [
    "五月六日在码头餐厅和小许吃金枪鱼，实付八十元。",
    "我明天在北京见小张，带上 500 元现金。", "今天和刘华在浦东新区开会，周五去清华大学。",
    "2025年5月21日下午三点，王先生在广州花了129.99元。", "下周二八点和Alice、Bob在上海虹桥站碰面。",
    "本次共收到人民币3,168.00元，¥200是税款。", "去北海公园找高老师，带了200元。", "Café Maple 10:30，上海。",
    "使用Python 3.9模拟一条普通的检索语句。", "本地记忆系统应该保存几条记忆？", "去年夏天，我和王丽从长沙去西安旅游。",
    "李小明的地址是山东省济南市历下区。", "🎈明天下午四点到青岛。", "请给john@example.com复制说明", "  \n",
    "Hello world", "昨晚七点，Cindy 从美术馆给赵晓明打了电话。", "明早10:30，到西湖边上见。",
    "我昨天在东京消费了 1,000 日元，在北京消费了45.60元。", "🚀上海。北京？纽约！＄100.99",
    "3 月 1 日，张三和李四见了王五。", "   我们明天见🤗\n预计乘动车去南京。  ", "小红    和　小绿、王大爷",
    "北京出差。" + "程序正常。" * 102 + "周三下午四点和陈伟回广州。", "  我们将于周五前往深圳市南山区科苑路。   ",
    "买两本书总共128元人民币，打折后实付90元。", "①12月4日出发 ②12月5日返程", "明天下午三点，开会。",
    "🇨🇳 北京太冷了。", "周日中午，吃饭🍜。", "Đặng 在这里。", "本周五\n带100块钱去成都。",
]


def spans(result):
    # Taskflow emits a set of matches per label. Within-label order can differ.
    return sorted((label, entry["text"].strip(), entry.get("start"), entry.get("end"))
                  for label, entries in result[0].items() for entry in entries if entry["text"].strip())


class TestBundledUIE(unittest.TestCase):
    def test_custom_schema_and_opt_out_use_original(self):
        self.assertIsNone(load_bundled_uie(str(ROOT), ["自定义"]))
        with patch.dict(os.environ, EDCA_UIE_BACKEND="paddle"):
            self.assertIsNone(load_bundled_uie(str(ROOT), SCHEMA))

    @unittest.skipUnless((ROOT / "uie-fp32.onnx").is_file(), "bundled ONNX graph absent")
    def test_flat_schema_matches_paddle(self):
        with patch.dict(os.environ, EDCA_UIE_BACKEND="onnx"):
            fast = load_bundled_uie(str(ROOT), SCHEMA)
        self.assertIsNotNone(fast)
        with patch.dict(os.environ, EDCA_UIE_BACKEND="paddle"):
            reference = _UIESingleThreadWorker(str(ROOT), SCHEMA)
            self.assertTrue(reference.ready_event.wait(180))
            self.assertTrue(reference.available, reference.error)
        self.assertEqual(reference.backend, "paddle")
        for text in CASES:
            with self.subTest(text=text[:35]):
                ok, original = reference.extract(text)
                self.assertTrue(ok, original)
                self.assertEqual(spans(original), spans(fast(text)))
