"""Frozen BGE-small-zh-v1.5 adapter with vectorized NumPy similarity search,
weight hashing, and strict anti-silent-fallback enforcement."""

from __future__ import annotations

import hashlib
import math
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import numpy as np  # type: ignore
    _HAS_NUMPY = True
except Exception:
    np = None  # type: ignore
    _HAS_NUMPY = False


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def batch_cosine_non_negative(
    query_vec: Sequence[float],
    mem_vectors: Sequence[Sequence[float]],
    use_numpy: bool = True,
) -> List[float]:
    """Compute max(0, cos(query_vec, m)) for all memory vectors.
    Supports both vectorized NumPy matvec and pure-Python loop (tested for equivalence!).
    """
    if not mem_vectors or not query_vec:
        return []
    if use_numpy and _HAS_NUMPY:
        q = np.asarray(query_vec, dtype=np.float64)
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 1e-12:
            return [0.0] * len(mem_vectors)
        m = np.asarray(mem_vectors, dtype=np.float64)
        m_norms = np.linalg.norm(m, axis=1)
        denom = np.where(m_norms > 1e-12, m_norms * q_norm, 1.0)
        dots = m @ q
        sims = np.where(m_norms > 1e-12, dots / denom, 0.0)
        sims = np.maximum(0.0, sims)
        return [float(x) for x in sims]

    # Pure-Python reference loop
    q_norm = math.sqrt(sum(a * a for a in query_vec))
    if q_norm <= 1e-12:
        return [0.0] * len(mem_vectors)
    out: List[float] = []
    for mv in mem_vectors:
        m_norm = math.sqrt(sum(b * b for b in mv))
        if m_norm <= 1e-12 or len(mv) != len(query_vec):
            out.append(0.0)
        else:
            dot = sum(a * b for a, b in zip(query_vec, mv))
            out.append(max(0.0, dot / (q_norm * m_norm)))
    return out


class FrozenBGEAdapter:
    """Frozen BAAI/bge-small-zh-v1.5 wrapper (never mutates weights; tracks exact encode calls)."""

    def __init__(
        self,
        model_path: str = "BAAI/bge-small-zh-v1.5",
        query_prefix: str = "",
        pooling: str = "cls",
        normalize: bool = True,
        max_length: int = 512,
        batch_size: int = 32,
        num_threads: int = 4,
        device: str = "cpu",
        local_files_only: bool = False,
    ) -> None:
        self.model_path = model_path
        self.query_prefix = query_prefix
        self.pooling = pooling
        self.normalize = normalize
        self.max_length = max_length
        self.batch_size = batch_size
        self.num_threads = num_threads
        self.device = device
        self.is_mock = False

        self._model = None
        self._available = False
        self.unavailable_reason: Optional[str] = None
        self.load_time_ms: float = 0.0
        self.weight_sha256: str = "unavailable"
        self.param_count: Optional[int] = None
        self.disk_size_mb: Optional[float] = None
        self.reset_counters()
        self._try_load(local_files_only=local_files_only)

    def _try_load(self, local_files_only: bool = False) -> None:
        t0 = time.perf_counter()
        try:
            import torch  # type: ignore
            torch.set_num_threads(self.num_threads)
            from sentence_transformers import SentenceTransformer  # type: ignore

            self._model = SentenceTransformer(
                self.model_path, device=self.device, local_files_only=local_files_only
            )
            self._model.max_seq_length = self.max_length
            self._available = True
            self.load_time_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            try:
                self.param_count = int(sum(p.numel() for p in self._model.parameters()))
            except Exception:
                self.param_count = None
            p = Path(self.model_path)
            if p.exists() and p.is_dir():
                w_files = sorted(list(p.glob("*.safetensors")) + list(p.glob("*.bin")))
                if w_files:
                    self.weight_sha256 = sha256_file(w_files[0])[:16]
                    self.disk_size_mb = round(sum(wf.stat().st_size for wf in w_files) / (1024 * 1024), 2)
            else:
                self.weight_sha256 = f"hf:{self.model_path}"
        except Exception as exc:
            self._available = False
            self.unavailable_reason = f"{type(exc).__name__}: {exc}"

    @property
    def available(self) -> bool:
        return self._available

    @property
    def encode_config_signature(self) -> str:
        return (
            f"model={self.model_path}|prefix={self.query_prefix}|pool={self.pooling}"
            f"|norm={self.normalize}|max_len={self.max_length}|dev={self.device}"
        )

    def reset_counters(self) -> None:
        self.memory_encode_calls = 0
        self.memory_encode_items = 0
        self.query_encode_calls = 0
        self.query_encode_items = 0

    def encode_memories(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        if not self._available or self._model is None:
            raise RuntimeError(f"FrozenBGEAdapter unavailable: {self.unavailable_reason}")
        if not texts:
            return ([], 0.0)
        t0 = time.perf_counter()
        vecs = self._model.encode(
            list(texts), batch_size=self.batch_size,
            normalize_embeddings=self.normalize, show_progress_bar=False,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.memory_encode_calls += 1
        self.memory_encode_items += len(texts)
        return ([list(map(float, v)) for v in vecs], dt_ms)

    def encode_queries(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        if not self._available or self._model is None:
            raise RuntimeError(f"FrozenBGEAdapter unavailable: {self.unavailable_reason}")
        if not texts:
            return ([], 0.0)
        prefixed = [f"{self.query_prefix}{t}" for t in texts]
        t0 = time.perf_counter()
        vecs = self._model.encode(
            prefixed, batch_size=self.batch_size,
            normalize_embeddings=self.normalize, show_progress_bar=False,
        )
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.query_encode_calls += 1
        self.query_encode_items += len(texts)
        return ([list(map(float, v)) for v in vecs], dt_ms)

    def metadata(self) -> Dict[str, Any]:
        return {
            "model_name": self.model_path,
            "available": self._available,
            "is_mock": self.is_mock,
            "unavailable_reason": self.unavailable_reason,
            "weight_sha256": self.weight_sha256,
            "param_count": self.param_count,
            "disk_size_mb": self.disk_size_mb,
            "load_time_ms": self.load_time_ms,
            "encode_config": self.encode_config_signature,
        }


class MockBGEAdapter(FrozenBGEAdapter):
    """Deterministic unit-test-only mock adapter. NEVER used under real D / M12 report names."""

    def __init__(self, dim: int = 64) -> None:
        self.model_path = "dryrun_mock_bge"
        self.query_prefix = ""
        self.pooling = "mock_hash"
        self.normalize = True
        self.max_length = 512
        self.batch_size = 32
        self.num_threads = 1
        self.device = "cpu"
        self.is_mock = True
        self._model = None
        self._available = True
        self.unavailable_reason = None
        self.load_time_ms = 0.0
        self.weight_sha256 = "mock_only"
        self.param_count = 0
        self.disk_size_mb = 0.0
        self.dim = dim
        self.reset_counters()

    def _vec(self, text: str) -> List[float]:
        v = [0.0] * self.dim
        for ch in text:
            idx = int(hashlib.md5(ch.encode("utf-8")).hexdigest()[:8], 16) % self.dim
            v[idx] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def encode_memories(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        t0 = time.perf_counter()
        out = [self._vec(t) for t in texts]
        self.memory_encode_calls += 1
        self.memory_encode_items += len(texts)
        return (out, (time.perf_counter() - t0) * 1000.0)

    def encode_queries(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        t0 = time.perf_counter()
        out = [self._vec(t) for t in texts]
        self.query_encode_calls += 1
        self.query_encode_items += len(texts)
        return (out, (time.perf_counter() - t0) * 1000.0)
