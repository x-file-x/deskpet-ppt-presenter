"""PowerPoint 后台通道（§13.64）。

这组用例守的是一条红线：**UI 线程永远不能因为 PowerPoint 卡住而卡住**。
2026-11-16 02:02 双击开讲把桌宠冻死，就是 COM 直接在 UI 线程里等。
"""
from __future__ import annotations

import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from infra import com_bridge


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _pump(qapp, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qapp.processEvents()
        time.sleep(0.01)


class FakeBackend:
    def __init__(self, index=2, start=True, step=True, delay=0.0):
        self.index = index
        self.start = start
        self.step = step
        self.delay = delay
        self.calls = []
        self.threads = set()

    def _note(self, name):
        self.calls.append(name)
        self.threads.add(threading.get_ident())

    def slideshow_index(self):
        self._note("index")
        if self.delay:
            time.sleep(self.delay)
        return self.index

    def start_slideshow(self, path):
        self._note(f"start:{path}")
        if self.delay:
            time.sleep(self.delay)
        return self.start

    def slideshow_step(self, delta):
        self._note(f"step:{delta}")
        return self.step

    def goto_slide(self, index):
        self._note(f"goto:{index}")
        return True

    def end_slideshow(self):
        self._note("end")
        return True


def test_index_returns_via_signal_and_runs_off_main_thread(qapp):
    """取页码在后台线程执行，结果用信号回主线程。"""
    backend = FakeBackend(index=7)
    bridge = com_bridge.PptBridge(backend=backend)
    got = []
    bridge.index_ready.connect(got.append)

    main_ident = threading.get_ident()
    assert bridge.request_index() is True
    _pump(qapp, 2.0)

    assert got == [7]
    assert backend.threads and main_ident not in backend.threads, "COM 必须不在 UI 线程跑"
    assert bridge.busy is False
    bridge.stop()


def test_hung_com_does_not_block_the_caller(qapp):
    """后端卡住 2 秒，调用方也必须立刻返回（这就是双击不卡的关键）。"""
    backend = FakeBackend(index=1, delay=2.0)
    bridge = com_bridge.PptBridge(backend=backend)
    bridge.request_index()

    t0 = time.monotonic()
    qapp.processEvents()          # 模拟 UI 还在处理点击/重绘
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5, f"UI 线程被阻塞了 {elapsed:.2f}s"

    # 后台还占着：这时再投请求应该被丢掉，而不是排队堆积
    assert bridge.request_index() is False
    bridge.stop()


def test_timeout_fires_dead_once_and_disables(qapp, monkeypatch):
    """超过阈值没回话 → 熔断一次，之后请求一律拒绝。"""
    monkeypatch.setattr(com_bridge, "TIMEOUT_S", 0.2)
    backend = FakeBackend(index=1, delay=1.5)
    bridge = com_bridge.PptBridge(backend=backend)
    dead = []
    bridge.dead.connect(dead.append)

    bridge.request_index()
    _pump(qapp, 1.2)

    assert len(dead) == 1, dead
    assert bridge.available is False
    assert bridge.request_index() is False
    bridge.stop()


def test_start_and_step_report_results(qapp):
    backend = FakeBackend(start=False, step=True)
    bridge = com_bridge.PptBridge(backend=backend)
    started, stepped = [], []
    bridge.start_finished.connect(lambda ok, msg: started.append((ok, msg)))
    bridge.step_finished.connect(lambda ok, page: stepped.append((ok, page)))

    bridge.request_start("a.pptx")
    _pump(qapp, 2.0)
    bridge.request_step(-1)
    _pump(qapp, 2.0)

    assert started == [(False, "PowerPoint 没接管放映")]
    assert stepped == [(True, 2)], "回执要带真实页码"
    # 翻页回执要顺带读一次页码（告诉界面到底换页没）
    assert backend.calls == ["start:a.pptx", "step:-1", "index"]
    bridge.stop()


def test_backend_exception_is_reported_not_raised(qapp):
    class Boom(FakeBackend):
        def slideshow_index(self):
            raise RuntimeError("COM 炸了")

    bridge = com_bridge.PptBridge(backend=Boom())
    got = []
    bridge.index_ready.connect(got.append)
    bridge.request_index()
    _pump(qapp, 2.0)
    assert got == [-1], "异常要退化成「没放映」，不能把线程打死"
    bridge.stop()


def test_start_gets_a_longer_budget_than_index(qapp, monkeypatch):
    """启动放映要冷启动 PowerPoint（实测 5~15s），不能和取页码共用一个超时。

    原来统一 4 秒：PowerPoint 还没起来就被判失联，表现就是「动画和视频还是不出」（§13.65）。
    """
    monkeypatch.setattr(com_bridge, "TIMEOUT_S", 0.2)
    monkeypatch.setattr(com_bridge, "START_TIMEOUT_S", 1.0)
    backend = FakeBackend(start=True, delay=0.6)
    bridge = com_bridge.PptBridge(backend=backend)
    started, dead = [], []
    bridge.start_finished.connect(lambda ok, msg: started.append((ok, msg)))
    bridge.dead.connect(dead.append)

    bridge.request_start("a.pptx")
    _pump(qapp, 0.5)
    assert started == [], "1 秒预算还没到，不该提前判失败"

    _pump(qapp, 1.0)
    assert started == [(True, "")]
    assert dead == []
    bridge.stop()


def test_start_timeout_reports_failure_without_double_talking(qapp, monkeypatch):
    """启动超时只说一句「没接管」，不要顺带再报一次「PowerPoint 失联」。"""
    monkeypatch.setattr(com_bridge, "START_TIMEOUT_S", 0.2)
    backend = FakeBackend(delay=1.5)
    bridge = com_bridge.PptBridge(backend=backend)
    started, dead = [], []
    bridge.start_finished.connect(lambda ok, msg: started.append((ok, msg)))
    bridge.dead.connect(dead.append)

    bridge.request_start("a.pptx")
    _pump(qapp, 0.6)
    assert started and started[0][0] is False
    assert "超时" in started[0][1]
    assert dead == []
    bridge.stop()
