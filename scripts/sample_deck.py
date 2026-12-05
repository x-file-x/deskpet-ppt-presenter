"""生成测试用样例 PPTX（不依赖网络、可重复）。

    python scripts/sample_deck.py data/sample.pptx
"""
from __future__ import annotations

import sys
from pathlib import Path

from pptx import Presentation
from pptx.util import Pt


def build(path: Path | str, with_notes: bool = True) -> Path:
    path = Path(path)
    prs = Presentation()
    prs.slide_width = Pt(960)
    prs.slide_height = Pt(540)
    blank = prs.slide_layouts[6]

    def textbox(slide, x, y, w, h, text, size, bold=False):
        box = slide.shapes.add_textbox(Pt(x), Pt(y), Pt(w), Pt(h))
        tf = box.text_frame
        tf.word_wrap = True
        for i, line in enumerate(text.split("\n")):
            para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            run = para.add_run()
            run.text = line
            run.font.size = Pt(size)
            run.font.bold = bold
        return box

    def notes(slide, text):
        if with_notes:
            slide.notes_slide.notes_text_frame.text = text

    # 1 封面
    s = prs.slides.add_slide(blank)
    textbox(s, 60, 170, 840, 90, "Q3 经营复盘", 40, True)
    textbox(s, 60, 280, 840, 50, "2026 年 10 月 · 经营分析会", 20)
    notes(s, "开场先说结论：营收继续增长，但转化率掉了 0.6 个点，这是今天要重点讨论的。")

    # 2 多段正文（用来验证段落级拆分）
    s = prs.slides.add_slide(blank)
    textbox(s, 60, 48, 840, 60, "三个关键结论", 30, True)
    box = s.shapes.add_textbox(Pt(80), Pt(140), Pt(760), Pt(300))
    tf = box.text_frame
    tf.word_wrap = True
    items = [
        "信息流渠道的获客成本环比上涨 18%，是转化率下滑的主因。",
        "私域复购率保持在 41%，比上季度还高了 2 个点。",
        "新品在华东地区的渗透率达到 12%，超出预期。",
    ]
    for i, item in enumerate(items):
        para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        run = para.add_run()
        run.text = "· " + item
        run.font.size = Pt(20)
    notes(s, "三条结论按重要性排序，第一条要展开讲，后面两条一句带过。")

    # 3 数据页
    s = prs.slides.add_slide(blank)
    textbox(s, 60, 48, 840, 60, "转化率趋势", 30, True)
    textbox(s, 80, 150, 380, 80, "Q3 转化率 2.1%，环比 -0.6pt", 26, True)
    textbox(s, 80, 260, 760, 120, "分渠道看，信息流从 1.8% 掉到 1.2%，搜索基本持平，私域小幅上升。", 18)
    notes(s, "这里重点解释信息流为什么掉：素材老化、出价策略调整，两个原因叠加。")

    # 4 表格页
    s = prs.slides.add_slide(blank)
    textbox(s, 60, 48, 840, 60, "分渠道明细", 30, True)
    rows, cols = 3, 3
    table = s.shapes.add_table(rows, cols, Pt(80), Pt(140), Pt(760), Pt(160)).table
    data = [["渠道", "Q2", "Q3"], ["信息流", "1.8%", "1.2%"], ["私域", "39%", "41%"]]
    for r in range(rows):
        for c in range(cols):
            cell = table.cell(r, c)
            cell.text = data[r][c]
            for para in cell.text_frame.paragraphs:
                for run in para.runs:
                    run.font.size = Pt(16)
    notes(s, "表格只念关键两行，不要把每个数字都读一遍。")

    # 5 收尾
    s = prs.slides.add_slide(blank)
    textbox(s, 60, 48, 840, 60, "下一步动作", 30, True)
    box = s.shapes.add_textbox(Pt(80), Pt(140), Pt(760), Pt(240))
    tf = box.text_frame
    tf.word_wrap = True
    for i, item in enumerate(["十月重做信息流素材，预算向私域倾斜。", "华东新品加投，目标渗透率 15%。"]):
        para = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        run = para.add_run()
        run.text = "· " + item
        run.font.size = Pt(20)
    notes(s, "最后确认责任人，散会前把时间点定下来。")

    path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(path))
    return path


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/sample.pptx")
    print(build(target))
