"""Frozen BGE-small-zh-v1.5 adapter with vectorized NumPy similarity search,
weight hashing, and strict anti-silent-fallback enforcement."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import math
import os
import threading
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


_HF_IMPORT_LOCK = threading.Lock()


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
        self._hf_model = None
        self._hf_tokenizer = None
        self._hf_do_lower_case = False
        self._use_direct_hf = False
        self._available = False
        self.unavailable_reason: Optional[str] = None
        self.load_time_ms: float = 0.0
        self._weight_file_for_hash: Optional[Path] = None
        self._weight_sha256_val: Optional[str] = None
        self.param_count: Optional[int] = None
        self.disk_size_mb: Optional[float] = None
        self._qcache_lock = threading.Lock()
        self._qcache: "OrderedDict[str, List[float]]" = OrderedDict()
        self._qcache_max = 256
        self.reset_counters()
        self._try_load(local_files_only=local_files_only)

    @property
    def weight_sha256(self) -> str:
        if self._weight_sha256_val is None:
            if self._weight_file_for_hash is not None and self._weight_file_for_hash.exists():
                self._weight_sha256_val = sha256_file(self._weight_file_for_hash)[:16]
            else:
                self._weight_sha256_val = "unavailable"
        return self._weight_sha256_val

    @weight_sha256.setter
    def weight_sha256(self, val: str) -> None:
        self._weight_sha256_val = val

    def _try_load(self, local_files_only: bool = False) -> None:
        t0 = time.perf_counter()
        try:
            import torch  # type: ignore
            torch.set_num_threads(self.num_threads)

            p = Path(self.model_path)
            is_local_dir = p.exists() and p.is_dir()
            # Prefer direct transformers AutoModel + torch.inference_mode() for local CLS-pooled models
            # (strictly matching SentenceTransformer's modules.json + sentence_bert_config.json do_lower_case).
            can_direct_cls = False
            hf_do_lower_case = False
            if is_local_dir and self.pooling == "cls":
                pool_cfg_path = p / "1_Pooling" / "config.json"
                modules_path = p / "modules.json"
                if pool_cfg_path.is_file():
                    try:
                        pc = json.loads(pool_cfg_path.read_text(encoding="utf-8"))
                        cls_ok = bool(
                            pc.get("pooling_mode_cls_token")
                            and not pc.get("pooling_mode_mean_tokens")
                            and not pc.get("pooling_mode_max_tokens")
                            and not pc.get("pooling_mode_mean_sqrt_len_tokens")
                        )
                        mods_ok = True
                        if modules_path.is_file():
                            mods = json.loads(modules_path.read_text(encoding="utf-8"))
                            allowed_types = {
                                "sentence_transformers.models.Transformer",
                                "sentence_transformers.models.Pooling",
                                "sentence_transformers.models.Normalize",
                            }
                            mods_ok = isinstance(mods, list) and all(
                                isinstance(m, dict) and m.get("type") in allowed_types for m in mods
                            )
                        sb_cfg_path = p / "sentence_bert_config.json"
                        if sb_cfg_path.is_file():
                            sb_cfg = json.loads(sb_cfg_path.read_text(encoding="utf-8"))
                            hf_do_lower_case = bool(sb_cfg.get("do_lower_case", False))
                        can_direct_cls = cls_ok and mods_ok
                    except Exception:
                        can_direct_cls = False

            if can_direct_cls:
                with _HF_IMPORT_LOCK:
                    from transformers import AutoModel, AutoTokenizer  # type: ignore
                self._hf_tokenizer = AutoTokenizer.from_pretrained(self.model_path, local_files_only=True)
                self._hf_model = AutoModel.from_pretrained(self.model_path, local_files_only=True)
                self._hf_model.to(self.device)
                self._hf_model.eval()
                self._hf_do_lower_case = hf_do_lower_case
                self._use_direct_hf = True
            else:
                from sentence_transformers import SentenceTransformer  # type: ignore
                self._model = SentenceTransformer(
                    self.model_path, device=self.device, local_files_only=local_files_only
                )
                self._model.max_seq_length = self.max_length
                self._use_direct_hf = False

            self._available = True
            self.load_time_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            try:
                target_m = self._hf_model if self._use_direct_hf else self._model
                self.param_count = int(sum(param.numel() for param in target_m.parameters())) if target_m is not None else None
            except Exception:
                self.param_count = None
            if is_local_dir:
                w_files = sorted(list(p.glob("*.safetensors")) + list(p.glob("*.bin")))
                if w_files:
                    # Defer 91MB SHA-256 hashing until metadata() / weight_sha256 is requested.
                    self._weight_file_for_hash = w_files[0]
                    self.disk_size_mb = round(sum(wf.stat().st_size for wf in w_files) / (1024 * 1024), 2)
                else:
                    self._weight_sha256_val = "unavailable"
            else:
                self._weight_sha256_val = f"hf:{self.model_path}"
        except Exception as exc:
            self._available = False
            self.unavailable_reason = f"{type(exc).__name__}: {exc}"

    def _encode_direct_hf(self, texts: List[str]) -> List[List[float]]:
        import torch  # type: ignore
        assert self._hf_model is not None and self._hf_tokenizer is not None
        out_vecs: List[List[float]] = []
        bs = max(1, int(self.batch_size))
        with torch.inference_mode():
            for i in range(0, len(texts), bs):
                batch = texts[i : i + bs]
                if self._hf_do_lower_case:
                    batch = [t.lower() for t in batch]
                enc = self._hf_tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                if self.device != "cpu":
                    enc = {k: v.to(self.device) for k, v in enc.items()}
                model_out = self._hf_model(**enc)
                cls = model_out.last_hidden_state[:, 0]
                if self.normalize:
                    cls = torch.nn.functional.normalize(cls, p=2, dim=1)
                arr = cls.cpu().numpy()
                out_vecs.extend(arr.tolist())
        return out_vecs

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
        if not self._available or (not self._use_direct_hf and self._model is None):
            raise RuntimeError(f"FrozenBGEAdapter unavailable: {self.unavailable_reason}")
        if not texts:
            return ([], 0.0)
        t0 = time.perf_counter()
        if self._use_direct_hf:
            out_vecs = self._encode_direct_hf(list(texts))
        else:
            vecs = self._model.encode(
                list(texts), batch_size=self.batch_size,
                normalize_embeddings=self.normalize, show_progress_bar=False,
            )
            out_vecs = vecs.tolist() if hasattr(vecs, "tolist") else [list(map(float, v)) for v in vecs]
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.memory_encode_calls += 1
        self.memory_encode_items += len(texts)
        return (out_vecs, dt_ms)

    def encode_queries(self, texts: Sequence[str]) -> Tuple[List[List[float]], float]:
        if not self._available or (not self._use_direct_hf and self._model is None):
            raise RuntimeError(f"FrozenBGEAdapter unavailable: {self.unavailable_reason}")
        if not texts:
            return ([], 0.0)
        prefixed = [f"{self.query_prefix}{t}" for t in texts]
        t0 = time.perf_counter()
        cache_enabled = (len(prefixed) == 1 and os.environ.get("EDCA_DISABLE_QUERY_VEC_CACHE") != "1")
        if cache_enabled:
            q_key = prefixed[0]
            with self._qcache_lock:
                hit = self._qcache.get(q_key)
                if hit is not None:
                    self._qcache.move_to_end(q_key)
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    self.query_encode_calls += 1
                    self.query_encode_items += 1
                    return ([hit], dt_ms)
        if self._use_direct_hf:
            out_vecs = self._encode_direct_hf(prefixed)
        else:
            vecs = self._model.encode(
                prefixed, batch_size=self.batch_size,
                normalize_embeddings=self.normalize, show_progress_bar=False,
            )
            out_vecs = vecs.tolist() if hasattr(vecs, "tolist") else [list(map(float, v)) for v in vecs]
        if cache_enabled and out_vecs:
            with self._qcache_lock:
                self._qcache[prefixed[0]] = out_vecs[0]
                self._qcache.move_to_end(prefixed[0])
                while len(self._qcache) > self._qcache_max:
                    self._qcache.popitem(last=False)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.query_encode_calls += 1
        self.query_encode_items += len(texts)
        return (out_vecs, dt_ms)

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
