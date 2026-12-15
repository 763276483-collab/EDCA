"""One-click downloader for EDCA Desktop v0.9 local small models:
1. BAAI/bge-small-zh-v1.5 (Hugging Face official)
2. PaddleNLP uie-nano (Baidu BCE BOS official, with MD5 verification)
"""

from __future__ import annotations

import hashlib
import json
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "models"

UIE_FILES = [
    ("model_state.pdparams", "https://bj.bcebos.com/paddlenlp/taskflow/information_extraction/uie_nano_v1.1/model_state.pdparams", "48db5206232e89ef16b66467562d90e5"),
    ("config.json", "https://bj.bcebos.com/paddlenlp/taskflow/information_extraction/uie_nano/config.json", "e0e0a2c0d9651ed1a8492be5507590a9"),
    ("vocab.txt", "https://bj.bcebos.com/paddlenlp/taskflow/information_extraction/uie_base/vocab.txt", "1c1c1f4fd93c5bed3b4eebec4de976a8"),
    ("special_tokens_map.json", "https://bj.bcebos.com/paddlenlp/taskflow/information_extraction/uie_base/special_tokens_map.json", "8b3fb1023167bb4ab9d70708eb05f6ec"),
    ("tokenizer_config.json", "https://bj.bcebos.com/paddlenlp/taskflow/information_extraction/uie_base/tokenizer_config.json", "59acb0ce78e79180a2491dfd8382b28c"),
]


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(url, str(dest))


def main() -> None:
    # 1. PaddleNLP UIE-nano
    uie_dir = MODELS_DIR / "uie-nano"
    uie_dir.mkdir(parents=True, exist_ok=True)
    for name, url, expected_md5 in UIE_FILES:
        out = uie_dir / name
        print(f"[UIE-nano] Downloading {name}...")
        download_file(url, out)
        actual = hashlib.md5(out.read_bytes()).hexdigest().lower()
        if actual != expected_md5:
            raise RuntimeError(f"MD5 mismatch for {name}: expected {expected_md5}, got {actual}")
    print("[UIE-nano] Verified OK.")

    # 2. BAAI/bge-small-zh-v1.5
    bge_dir = MODELS_DIR / "bge-small-zh-v1.5"
    bge_dir.mkdir(parents=True, exist_ok=True)
    info = json.loads(urllib.request.urlopen("https://huggingface.co/api/models/BAAI/bge-small-zh-v1.5").read().decode("utf-8"))
    for sib in info.get("siblings", []):
        rel = sib["rfilename"]
        out = bge_dir / rel
        print(f"[BGE-small-zh-v1.5] Downloading {rel}...")
        download_file(f"https://huggingface.co/BAAI/bge-small-zh-v1.5/resolve/main/{rel}", out)
    print("[BGE-small-zh-v1.5] Downloaded OK.")


if __name__ == "__main__":
    main()
