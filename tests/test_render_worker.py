"""渲染 worker 的安全性测试。

`kill_orphan_powerpoint` 是这一轮（§13.44）加的：上一次渲染被 kill 后会留下
一个不再响应 COM 的自动化实例，新任务连上去就永远卡在 Open/Export。
这里只测它的「不误伤」与「不抛异常」，真实清理要靠 Windows + PowerPoint 环境。
"""
from __future__ import annotations

import sys

from core import render_worker


def test_kill_orphan_returns_list_not_exception():
    """无论平台、无论有没有 PowerPoint，都不能抛异常。"""
    result = render_worker.kill_orphan_powerpoint()
    assert isinstance(result, list)


def test_titled_pids_is_set():
    pids = render_worker._titled_pids()
    assert isinstance(pids, set)


def test_powerpoint_pids_returns_dict():
    pids = render_worker._powerpoint_pids()
    assert isinstance(pids, dict)


def test_kill_orphan_with_min_age_zero_is_safe_on_clean_machine():
    """min_age=0 表示「哪怕刚启动也清」。在没有 POWERPNT 的测试机上应返回空。"""
    result = render_worker.kill_orphan_powerpoint(min_age=0.0)
    # 测试机可能有用户自己开的 PowerPoint，那种有窗口不会被杀；
    # 这里只断言「不崩 + 返回 list」，不强求一定为空
    assert isinstance(result, list)


# ---------------------------------------------------------------- 渲染后端探测
def test_has_powerpoint_falls_back_to_registry(monkeypatch, tmp_path):
    """换机场景：Office 装在非标准目录（Office15/自定义路径）时，
    写死的候选路径全落空，必须靠注册表兜住，否则误报「缺渲染器」（§13.66）。"""
    from core import slide_renderer

    monkeypatch.setattr(slide_renderer, "_PPT_CANDIDATES", (str(tmp_path / "nope.exe"),))
    monkeypatch.setattr(slide_renderer, "_ppt_from_registry", lambda: True)
    assert slide_renderer.has_powerpoint() is True


def test_detect_backend_none_without_ppt_and_soffice(monkeypatch, tmp_path):
    from core import slide_renderer

    monkeypatch.setattr(slide_renderer, "_PPT_CANDIDATES", (str(tmp_path / "nope.exe"),))
    monkeypatch.setattr(slide_renderer, "_ppt_from_registry", lambda: False)
    monkeypatch.setattr(slide_renderer, "find_soffice", lambda: None)
    assert slide_renderer.detect_backend() == slide_renderer.BACKEND_NONE


def test_registry_probe_never_raises():
    """没有 PowerPoint 的机器上也只该返回 False，不能抛异常。"""
    from core import slide_renderer

    assert isinstance(slide_renderer._ppt_from_registry(), bool)
