"""pytest 公共夹具：每个测试用独立数据根，避免污染真实配置。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _reset_tts_edge_state():
    """每个用例都从「网络正常」开始：断网退避是模块级状态，不重置会串味。"""
    try:
        from infra import tts
    except Exception:  # pragma: no cover
        yield
        return
    tts.reset_edge_state()
    yield
    tts.reset_edge_state()


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    """把 DESKPET_ROOT 指到临时目录，配置/缓存全部落在这里。"""
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("DESKPET_ROOT", str(root))
    from infra import paths

    paths.ensure_dirs()

    # 把真实形象素材带进临时数据根，让 UI 测试走「有素材」这条真实路径
    src = ROOT / "assets" / "pet"
    if src.exists():
        for item in src.glob("pet.*"):
            (paths.pet_asset_dir() / item.name).write_bytes(item.read_bytes())
    return root


@pytest.fixture(scope="session")
def sample_pptx(tmp_path_factory):
    from scripts.sample_deck import build

    target = tmp_path_factory.mktemp("fixtures") / "sample.pptx"
    return build(target)


@pytest.fixture()
def parsed_deck(data_root, sample_pptx):
    from core import deck_parser

    deck = deck_parser.parse_pptx(sample_pptx, "d_test", "sha_test")
    return deck
