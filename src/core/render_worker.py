"""独立进程里的 PowerPoint 导出 worker。

为什么单独起进程：主进程一旦持有 PowerPoint 的 COM 引用，解释器退出会卡在
Release/Quit 上（表现为「pytest 全过但不退出」「应用关不掉」）。子进程隔离后
超时可直接 kill，主进程干净。

**结果走文件而不是 stdout**：打包成 `--windowed` 的 exe 后没有控制台，
`print()` 可能拿不到 stdout。写文件对「源码运行」和「exe 运行」都稳。

结果文件内容（父进程边跑边轮询，结束时读最终值）：
    {"done": 3, "total": 5, "images": [...], "errors": [...], "error": "..."}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path

from infra import log as _log_mod

log = _log_mod.get("renderer")

# 残留实例至少活了这么久才认定为「僵尸」：刚开始启动的实例还没建窗口，别误杀。
ORPHAN_MIN_AGE = 120.0


def _write(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


# ------------------------------------------------------------------ 僵尸实例清理
def _titled_pids() -> set[int]:
    """有可见标题窗口的进程 id —— 这些是用户自己开着的东西，绝不碰。"""
    try:
        import win32gui
        import win32process
    except ImportError:
        return set()

    pids: set[int] = set()

    def _cb(hwnd, _):
        try:
            if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowTextLength(hwnd) > 0:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                pids.add(pid)
        except Exception:  # noqa: BLE001
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:  # noqa: BLE001
        return set()
    return pids


def _powerpoint_pids() -> dict[int, float]:
    """{pid: 创建时间戳}，只挑 POWERPNT。"""
    try:
        import win32api
        import win32con
        import win32process
    except ImportError:
        return {}

    out: dict[int, float] = {}
    for pid in win32process.EnumProcesses():
        handle = None
        try:
            handle = win32api.OpenProcess(
                win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid
            )
            exe = win32process.GetModuleFileNameEx(handle, 0) or ""
            if not exe.lower().endswith("powerpnt.exe"):
                continue
            created = win32process.GetProcessTimes(handle)["CreationTime"].timestamp()
            out[pid] = created
        except Exception:  # noqa: BLE001
            continue
        finally:
            if handle is not None:
                try:
                    win32api.CloseHandle(handle)
                except Exception:  # noqa: BLE001
                    pass
    return out


def kill_orphan_powerpoint(min_age: float = ORPHAN_MIN_AGE) -> list[int]:
    """清掉「没有可见窗口、且已经活了很久」的 POWERPNT。

    为什么必须做：PowerPoint 是单实例应用，`CreateObject` 会**复用**已有实例。
    上一次渲染被 kill 后留下一个不会再响应 COM 的自动化实例，新任务连上去就会
    永远卡在 `Presentations.Open`/`Export` —— 实测卡了 4 分钟一页都没出来（§13.44）。
    有窗口的是用户自己开的文稿，不能动。
    """
    if sys.platform != "win32":
        return []
    try:
        import win32api
        import win32con
    except ImportError:
        return []

    now = time.time()
    titled = _titled_pids()
    killed: list[int] = []
    for pid, created in _powerpoint_pids().items():
        if pid in titled:
            continue
        if now - created < min_age:
            continue
        handle = None
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pid)
            win32api.TerminateProcess(handle, 1)
            killed.append(pid)
        except Exception:  # noqa: BLE001
            continue
        finally:
            if handle is not None:
                try:
                    win32api.CloseHandle(handle)
                except Exception:  # noqa: BLE001
                    pass
    if killed:
        log.warning("清理残留 PowerPoint 实例：%s", "、".join(str(p) for p in killed))
    return killed


def _export(
    source: Path, out_dir: Path, count: int, width: int, height: int, result_path: Path
) -> dict:
    """整段导出都跑在同一个工作线程里。

    COM 的单元(apartment)是**按线程**的：在线程 A 初始化、线程 B 调用会报
    「尚未调用 CoInitialize」。所以初始化、CreateObject、Export 必须同线程。
    主线程只负责等待超时——子进程可以随时被丢弃，卡死就报错退出。

    `phase` 会写进结果文件，让父进程知道现在是「还在启动 PowerPoint」还是
    「正在逐页导出」。不然大文件前十几秒 UI 只能显示「渲染第 0 页」，看着像卡死。
    """
    state: dict = {"done": 0, "total": count, "images": [], "errors": [], "phase": "starting"}
    _write(result_path, state)

    def work() -> None:
        import pythoncom

        try:
            pythoncom.CoInitialize()
        except Exception:
            pass

        import comtypes.client

        app = None
        presentation = None
        owned = False
        try:
            # 父进程（slide_renderer）在起我们之前已经清过残留实例并留了释放时间，
            # 这里再扫一次只是兜底：万一清理与启动之间又冒出来一个
            kill_orphan_powerpoint()

            state["phase"] = "opening"
            _write(result_path, state)

            before = set(_powerpoint_pids())
            app = comtypes.client.CreateObject("PowerPoint.Application")
            # 这次是不是我们自己启的？复用的用户实例最后不能 Quit，否则会把人家
            # 正在编辑的文稿一起关掉。
            owned = bool(set(_powerpoint_pids()) - before)
            try:
                app.Visible = 1  # PowerPoint 不允许隐藏主窗口
            except Exception:
                pass
            try:
                app.DisplayAlerts = 1  # ppAlertsNone：别弹「是否修复」之类把 COM 堵死
            except Exception:
                pass
            presentation = app.Presentations.Open(
                str(source.resolve()), ReadOnly=-1, WithWindow=0
            )

            state["phase"] = "exporting"
            _write(result_path, state)

            for i in range(1, count + 1):
                target = out_dir / f"slide_{i:03d}.png"
                exported = False
                err_msg = ""
                for _attempt in (1, 2):
                    try:
                        presentation.Slides(i).Export(str(target), "PNG", width, height)
                        exported = target.exists() and target.stat().st_size > 0
                        if not exported:
                            err_msg = "导出后文件不存在或为空"
                    except Exception as exc:  # noqa: BLE001
                        exported = False
                        err_msg = f"{type(exc).__name__}: {exc}"
                    if exported:
                        break
                if exported:
                    state["images"].append(
                        {"index": i, "path": str(target), "w": width, "h": height}
                    )
                else:
                    state["errors"].append(f"第 {i} 页：{err_msg}")
                state["done"] = i
                _write(result_path, state)
        except Exception as exc:  # noqa: BLE001
            state["error"] = str(exc)
        finally:
            try:
                if presentation is not None:
                    presentation.Close()
            except Exception:
                pass
            try:
                if app is not None and owned:
                    app.Quit()
            except Exception:
                pass
            _write(result_path, state)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    # 启动 PowerPoint + 每页 10 秒的宽裕预算；超时说明 PPT 卡死了
    worker.join(timeout=30 + count * 10)
    if worker.is_alive():
        state["error"] = "PowerPoint 无响应（可能有残留进程），请关闭 PowerPoint 后重试"
        _write(result_path, state)
        # 线程还挂在 COM 里：把它启动的实例一起清掉，别留给下一次
        kill_orphan_powerpoint(min_age=0.0)
    return state


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--count", type=int, required=True)
    ap.add_argument("--width", type=int, required=True)
    ap.add_argument("--height", type=int, required=True)
    ap.add_argument("--result", required=True)
    args = ap.parse_args(argv)

    _log_mod.setup()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    result_path = Path(args.result)
    state = _export(Path(args.source), out_dir, args.count, args.width, args.height, result_path)
    return 0 if state.get("images") else 1


if __name__ == "__main__":
    sys.exit(main())
