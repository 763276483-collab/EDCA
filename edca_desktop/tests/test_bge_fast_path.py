"""Numerical compatibility for the packaged CPU graph and the original model."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
from core.retrieval_service import FrozenBGEAdapter
from core.bge_onnx import load_bundled_bge


ROOT = Path(__file__).resolve().parents[1] / "models" / "bge-small-zh-v1.5"


class TestBundledBGE(unittest.TestCase):
    def test_opt_out_and_custom_model(self):
        self.assertIsNone(load_bundled_bge(str(ROOT.parent)))
        with patch.dict(os.environ, EDCA_BGE_BACKEND="torch"):
            self.assertIsNone(load_bundled_bge(str(ROOT)))

    @unittest.skipUnless((ROOT / "bge-fp32.onnx").is_file(), "bundled ONNX graph absent")
    def test_batched_fp32_equivalence(self):
        texts = ["任务 EDCA 123", "测试标点……[[WEATHER]]", "hello World", "  中文  123🦑\n",
                 "Café, ABC 【TEST】", "", "明天去上海家里吃鱼", "مرحبا", "🇨🇳🍉$6.50",
                 "F8 写字，然后按 Ctrl+Alt+Esc", "\n", "ok", "µ°Δ", "一"*625,
                 "EDCA 的星图应该如何查看与搜索？", "混合检索 embeddings"]
        texts += [f"记忆 {n}，昨天我们决定下周三下午 1{n%10}:00 去见客户，为第 {n%14} 批次做准备。"
                  for n in range(112)]
        with patch.dict(os.environ, EDCA_BGE_BACKEND="onnx"):
            fast = load_bundled_bge(str(ROOT))
        self.assertIsNotNone(fast)
        ref = FrozenBGEAdapter(model_path=str(ROOT), local_files_only=True)
        self.assertEqual(fast.encode_config_signature, ref.encode_config_signature)
        m = np.array(fast.encode_memories(texts)[0])
        r = np.array(ref.encode_memories(texts)[0])
        self.assertEqual(m.shape, (128, 512))
        self.assertLess(float(np.max(np.abs(m-r))), 1e-5)
        self.assertGreater(float(np.min(np.sum(m*r, axis=1))), 0.99999)
        np.testing.assert_array_equal(np.argsort(-(m@m.T))[:, :10], np.argsort(-(r@r.T))[:, :10])
        q = fast.encode_queries([texts[2]])[0]
        self.assertEqual(q, fast.encode_queries([texts[2]])[0])
        np.testing.assert_allclose(q[0], r[2], atol=1e-5, rtol=0)
