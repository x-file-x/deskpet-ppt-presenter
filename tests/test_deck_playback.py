"""播放能力探测（§13.63）：动画/视频必须能识别出来，才谈得上交给 PowerPoint 放。"""
from __future__ import annotations

import zipfile

from core import deck_parser


def _zip(tmp_path, files: dict) -> str:
    p = tmp_path / "deck.pptx"
    with zipfile.ZipFile(p, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return str(p)


def test_video_and_audio_count_as_media(tmp_path):
    p = _zip(tmp_path, {
        "ppt/media/movie.mp4": b"0" * 10,
        "ppt/media/voice.mp3": b"0" * 10,
        "ppt/media/photo.png": b"0" * 10,
    })
    info = deck_parser.playback_info(p)
    assert info["media"] is True
    assert info["media_files"] == 2          # 图片不算


def test_images_only_is_not_media(tmp_path):
    p = _zip(tmp_path, {"ppt/media/photo.png": b"0" * 10})
    assert deck_parser.playback_info(p)["media"] is False


def test_animation_detected_from_timing(tmp_path):
    p = _zip(tmp_path, {
        "ppt/slides/slide1.xml": "<p:sld><p:timing><p:animEffect/></p:timing></p:sld>",
    })
    assert deck_parser.playback_info(p)["animation"] is True


def test_slide_without_timing_is_not_animated(tmp_path):
    p = _zip(tmp_path, {"ppt/slides/slide1.xml": "<p:sld><p:cSld/></p:sld>"})
    assert deck_parser.playback_info(p)["animation"] is False


def test_broken_file_returns_false(tmp_path):
    """探测失败不能挡住开讲：一律当「没有」，退静态舞台。"""
    p = tmp_path / "broken.pptx"
    p.write_bytes(b"not a zip")
    info = deck_parser.playback_info(p)
    assert info == {"media": False, "animation": False, "transition": False, "media_files": 0}


# ------------------------------------------------------------ 无窗口残留实例（§13.64）
class _FakePrs:
    def __init__(self, full_name="a.pptx", windows=1):
        self.FullName = full_name
        self.Windows = type("W", (), {"Count": windows})()


class _FakeApp:
    def __init__(self, prs):
        self._prs = prs
        self.Presentations = type(
            "P", (), {"Count": len(prs), "__call__": lambda self, i: prs[i - 1]}
        )()


def test_windowed_detects_windowless_presentation():
    """渲染器用 WithWindow=0 打开的演示 Windows.Count == 0，不能拿来放映。"""
    assert deck_parser is not None      # 占位，避免 lint 报未使用
    from infra import ppt_watch

    assert ppt_watch._windowed(_FakePrs(windows=1)) is True
    assert ppt_watch._windowed(_FakePrs(windows=0)) is False


def test_headless_only_recognises_render_leftover():
    from infra import ppt_watch

    assert ppt_watch._headless_only(_FakeApp([_FakePrs(windows=0)])) is True
    assert ppt_watch._headless_only(_FakeApp([_FakePrs(windows=1)])) is False
    # 用户开着的文稿 + 渲染残留：有窗口就不算 headless，绝不能动
    assert ppt_watch._headless_only(
        _FakeApp([_FakePrs(windows=0), _FakePrs("b.pptx", windows=1)])
    ) is False


def test_find_open_skips_windowless_copy():
    """同一份文件既有无窗口的渲染副本、也有用户打开的窗口副本：必须挑有窗口那个。"""
    from infra import ppt_watch

    app = _FakeApp([_FakePrs("a.pptx", windows=0), _FakePrs("a.pptx", windows=1)])
    picked = ppt_watch._find_open(app, deck_parser.Path("a.pptx"))
    assert picked is not None and ppt_watch._windowed(picked) is True

    only_headless = _FakeApp([_FakePrs("a.pptx", windows=0)])
    assert ppt_watch._find_open(only_headless, deck_parser.Path("a.pptx")) is None
