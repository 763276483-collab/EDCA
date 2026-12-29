"""CPU inference for the bundled BGE export. Other models use the original loader."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from edca_m12.models_adapter import FrozenBGEAdapter, sha256_file

# The export is tied to these exact input weights and tokenizer. Never substitute
# this graph for a user-provided checkpoint with the same directory name.
_FILES = {
    "model.safetensors": "354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    "bge-fp32.onnx": "9616b9c4801ade0c5a56ca55079a27f5e3437a04c137fee2da8da27a616aeeb4",
}


class _Encoder:
    def __init__(self, root: Path, threads: int, length: int):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=length)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.add_session_config_entry("session.inter_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(root / "bge-fp32.onnx"), options,
                                            providers=["CPUExecutionProvider"])
        # Exercise the graph before making it available to the retrieval worker.
        check = self.encode(["EDCA"], batch_size=1, normalize_embeddings=True)
        if check.shape != (1, 512) or not np.isfinite(check).all():
            raise ValueError("Invalid BGE export")

    def encode(self, texts: List[str], *, batch_size: int, normalize_embeddings: bool,
               show_progress_bar: bool = False) -> np.ndarray:
        vectors = []
        for i in range(0, len(texts), batch_size):
            # Match sentence_bert_config.json. The underlying tokenizer is cased.
            batch = [text.lower() for text in texts[i:i + batch_size]]
            tokens = self.tokenizer.encode_batch(batch)
            feeds = {
                "input_ids": np.asarray([v.ids for v in tokens], dtype=np.int64),
                "attention_mask": np.asarray([v.attention_mask for v in tokens], dtype=np.int64),
                "token_type_ids": np.asarray([v.type_ids for v in tokens], dtype=np.int64),
            }
            cls, = self.session.run(["embeddings"], feeds)
            if normalize_embeddings:
                cls /= np.maximum(np.linalg.norm(cls, axis=1, keepdims=True), 1e-12)
            vectors.append(cls)
        return np.concatenate(vectors, axis=0)


class OnnxBGEAdapter(FrozenBGEAdapter):
    """Retain the existing model identity, score semantics, counters and query LRU."""

    def _try_load(self, local_files_only: bool = True) -> None:
        start = time.perf_counter()
        root = Path(self.model_path)
        if self.device != "cpu" or self.pooling != "cls" or self.max_length != 512:
            raise ValueError("Unsupported BGE configuration")
        for name, expected in _FILES.items():
            if sha256_file(root / name) != expected:
                raise ValueError("BGE package changed")
        self._model = _Encoder(root, self.num_threads, self.max_length)
        self.weight_sha256 = _FILES["model.safetensors"][:16]
        self.disk_size_mb = round((root / "bge-fp32.onnx").stat().st_size / 1048576, 2)
        self.load_time_ms = round((time.perf_counter() - start) * 1000, 3)
        self._available = True

    def metadata(self) -> Dict[str, Any]:
        return {**super().metadata(), "backend": "onnxruntime_cpu_fp32"}


def load_bundled_bge(directory: str) -> Optional[OnnxBGEAdapter]:
    if os.environ.get("EDCA_BGE_BACKEND") == "torch":
        return None
    root = Path(__file__).resolve().parents[1] / "models" / "bge-small-zh-v1.5"
    if Path(directory) != root or not (root / "bge-fp32.onnx").is_file():
        return None
    try:
        return OnnxBGEAdapter(model_path=directory, local_files_only=True)
    except Exception:
        # The optional runtime can be absent or incompatible on another CPU.
        # The caller still loads the original FP32 model in that case.
        return None
