"""DeckParser：把 .pptx 抽成 deck.json（形状 + 文本 + 备注 + pt 坐标）。

不碰 UI、不碰渲染，纯逻辑可单测。

两个容易翻车的地方，这里专门处理：
1. **组合形状**：子形状坐标在 group 的子坐标系里，必须用 chOff/chExt 反算，
   直接拿 shape.left 会指错地方。
2. **一框多段**：正文占位符里往往有 5~7 条 bullet，如果整框算一个锚点，
   宠物永远站在大框外面。这里按段落估高切成子锚点，并标记 bbox_source=estimated。
"""
from __future__ import annotations

import math
import zipfile
from datetime import datetime
from pathlib import Path
from pathlib import PurePosixPath

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE

from infra import log

log = log.get("parser")

EMU_PER_PT = 12700
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"


def _pt(emu) -> float:
    return round(float(emu) / EMU_PER_PT, 2)


# ------------------------------------------------------------------ 组合形状
def _xfrm(grp_element):
    """取 grpSpPr/a:xfrm（grpSpPr 在 presentationml 命名空间下）。"""
    for child in grp_element:
        if child.tag.endswith("}grpSpPr"):
            for node in child:
                if node.tag == f"{{{NS_A}}}xfrm":
                    return node
    return None


def _child_affine(grp_element, parent_affine):
    """返回把「子坐标(EMU)」映射到「幻灯片坐标(EMU)」的 (scale, offset)。

    映射公式：x_parent = off + (x_child - chOff) * ext/chExt
    再叠加 parent_affine：x_slide = a*x_parent + b
    """
    a, b = parent_affine[0][0], parent_affine[0][1]
    ay0, by0 = parent_affine[1][0], parent_affine[1][1]
    xfrm = _xfrm(grp_element)
    if xfrm is None:
        return parent_affine

    def _val(tag, attr):
        node = xfrm.find(f"{{{NS_A}}}{tag}")
        if node is None:
            return None
        raw = node.get(attr)
        return float(raw) if raw is not None else None

    off = _val("off", "x"), _val("off", "y")
    ext = _val("ext", "cx"), _val("ext", "cy")
    ch_off = _val("chOff", "x"), _val("chOff", "y")
    ch_ext = _val("chExt", "cx"), _val("chExt", "cy")

    if None in ext or None in ch_ext or not ch_ext[0] or not ch_ext[1]:
        return parent_affine

    sx = ext[0] / ch_ext[0]
    sy = ext[1] / ch_ext[1]
    ox = (off[0] or 0.0) - (ch_off[0] or 0.0) * sx
    oy = (off[1] or 0.0) - (ch_off[1] or 0.0) * sy
    return (a * sx, a * ox + b), (ay0 * sy, ay0 * oy + by0)


# ------------------------------------------------------------------ 文本
def _paragraphs(text_frame) -> list[dict]:
    out = []
    for para in text_frame.paragraphs:
        text = "".join(run.text for run in para.runs).strip() or (para.text or "").strip()
        if not text:
            continue
        size = None
        for run in para.runs:
            if run.font.size is not None:
                size = max(size or 0.0, float(run.font.size.pt))
        if size is None and para.font.size is not None:
            size = float(para.font.size.pt)
        out.append({"text": text, "level": int(para.level or 0), "font_pt": size})
    return out


def _table_text(shape) -> str:
    rows = []
    try:
        for row in shape.table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            rows.append(" | ".join(c for c in cells if c))
    except Exception:
        return ""
    return "\n".join(r for r in rows if r)


def _shape_kind(shape) -> str:
    if shape.has_text_frame and shape.text_frame.text.strip():
        return "text"
    try:
        if shape.has_table:
            return "table"
    except Exception:
        pass
    if getattr(shape, "has_chart", False):
        return "chart"
    if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
        return "picture"
    return "shape"


