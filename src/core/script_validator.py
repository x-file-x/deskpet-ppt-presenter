"""ScriptValidator：讲解稿的硬约束校验与降级（方案 §4.3 / §7.3）。

规则：
- anchor 必须是本页存在的 shape id，不存在就置 null，**不整页丢弃**
- 单段 > max_chars 按句硬拆
- est_sec 由字数估算（rate 字/秒），只影响节奏，不参与定位
"""
from __future__ import annotations

import math
import re

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])")

# 允许的段落类型。**加新类型必须改这里**：早先只认 fact/insight，
# 多出来的 kind 会被静默降级成 fact，UI 与排序都会认错。
KINDS = ("fact", "insight", "extra")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def split_long_text(text: str, max_chars: int) -> list[str]:
    """按句号拆，超过上限的句子再按逗号/字数硬切。"""
    text = _clean(text)
    if len(text) <= max_chars:
        return [text] if text else []

    out: list[str] = []
    buf = ""
    for piece in _SENT_SPLIT.split(text):
        piece = piece.strip()
        if not piece:
            continue
        while len(piece) > max_chars:
            cut = max(piece.rfind("，", 0, max_chars), piece.rfind(",", 0, max_chars))
            cut = cut + 1 if cut > 0 else max_chars
            if buf:
                out.append(buf)
                buf = ""
            out.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        if len(buf) + len(piece) <= max_chars:
            buf += piece
        else:
            if buf:
                out.append(buf)
            buf = piece
    if buf:
        out.append(buf)
    return [s for s in out if s]


def validate_script(deck: dict, script: dict, rate: float = 4.5, min_chars: int = 20, max_chars: int = 60) -> tuple[dict, list[str]]:
    """返回 (清洗后的 script, 问题列表)。问题列表用于 UI 标黄提示。"""
    issues: list[str] = []
    shape_ids: dict[int, set[str]] = {
        slide["index"]: {s["id"] for s in slide["shapes"]} for slide in deck["slides"]
    }
    valid_slide_index = set(shape_ids)

    cleaned_slides = []
    for slide in script.get("slides", []):
        index = int(slide.get("index", 0))
        if index not in valid_slide_index:
            issues.append(f"讲解稿出现不存在的页 {index}，已丢弃")
            continue

        segments = []
        for seg in slide.get("segments", []):
            text = _clean(seg.get("text", ""))
            if not text:
                continue
            anchor = seg.get("anchor")
            if anchor and anchor not in shape_ids[index]:
                issues.append(f"第 {index} 页锚点 {anchor} 不存在，已置空")
                anchor = None

            kind = seg.get("kind") if seg.get("kind") in KINDS else "fact"
            parts = split_long_text(text, max_chars)
            if len(parts) > 1:
                issues.append(f"第 {index} 页有一段超 {max_chars} 字，已拆成 {len(parts)} 段")
            for part in parts:
                item = {
                    "id": "",
                    "text": part,
                    "anchor": anchor,
                    "kind": kind,
                    "est_sec": max(1, math.ceil(len(part) / rate)) if rate > 0 else None,
                    # 上游（script_generator.audit_extra_numbers）标过的黄要保留，
                    # 否则「延伸段编了数字」这件事会在校验这一步被洗掉
                    "warn": len(part) < min_chars or bool(seg.get("warn")),
                }
                if kind == "extra":
                    source = seg.get("source")
                    item["source"] = source if source in ("web", "common") else ""
                    if seg.get("suspect_numbers"):
                        item["suspect_numbers"] = list(seg["suspect_numbers"])
                segments.append(item)

        for i, seg in enumerate(segments, start=1):
            seg["id"] = f"{index}-{i}"
        cleaned_slides.append({"index": index, "segments": segments})

    # 保证页序
    cleaned_slides.sort(key=lambda s: s["index"])
    out = dict(script)
    out["slides"] = cleaned_slides
    return out, issues


def total_segments(script: dict) -> int:
    return sum(len(s["segments"]) for s in script.get("slides", []))


def slide_segments(script: dict, index: int) -> list[dict]:
    for slide in script.get("slides", []):
        if slide["index"] == index:
            return slide["segments"]
    return []
