"""缓存：解析结果与讲解稿。

缓存键规则（方案 §7.4）：影响生成结果的任何输入都必须进键，
否则改 prompt / 换模型后会读到旧稿。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from infra import paths


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def make_deck_id(sha: str, taken: set[str] | None = None) -> str:
    """d_20261024_a1b2 形态；同内容重复导入时复用 id。"""
    from datetime import datetime

    base = f"d_{datetime.now():%Y%m%d}_{sha[:6]}"
    if not taken or base not in taken:
        return base
    i = 2
    while f"{base}_{i}" in taken:
        i += 1
    return f"{base}_{i}"


def script_cache_key(sha: str, prompt_version: int, model: str, extra: str = "") -> str:
    raw = f"{sha}|v{prompt_version}|{model}|{extra}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def script_path(deck_id: str) -> Path:
    return paths.deck_cache_dir(deck_id) / "script.json"


def read_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return None


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)
