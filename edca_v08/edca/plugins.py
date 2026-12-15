"""Pluggable model interfaces reserved for EDCA v0.8 (Sections 2.1, 3.1, 6.3, 8 M1).

Four clean replaceable slots are explicitly reserved so M0 runs purely offline with
deterministic rules, while M1/M2+ models can be dropped in without touching core engine logic:
1. EmbeddingPlugin          -> Frozen BGE-small-zh-v1.5 (semantic recall channel D)
2. UIEPlugin                -> PaddleNLP UIE-nano / GLiNER (keyword/entity/relation extraction)
3. ImportanceModelPlugin    -> Section 3.1/6.3 structuring priority / importance head (整理头)
4. CallValueModelPlugin     -> Section 6.3 recall-value head (调用头)
"""

from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence


class EmbeddingPlugin:
    def __init__(
        self,
        model_name: str = "BAAI/bge-small-zh-v1.5",
        model_revision: str = "unavailable",
        encode_config: str = "normalize=True",
    ) -> None:
        self.model_name = model_name
        self.model_revision = model_revision
        self.encode_config = encode_config

    @property
    def available(self) -> bool:
        return False

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        raise NotImplementedError("Embedding plugin is not enabled or installed.")


class DisabledEmbeddingPlugin(EmbeddingPlugin):
    def __init__(self) -> None:
        super().__init__(model_name="none", model_revision="disabled", encode_config="none")

    @property
    def available(self) -> bool:
        return False


class CustomCallableEmbeddingPlugin(EmbeddingPlugin):
    def __init__(
        self,
        encode_fn: Callable[[Sequence[str]], List[List[float]]],
        model_name: str = "BAAI/bge-small-zh-v1.5",
        model_revision: str = "custom-frozen",
        encode_config: str = "normalize=True",
    ) -> None:
        super().__init__(model_name=model_name, model_revision=model_revision, encode_config=encode_config)
        self._encode_fn = encode_fn

    @property
    def available(self) -> bool:
        return True

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        return self._encode_fn(texts)


class SentenceTransformerBGEPlugin(EmbeddingPlugin):
    def __init__(
        self,
        model_path: str = "BAAI/bge-small-zh-v1.5",
        model_revision: str = "frozen-local",
        device: str = "cpu",
    ) -> None:
        super().__init__(
            model_name=model_path,
            model_revision=model_revision,
            encode_config=f"normalize=True,device={device}",
        )
        self._model = None
        self._available = False
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
            self._model = SentenceTransformer(model_path, device=device)
            self._available = True
        except Exception:
            self._available = False

    @property
    def available(self) -> bool:
        return self._available

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        if not self._available or self._model is None:
            raise RuntimeError("SentenceTransformer BGE model is unavailable.")
        vecs = self._model.encode(list(texts), normalize_embeddings=True)
        return [list(map(float, v)) for v in vecs]


def cosine_non_negative(v1: Sequence[float], v2: Sequence[float]) -> Optional[float]:
    if not v1 or not v2 or len(v1) != len(v2):
        return None
    dot = sum(a * b for a, b in zip(v1, v2))
    n1 = math.sqrt(sum(a * a for a in v1))
    n2 = math.sqrt(sum(b * b for b in v2))
    if n1 <= 1e-12 or n2 <= 1e-12:
        return None
    return max(0.0, dot / (n1 * n2))


class UIEPlugin:
    def __init__(self, model_name: str = "uie-nano", schema: Optional[List[str]] = None) -> None:
        self.model_name = model_name
        self.schema = schema or ["人物", "地点", "时间", "物品", "项目", "金额", "数量"]
        self._available = False

    @property
    def available(self) -> bool:
        return self._available

    def extract(self, text: str) -> Dict[str, List[Dict[str, Any]]]:
        return {}


class DisabledUIEPlugin(UIEPlugin):
    def __init__(self) -> None:
        super().__init__(model_name="disabled")
        self._available = False


