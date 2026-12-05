"""ScriptValidator 单测：锚点校验、超长拆分、页序。"""
from __future__ import annotations

import math

from core import script_validator


def _deck():
    return {
        "slides": [
            {"index": 1, "notes": "", "shapes": [{"id": "s1_01", "bbox_pt": {"x": 0, "y": 0, "w": 10, "h": 10}}]},
            {"index": 2, "notes": "", "shapes": [{"id": "s2_01", "bbox_pt": {"x": 0, "y": 0, "w": 10, "h": 10}}]},
        ]
    }


def test_unknown_anchor_becomes_none():
    script = {"slides": [{"index": 1, "segments": [{"text": "这是一句话，用来测试锚点不存在的降级行为。", "anchor": "s9_99"}]}]}
    cleaned, issues = script_validator.validate_script(_deck(), script)
    seg = cleaned["slides"][0]["segments"][0]
    assert seg["anchor"] is None
    assert any("锚点" in i for i in issues)


def test_segment_not_dropped_when_anchor_invalid():
    script = {"slides": [{"index": 1, "segments": [{"text": "保留这一段文字，即使锚点写错了也不整段丢掉。", "anchor": "bad"}]}]}
    cleaned, _ = script_validator.validate_script(_deck(), script)
    assert len(cleaned["slides"][0]["segments"]) == 1


def test_long_text_split_under_limit():
    text = "第一句话说完了。第二句话也说完。第三句话稍微长一点，但是仍然在同一段里面。" * 2
    cleaned, issues = script_validator.validate_script(_deck(), {"slides": [{"index": 1, "segments": [{"text": text, "anchor": "s1_01"}]}]})
    segments = cleaned["slides"][0]["segments"]
    assert len(segments) >= 2
    assert all(len(s["text"]) <= 60 for s in segments)
    assert any("拆" in i for i in issues)


def test_unknown_slide_dropped():
    cleaned, issues = script_validator.validate_script(_deck(), {"slides": [{"index": 9, "segments": [{"text": "x", "anchor": None}]}]})
    assert cleaned["slides"] == []
    assert any("不存在的页" in i for i in issues)


def test_ids_and_est_sec():
    script = {"slides": [{"index": 2, "segments": [{"text": "这句话一共十五个字左右，用来算时长。", "anchor": "s2_01"}]}]}
    cleaned, _ = script_validator.validate_script(_deck(), script, rate=4.5)
    seg = cleaned["slides"][0]["segments"][0]
    assert seg["id"] == "2-1"
    assert seg["est_sec"] == max(1, math.ceil(len(seg["text"]) / 4.5))


def test_slides_sorted():
    script = {
        "slides": [
            {"index": 2, "segments": [{"text": "第二页的内容，用来验证排序是否生效。", "anchor": None}]},
            {"index": 1, "segments": [{"text": "第一页的内容，用来验证排序是否生效。", "anchor": None}]},
        ]
    }
    cleaned, _ = script_validator.validate_script(_deck(), script)
    assert [s["index"] for s in cleaned["slides"]] == [1, 2]