def _split_paragraphs(
    paras: list[dict], bbox: dict, shape_id: str, vertical_anchor: str = "top"
) -> list[dict]:
    """把多段文本框切成段落级锚点（估算子 bbox）。

    只在「估算总高没有明显超出真实框高」时采用，否则整框一个锚点，
    避免把错误坐标喂给布局求解。估算值**不做拉伸**，按对齐方式贴边摆放，
    因为文本框绝大多数是从顶部开始排的。
    """
    if len(paras) < 2 or len(paras) > 12:
        return []

    detail = []
    for p in paras:
        font = p["font_pt"] or 18.0
        usable_w = max(bbox["w"] - 14.0, 24.0)
        # 中文按 1em/字 估，英文按 0.55em 粗估
        cpl = max(1, int(usable_w / (font * 0.95)))
        lines = max(1, math.ceil(len(p["text"]) / cpl))
        detail.append({"para": p, "lines": lines, "height": lines * font * 1.35})

    est_total = sum(d["height"] for d in detail)
    if est_total > bbox["h"] * 1.8:
        return []

    if vertical_anchor == "middle":
        cursor = bbox["y"] + max(0.0, (bbox["h"] - est_total) / 2)
    elif vertical_anchor == "bottom":
        cursor = bbox["y"] + max(0.0, bbox["h"] - est_total)
    else:
        cursor = bbox["y"]

    out = []
    for i, item in enumerate(detail):
        h = min(item["height"], max(1.0, bbox["y"] + bbox["h"] - cursor))
        out.append(
            {
                "id": f"{shape_id}_p{i}",
                "name": f"{item['para']['text'][:12]}…",
                "type": "text",
                "bbox_pt": {"x": bbox["x"], "y": round(cursor, 2), "w": bbox["w"], "h": round(h, 2)},
                "text": item["para"]["text"],
                "level": item["para"]["level"],
                "font_pt": item["para"]["font_pt"],
                "bbox_source": "estimated",
            }
        )
        cursor += h

    # 段落重叠时以不越界为准（估算偏差兜底）
    for item in out:
        bottom = item["bbox_pt"]["y"] + item["bbox_pt"]["h"]
        if bottom > bbox["y"] + bbox["h"] + 0.5:
            item["bbox_pt"]["h"] = max(1.0, bbox["y"] + bbox["h"] - item["bbox_pt"]["y"])
    return out


def _walk_shapes(shapes, affine, slide_index: int, out: list[dict], counter: list[int]) -> None:
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            child_affine = _child_affine(shape._element, affine)
            try:
                _walk_shapes(shape.shapes, child_affine, slide_index, out, counter)
            except Exception as exc:  # 组合里有不认识的东西，跳过不炸全片
                log.warning("第 %s 页组合形状解析失败：%s", slide_index, exc)
            continue

        left, top = shape.left, shape.top
        width, height = shape.width, shape.height
        source = "xfrm"
        if None in (left, top, width, height):
            # 占位符未显式设坐标时，python-pptx 会回落到版式继承值；仍拿不到就跳过
            if None in (left, top):
                continue
            left, top = left or 0, top or 0
            width, height = width or 0, height or 0
            source = "inherited"

        (ax, bx), (ay, by) = affine
        bbox = {
            "x": _pt(ax * float(left) + bx),
            "y": _pt(ay * float(top) + by),
            "w": _pt(ax * float(width)),
            "h": _pt(ay * float(height)),
        }
        if bbox["w"] <= 0 or bbox["h"] <= 0:
            continue

        counter[0] += 1
        shape_id = f"s{slide_index}_{counter[0]:02d}"
        kind = _shape_kind(shape)

        text = ""
        paras: list[dict] = []
        vertical_anchor = "top"
        if shape.has_text_frame:
            paras = _paragraphs(shape.text_frame)
            text = "\n".join(p["text"] for p in paras)
            raw_anchor = shape.text_frame.vertical_anchor
            if raw_anchor is not None:
                vertical_anchor = str(raw_anchor).split(" ")[0].split(".")[-1].lower()
        elif kind == "table":
            text = _table_text(shape)

        record = {
            "id": shape_id,
            "name": (shape.name or "")[:40],
            "type": kind,
            "bbox_pt": bbox,
            "text": text,
            "level": paras[0]["level"] if paras else 0,
            "font_pt": max((p["font_pt"] or 0) for p in paras) if paras else None,
            "bbox_source": source,
        }
        out.append(record)

        # 只有「真文本、多段、够高」才拆段落锚点
        if kind == "text" and len(paras) >= 2 and bbox["h"] > 30:
            children = _split_paragraphs(paras, bbox, shape_id, vertical_anchor)
            if children:
                # 段落锚点替换掉原框，避免同一块内容出现两个锚点
                out.pop()
                out.extend(children)


# ------------------------------------------------------------------ 播放能力
# 我们的舞台放的是 PowerPoint 导出的**静态 PNG**：动画（进入/强调/路径）和
# 视频/音频一个都放不出来。凡是这类片子，就得让 PowerPoint 自己放（§13.63）。
_AUDIO_VIDEO_EXT = {
    ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".mkv", ".webm", ".mpg", ".mpeg",
    ".mp3", ".wav", ".m4a", ".wma", ".aac", ".flac", ".ogg",
}


