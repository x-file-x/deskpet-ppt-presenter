"""DeckParser 单测：结构、坐标、段落拆分、组合形状坐标变换。"""
from __future__ import annotations

import pytest
from lxml import etree

from core import deck_parser


def test_basic_structure(parsed_deck):
    assert parsed_deck["slide_count"] == 5
    assert parsed_deck["slide_size_pt"] == {"w": 960.0, "h": 540.0}
    assert parsed_deck["title"] == "Q3 经营复盘"
    assert [s["index"] for s in parsed_deck["slides"]] == [1, 2, 3, 4, 5]


def test_bbbox_within_slide(parsed_deck):
    for slide in parsed_deck["slides"]:
        for shape in slide["shapes"]:
            b = shape["bbox_pt"]
            assert b["w"] > 0 and b["h"] > 0
            assert -1 <= b["x"] <= 960
            assert -1 <= b["y"] <= 540


def test_notes_extracted(parsed_deck):
    assert "营收继续增长" in parsed_deck["slides"][0]["notes"]
    assert parsed_deck["slides"][0]["notes"]


def test_paragraph_split_for_bullets(parsed_deck):
    """第 2 页正文是一框三条 bullet，必须拆成 3 个锚点。"""
    slide = parsed_deck["slides"][1]
    para_ids = [s["id"] for s in slide["shapes"] if "_p" in s["id"]]
    assert len(para_ids) == 3, f"期望 3 个段落锚点，实际 {para_ids}"

    for shape in slide["shapes"]:
        if "_p" in shape["id"]:
            assert shape["bbox_source"] == "estimated"
            assert shape["text"]
            assert shape["bbox_pt"]["h"] > 0

    # 段落锚点之间不应重叠
    boxes = sorted([s for s in slide["shapes"] if "_p" in s["id"]], key=lambda s: s["bbox_pt"]["y"])
    for upper, lower in zip(boxes, boxes[1:]):
        assert upper["bbox_pt"]["y"] + upper["bbox_pt"]["h"] <= lower["bbox_pt"]["y"] + 1


def test_table_text_captured(parsed_deck):
    slide = parsed_deck["slides"][3]
    tables = [s for s in slide["shapes"] if s["type"] == "table"]
    assert tables, "表格页没有识别出表格"
    assert "信息流" in tables[0]["text"]


def test_shape_ids_unique(parsed_deck):
    for slide in parsed_deck["slides"]:
        ids = [s["id"] for s in slide["shapes"]]
        assert len(ids) == len(set(ids))


# ---------------------------------------------------------------- 组合形状
def _grp_xml(off, ext, ch_off, ch_ext):
    return etree.fromstring(
        f"""<p:grpSp xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"
                    xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
             <p:grpSpPr>
               <a:xfrm>
                 <a:off x="{off[0]}" y="{off[1]}"/>
                 <a:ext cx="{ext[0]}" cy="{ext[1]}"/>
                 <a:chOff x="{ch_off[0]}" y="{ch_off[1]}"/>
                 <a:chExt cx="{ch_ext[0]}" cy="{ch_ext[1]}"/>
               </a:xfrm>
             </p:grpSpPr>
            </p:grpSp>"""
    )


def test_group_affine_identity_when_no_scale():
    el = _grp_xml((914400, 0), (914400, 914400), (0, 0), (914400, 914400))
    (ax, bx), (ay, by) = deck_parser._child_affine(el, ((1.0, 0.0), (1.0, 0.0)))
    assert ax == pytest.approx(1.0)
    assert bx == pytest.approx(914400)
    # 子坐标 (0,0) 应落在 group 左上角
    assert ax * 0 + bx == pytest.approx(914400)


def test_group_affine_scales_child_space():
    # 子空间 2 倍大，缩到 1 倍：子坐标 914400 应映射到 off.x
    el = _grp_xml((0, 0), (914400, 914400), (0, 0), (1828800, 1828800))
    (ax, bx), _ = deck_parser._child_affine(el, ((1.0, 0.0), (1.0, 0.0)))
    assert ax == pytest.approx(0.5)
    assert ax * 1828800 + bx == pytest.approx(914400)


def test_group_affine_composes_parent():
    # 子坐标 100 -> 父空间 100 + 100*1 = 200 -> 幻灯片 2*200 + 50 = 450
    el = _grp_xml((100, 100), (200, 200), (0, 0), (200, 200))
    (ax, bx), (ay, by) = deck_parser._child_affine(el, ((2.0, 50.0), (2.0, 50.0)))
    assert ax == pytest.approx(2.0)
    assert ax * 100 + bx == pytest.approx(450.0)


# ---------------------------------------------------------------- 内容避让（§13.46）
def test_content_shapes_keeps_all_text_anchors(parsed_deck):
    """避让用的集合必须包含所有可锚定文字，否则文字反而不避让了。"""
    for slide in parsed_deck["slides"]:
        text_ids = {s["id"] for s in deck_parser.text_shapes(slide)}
        content_ids = {s["id"] for s in deck_parser.content_shapes(slide)}
        assert text_ids <= content_ids


def test_content_shapes_includes_picture_and_chart():
    slide = {
        "index": 1,
        "shapes": [
            {"id": "s1_01", "type": "text", "text": "标题", "bbox_pt": {"x": 0, "y": 0, "w": 100, "h": 40}},
            {"id": "s1_02", "type": "picture", "text": "", "bbox_pt": {"x": 10, "y": 10, "w": 200, "h": 150}},
            {"id": "s1_03", "type": "chart", "text": "", "bbox_pt": {"x": 20, "y": 20, "w": 300, "h": 200}},
            {"id": "s1_04", "type": "picture", "text": "", "bbox_pt": {"x": 0, "y": 0, "w": 0, "h": 0}},
        ],
    }
    got = [s["id"] for s in deck_parser.content_shapes(slide)]
    assert got == ["s1_01", "s1_02", "s1_03"]  # 零尺寸的丢掉
    assert [s["id"] for s in deck_parser.text_shapes(slide)] == ["s1_01"]