class PaddleNLPUIEPlugin(UIEPlugin):
    def __init__(self, model_name: str = "uie-nano", schema: Optional[List[str]] = None) -> None:
        super().__init__(model_name=model_name, schema=schema)
        self._taskflow = None
        try:
            from paddlenlp import Taskflow  # type: ignore
            self._taskflow = Taskflow("information_extraction", model=model_name, schema=self.schema)
            self._available = True
        except Exception:
            self._available = False

    def extract(self, text: str) -> Dict[str, List[Dict[str, Any]]]:
        if not self._available or self._taskflow is None:
            return {}
        res = self._taskflow(text)
        return res[0] if isinstance(res, list) and res else {}


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


class ImportanceModelPlugin:
    def __init__(self, name: str = "rule_w_formula") -> None:
        self.name = name

    @property
    def is_learned_model(self) -> bool:
        return False

    def score(self, features: Dict[str, float]) -> float:
        raise NotImplementedError


class RuleBasedImportancePlugin(ImportanceModelPlugin):
    def __init__(self, w_d: float = 0.50, w_b: float = 0.30, w_u: float = 0.20) -> None:
        super().__init__(name="rule_w_formula")
        self.w_d = w_d
        self.w_b = w_b
        self.w_u = w_u

    def score(self, features: Dict[str, float]) -> float:
        d = 1.0 if features.get("d", 0.0) else 0.0
        b = 1.0 if features.get("b", 0.0) else 0.0
        u = 1.0 if features.get("u", 0.0) else 0.0
        return round(self.w_d * d + self.w_b * b + self.w_u * u, 6)


class LogisticHeadPlugin(ImportanceModelPlugin):
    """Section 6.3 L2-regularized logistic regression head: p = sigma(w^T z + b)."""

    def __init__(
        self,
        feature_names: Sequence[str],
        weights: Optional[Sequence[float]] = None,
        bias: float = 0.0,
        name: str = "logistic_head",
    ) -> None:
        super().__init__(name=name)
        self.feature_names = list(feature_names)
        self.weights = list(weights) if weights is not None else [0.0] * len(self.feature_names)
        self.bias = float(bias)
        self.trained = weights is not None

    @property
    def is_learned_model(self) -> bool:
        return self.trained

    def predict_proba(self, features: Dict[str, float]) -> float:
        z = [float(features.get(fn, 0.0)) for fn in self.feature_names]
        dot = sum(w * x for w, x in zip(self.weights, z)) + self.bias
        return round(sigmoid(dot), 6)

    def score(self, features: Dict[str, float]) -> float:
        return self.predict_proba(features)

    def fit_offline(
        self,
        samples: Sequence[Dict[str, float]],
        labels: Sequence[int],
        l2_eta: float = 0.01,
        lr: float = 0.1,
        epochs: int = 200,
    ) -> Dict[str, float]:
        n = len(samples)
        if n == 0 or n != len(labels):
            raise ValueError("samples and labels must be non-empty and equal length.")
        dim = len(self.feature_names)
        w = [0.0] * dim
        b = 0.0
        xs = [[float(s.get(fn, 0.0)) for fn in self.feature_names] for s in samples]
        ys = [1.0 if y else 0.0 for y in labels]

        loss = 0.0
        for _ in range(epochs):
            grad_w = [0.0] * dim
            grad_b = 0.0
            loss = 0.0
            for x_vec, y in zip(xs, ys):
                p = sigmoid(sum(wi * xi for wi, xi in zip(w, x_vec)) + b)
                p_clip = min(max(p, 1e-12), 1.0 - 1e-12)
                loss -= y * math.log(p_clip) + (1.0 - y) * math.log(1.0 - p_clip)
                err = p - y
                for j in range(dim):
                    grad_w[j] += err * x_vec[j]
                grad_b += err
            loss = loss / n + l2_eta * sum(wi * wi for wi in w)
            for j in range(dim):
                w[j] -= lr * (grad_w[j] / n + 2.0 * l2_eta * w[j])
            b -= lr * (grad_b / n)

        self.weights = [round(wi, 6) for wi in w]
        self.bias = round(b, 6)
        self.trained = True
        return {"final_loss": round(loss, 6), "samples": float(n)}


class CallValueModelPlugin:
    def __init__(self, name: str = "rule_baseline") -> None:
        self.name = name

    @property
    def is_learned_model(self) -> bool:
        return False

    def score_pre_retrieval(self, features: Dict[str, float]) -> Optional[float]:
        return None

    def score_post_retrieval(self, features: Dict[str, float]) -> Optional[float]:
        return None