def playback_info(path: Path | str) -> dict:
    """这份 pptx 里有没有「静态图放不出来」的东西。

    直接读 zip，不依赖 PowerPoint / python-pptx 的动画支持（它没有）：
    - `media`：`ppt/media/` 下的视频/音频文件（图片不算）；
    - `animation`：slide XML 里有 `<p:timing>` 且有动画节点（`<p:anim…>` / `<p:set>`）；
    - `transition`：`<p:transition>`（切页特效，静态渲染同样丢失，但不影响内容）。

    解析失败一律当作「没有」，宁可回退到静态舞台，也不要因为探测挂了打不开片子。
    """
    info = {"media": False, "animation": False, "transition": False, "media_files": 0}
    try:
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if name.startswith("ppt/media/") and PurePosixPath(name).suffix.lower() in _AUDIO_VIDEO_EXT:
                    info["media_files"] += 1
            info["media"] = info["media_files"] > 0
            for name in z.namelist():
                if not (name.startswith("ppt/slides/slide") and name.endswith(".xml")):
                    continue
                xml = z.read(name)
                if b"<p:timing" in xml and (b"<p:anim" in xml or b"<p:set" in xml):
                    info["animation"] = True
                if b"<p:transition" in xml:
                    info["transition"] = True
                if info["animation"] and info["transition"]:
                    break
    except Exception as exc:
        log.debug("读取播放能力失败（按无动画处理）：%s", exc)
    return info


# ------------------------------------------------------------------ 入口
def parse_pptx(path: Path | str, deck_id: str = "", sha256: str = "") -> dict:
    path = Path(path)
    prs = Presentation(str(path))

    slide_w_pt = _pt(prs.slide_width)
    slide_h_pt = _pt(prs.slide_height)

    slides = []
    for index, slide in enumerate(prs.slides, start=1):
        notes = ""
        try:
            if slide.has_notes_slide:
                notes = (slide.notes_slide.notes_text_frame.text or "").strip()
        except Exception:
            notes = ""

        shapes: list[dict] = []
        _walk_shapes(slide.shapes, ((1.0, 0.0), (1.0, 0.0)), index, shapes, [0])

        slides.append(
            {
                "index": index,
                "notes": notes,
                "image": "",
                "image_px": {"w": 0, "h": 0},
                "shapes": shapes,
            }
        )

    title = _guess_title(slides) or path.stem
    return {
        "id": deck_id,
        "title": title,
        "source": "",
        "sha256": sha256,
        "slide_size_pt": {"w": slide_w_pt, "h": slide_h_pt},
        "slide_count": len(slides),
        "renderer": "",
        "parsed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        # 静态渲染放不出来动画/视频，导入时就记下来，开讲时据此决定用谁放（§13.63）
        "playback": playback_info(path),
        "slides": slides,
    }


def _guess_title(slides: list[dict]) -> str:
    """首页字号最大的那句当标题。"""
    if not slides:
        return ""
    best, best_size = "", 0.0
    for shape in slides[0]["shapes"]:
        if shape["type"] != "text" or not shape["text"].strip():
            continue
        size = shape.get("font_pt") or 0
        if size > best_size:
            best, best_size = shape["text"].split("\n")[0].strip(), size
    return best[:60]


def text_shapes(slide: dict) -> list[dict]:
    """可用于锚定的形状（有文字、有面积）。"""
    return [s for s in slide["shapes"] if s["type"] in ("text", "table") and s["text"].strip()]


# 避让用的「内容」：图片、图表、流程图被压住和压住文字一样，都是遮挡（§13.46）。
# 早先只拿 text_shapes 当禁区，角色会直接站在曲线图正中央。
CONTENT_TYPES = ("text", "table", "picture", "chart", "shape")


def content_shapes(slide: dict) -> list[dict]:
    """页面上占版面、压住就影响观看的形状（含图片/图表/组合里的图形）。

    和 `text_shapes()` 分工不同：那个给锚点用（必须带文字），这个给布局避让用。
    """
    out = []
    for shape in slide["shapes"]:
        if shape["type"] not in CONTENT_TYPES:
            continue
        box = shape["bbox_pt"]
        if box["w"] <= 0 or box["h"] <= 0:
            continue
        out.append(shape)
    return out
