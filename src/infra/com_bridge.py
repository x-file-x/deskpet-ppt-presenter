"""把所有 PowerPoint COM 调用搬到后台线程（§13.64）。

**为什么必须这样**：COM 是跨进程同步调用。PowerPoint 一旦在忙（正在导出、
弹了不可见的对话框、或者是渲染器用 `WithWindow=0` 留下的无窗口实例），
调用会**无限期阻塞**，而且不会抛异常 —— 调用方就那么停在那里。

2026-11-16 02:02 的实拍：双击开讲 → `start_assist()` 里直接调
`ppt_watch.slideshow_index()` / `start_slideshow()` → 卡死。
现场证据：舞台窗口停在隐藏态、日志停在「演讲模式：辅助演讲」、
后台 TTS 线程还在刷错误（进程没崩，是 UI 线程被 COM 挂住了）。

**设计**：
- 一个 daemon 线程串行处理请求（PowerPoint 是 STA，不能并发打）；
- 结果通过 Qt 信号回主线程（信号从别的线程 emit 会自动排队，不用 QThread 也能跨线程）；
- 主线程 `QTimer` 当看门狗：单个请求超过 `TIMEOUT_S` 没回来 → 判定失联，
  **本次会话熔断**（`available=False`），清空积压，绝不把请求越堆越多；
- 熔断后调用方必须退化成静态舞台，不能再指望 PowerPoint。

daemon 线程即使永远卡在 COM 里也不影响退出进程 —— 这是我们想要的：
宁可丢一个僵尸线程，也不能让用户关不掉桌宠。
"""
from __future__ import annotations

import logging
import queue
import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

log = logging.getLogger("deskpet.com-bridge")

# 取页码 / 翻页：属性读取，正常是毫秒级；超过这么久基本就是被对话框挡住了。
TIMEOUT_S = 3.0
# **启动放映要单独给长超时**：PowerPoint 没开着时要冷启动进程（实测 5~15 秒），
# 再打开 16 页的文稿、进全屏。原来和取页码共用 4 秒，冷启动必被误杀，
# 表现就是「动画和视频还是不出」（§13.65）。
START_TIMEOUT_S = 25.0


class PptBridge(QObject):
    """PowerPoint 调用的后台通道。UI 线程只发请求、只收信号，绝不阻塞。"""

    index_ready = Signal(int)          # >0 放映页码；-1 = 没在放映 / 读不到
    start_finished = Signal(bool, str)  # 成功?, 失败原因
    step_finished = Signal(bool, int)  # 翻页是否成功 + 翻完后真实页码（-1 读不到）
    dead = Signal(str)                 # 熔断：本次会话不要再驱动 PowerPoint

    def __init__(self, backend=None, parent=None):
        if backend is None:  # 延迟导入：测试可以塞假的 backend
            from infra import ppt_watch as backend  # noqa: PLC0415
        # DeskPetApp 不是 QObject，不能当 parent；靠调用方持有引用防 GC
        super().__init__(parent if parent is not None else None)
        self._backend = backend
        self._q: queue.Queue = queue.Queue()
        self._inflight_kind = ""
        self._inflight_at = 0.0
        self._inflight_timeout = TIMEOUT_S
        self._dead = False
        self._lock = threading.Lock()

        self._thread = threading.Thread(
            target=self._loop, name="deskpet-ppt-com", daemon=True
        )
        self._thread.start()

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._check_timeout)
        self._timer.start()

    # ------------------------------------------------------------ 对外接口
    @property
    def available(self) -> bool:
        """PowerPoint 还能不能驱动。熔断后为 False。"""
        return not self._dead

    @property
    def busy(self) -> bool:
        return bool(self._inflight_kind)

    def request_index(self) -> bool:
        return self._submit("index", None)

    def request_start(self, path) -> bool:
        return self._submit("start", str(path))

    def request_step(self, delta: int) -> bool:
        return self._submit("step", int(delta))

    def request_goto(self, index: int) -> bool:
        return self._submit("goto", int(index))

    def request_end(self) -> bool:
        return self._submit("end", None)

    def stop(self) -> None:
        self._timer.stop()
        self._q.put(None)

    # ------------------------------------------------------------ 内部
    def _submit(self, kind: str, payload) -> bool:
        """投一个请求。熔断、或上一个还没回来，就直接放弃（返回 False）。

        **不做排队**：PowerPoint 卡住时排队只会让积压越来越长，
        等它恢复过来会一次性执行一堆过期指令（比如连翻十页）。
        """
        if self._dead:
            return False
        with self._lock:
            if self._inflight_kind:
                return False
            self._inflight_kind = kind
            self._inflight_at = time.monotonic()
            self._inflight_timeout = START_TIMEOUT_S if kind == "start" else TIMEOUT_S
        self._q.put((kind, payload))
        return True

    def _loop(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            kind, payload = item
            try:
                self._run(kind, payload)
            except Exception as exc:  # noqa: BLE001 —— 任何异常都不许打死这条线程
                log.warning("PowerPoint 调用失败（%s）：%s", kind, exc)
                self._emit_failure(kind, str(exc))
            finally:
                with self._lock:
                    self._inflight_kind = ""
                    self._inflight_at = 0.0

    def _run(self, kind: str, payload) -> None:
        if kind == "index":
            idx = self._backend.slideshow_index()
            self.index_ready.emit(int(idx) if idx else -1)
        elif kind == "start":
            ok = bool(self._backend.start_slideshow(payload))
            self.start_finished.emit(ok, "" if ok else "PowerPoint 没接管放映")
        elif kind == "step":
            ok = bool(self._backend.slideshow_step(int(payload)))
            # 带一页真实页码回来：带主动画的页，View.Next() 只推进一步动画，
            # 页码不会变 —— 不读的话界面会说「翻好了」，用户以为坏了（§13.65）。
            idx = self._backend.slideshow_index() if ok else None
            self.step_finished.emit(ok, int(idx) if idx else -1)
        elif kind == "goto":
            self._backend.goto_slide(int(payload))
        elif kind == "end":
            self._backend.end_slideshow()

    def _emit_failure(self, kind: str, message: str) -> None:
        if kind == "index":
            self.index_ready.emit(-1)
        elif kind == "start":
            self.start_finished.emit(False, message)
        elif kind == "step":
            self.step_finished.emit(False, -1)

    def _check_timeout(self) -> None:
        if self._dead:
            return
        with self._lock:
            kind, started = self._inflight_kind, self._inflight_at
            budget = self._inflight_timeout
        if not kind:
            return
        waited = time.monotonic() - started
        if waited < budget:
            return
        self._dead = True
        with self._lock:
            self._inflight_kind = ""
            self._inflight_at = 0.0
        # 清空积压：卡住期间攒的请求全是过期的
        dropped = 0
        while True:
            try:
                self._q.get_nowait()
                dropped += 1
            except queue.Empty:
                break
        log.warning(
            "PowerPoint 调用超时（%s 等了 %.1fs），本次会话不再驱动它；丢弃 %d 个积压请求",
            kind, waited, dropped,
        )
        if kind == "start":
            # 启动超时只按「没接管」处理，不要顺带报一次「失联」把话说两遍
            self.start_finished.emit(False, "启动放映超时")
        else:
            self.dead.emit(f"{kind} 超过 {budget:.0f} 秒没响应")
