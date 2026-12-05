"""导入流水线集成测试（真实调用 PowerPoint 导出，较慢）。

没有 PowerPoint 时整组跳过——不静默降级成假结果。

**建议单独跑**：`pytest tests/test_pipeline.py -q`。
和全量一起跑时，PowerPoint 冷启动 + 前面测试占的内存，偶尔会让导出超时
（表现是某一页没图），那不是代码回归。全量里出这类红，先单跑这个文件复核。
"""
from __future__ import annotations

import pytest
from PIL import Image

from core import pipeline, slide_renderer
from infra import paths

PPT_AVAILABLE = slide_renderer.detect_backend() == slide_renderer.BACKEND_PPT
pytestmark = pytest.mark.skipif(not PPT_AVAILABLE, reason="本机没有 PowerPoint，跳过真实渲染测试")


def test_import_end_to_end(data_root, sample_pptx):
    deck, script = pipeline.import_deck(sample_pptx, _settings())

    assert deck["slide_count"] == 5
    assert deck["renderer"] == slide_renderer.BACKEND_PPT
    assert deck["sha256"]
    assert deck["source"].startswith("data/decks/")

    # 每页都要有图，且是真图（不是空白）
    for slide in deck["slides"]:
        image_path = paths.resolve(slide["image"])
        assert image_path.exists(), f"第 {slide['index']} 页没有渲染图"
        assert slide["image_px"]["w"] == 1920
        with Image.open(image_path) as img:
            assert img.width == 1920
            assert len(img.convert("RGB").getcolors(maxcolors=100000) or []) > 1

    # 讲解稿非空、锚点合法
    shape_ids = {s["id"] for slide in deck["slides"] for s in slide["shapes"]}
    total = 0
    for slide in script["slides"]:
        for seg in slide["segments"]:
            total += 1
            assert seg["text"]
            assert seg["anchor"] is None or seg["anchor"] in shape_ids
    assert total >= deck["slide_count"]


def test_reimport_uses_cache(data_root, sample_pptx):
    deck1, _ = pipeline.import_deck(sample_pptx, _settings())
    # 前提：第一次导入得**完整**渲染出图。PowerPoint 忙的时候偶尔会漏导出某一页，
    # 第二次导入就会把整组图重导一遍（mtime 变）——那是渲染抖动，不是缓存坏了。
    # 真·渲染完整性由 test_import_end_to_end 负责，这里不重复判。
    missing = [s for s in deck1["slides"] if not s.get("image") or not paths.resolve(s["image"]).exists()]
    if missing:
        pytest.skip(f"首次导入有 {len(missing)} 页没渲染出来（PowerPoint 忙），缓存语义无法验证")
    first_image = paths.resolve(deck1["slides"][0]["image"])
    mtime = first_image.stat().st_mtime_ns

    deck2, _ = pipeline.import_deck(sample_pptx, _settings())
    assert deck2["id"] == deck1["id"], "同内容应复用 deck id"
    assert paths.resolve(deck2["slides"][0]["image"]).stat().st_mtime_ns == mtime, "命中缓存不该重新渲染"


def test_settings_records_deck(data_root, sample_pptx):
    from infra import config

    deck, _ = pipeline.import_deck(sample_pptx, _settings())
    settings = config.load_settings()
    ids = [d["id"] for d in settings["decks"]]
    assert deck["id"] in ids


def _settings() -> dict:
    from infra import config

    settings = config.load_settings()
    settings["llm"]["api_key"] = ""  # 强制走本地规则，避免测试依赖网络
    return settings
