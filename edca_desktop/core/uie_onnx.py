"""FP32 CPU inference for EDCA's flat, write-time UIE-nano schema."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from edca_m12.models_adapter import sha256_file


_HASHES = {
    "model_state.pdparams": "10b2d2f9f82e6ba22ffb04e7f0d7160a8af8bc592ceda8a59efc99d138358866",
    "vocab.txt": "8b99e7ded859fe015d33329c4a6d75cfba7784cfe8d82db7551fbf481f262fbb",
    "uie-fp32.onnx": "5e57b935f91eabab9c7c0cb68856c41974ae0c48969438f61c77598fcc7a7072",
}
_PROMPTS = ("人物", "地点", "时间", "金额")


class WriteExtractor:
    def __init__(self, root: Path):
        import onnxruntime as ort
        from tokenizers import BertWordPieceTokenizer, Regex, pre_tokenizers

        for name, digest in _HASHES.items():
            if sha256_file(root / name) != digest:
                raise ValueError("UIE model package changed")
        self.tokenizer = BertWordPieceTokenizer(str(root / "vocab.txt"), lowercase=True)
        # Ernie isolates currency signs and other Unicode symbols, in addition
        # to BERT punctuation. Preserve offsets in the original input string.
        self.tokenizer.pre_tokenizer = pre_tokenizers.Sequence([
            pre_tokenizers.Split(Regex(r"\p{S}"), behavior="isolated"),
            pre_tokenizers.BertPreTokenizer(),
        ])
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
        opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(root / "uie-fp32.onnx"), opts,
                                            providers=["CPUExecutionProvider"])
        self("EDCA")

    def __call__(self, text: str) -> List[Dict[str, Any]]:
        result: Dict[str, Any] = {}
        # Like Taskflow, leave room for the two-character prompt and three
        # special tokens. Offset positions count original Unicode characters.
        for base in range(0, len(text), 507):
            chunk = text[base:base+507]
            encoded = self.tokenizer.encode_batch([(label, chunk) for label in _PROMPTS])
            attention = np.asarray([e.attention_mask for e in encoded], dtype=np.int64)
            start, end = self.session.run(None, {
                "input_ids": np.asarray([e.ids for e in encoded], dtype=np.int64),
                "token_type_ids": np.asarray([e.type_ids for e in encoded], dtype=np.int64),
                "attention_mask": attention,
                "position_ids": np.arange(attention.shape[1], dtype=np.int64) * attention,
            })
            for i, (label, item) in enumerate(zip(_PROMPTS, encoded)):
                offsets = item.offsets
                left = None
                # For each end, take the latest as-yet-unpaired start.
                for j in range(4, int(attention[i].sum()) - 1):
                    if start[i, j] > 0.5:
                        left = j
                    if left is None or end[i, j] <= 0.5:
                        continue
                    a, b = offsets[left][0], offsets[j][1]
                    if b > a:
                        result.setdefault(label, []).append({
                            "text": chunk[a:b], "start": base+a, "end": base+b,
                            "probability": float(start[i, left]) * float(end[i, j]),
                        })
                    left = None
        return [result]


def load_bundled_uie(directory: str, schema: List[str]) -> Optional[WriteExtractor]:
    root = Path(__file__).resolve().parents[1] / "models" / "uie-nano"
    if (os.environ.get("EDCA_UIE_BACKEND") == "paddle" or Path(directory) != root
            or tuple(schema) != _PROMPTS or not (root / "uie-fp32.onnx").is_file()):
        return None
    try:
        return WriteExtractor(root)
    except Exception:
        return None  # Keep the original Taskflow loader as a compatibility path.
