"""瞄一眼前台/放映中的 PPT：给「辅助演讲」提供页码和文件路径。

只用两样东西：
- **Win32** 判断鼠标/桌宠底下是哪个进程的窗口（拖宠物上去触发时用）；
- **COM** 读 PowerPoint / WPS 正在放映第几页（`SlideShowWindow.View.Slide.SlideIndex`）。

**全部尽力而为**：没装 Office、没在放映、COM 被别的进程占着 —— 一律返回 None，
调用方必须能接受 None（退化成手动翻页）。这里绝不抛异常到上层，也绝不阻塞：
每次都是「取一次属性就走」，没有 `sleep`、没有弹窗。
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from pathlib import Path

log = logging.getLogger("deskpet.ppt-watch")

_GA_ROOT = 2
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# 认得出来的放映程序
PRESENTATION_EXES = ("powerpnt.exe", "wpp.exe", "wps.exe", "kwpp.exe")

_app = None          # 缓存的 COM Application
_app_progid = ""
_app_fail = 0        # 连续失败次数：够多就先歇一会儿，别每 700ms 去打一次 COM


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def _exe_of_pid(pid: int) -> str | None:
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return Path(buf.value).name
    finally:
        _kernel32.CloseHandle(handle)


def window_exe_at(x: int, y: int) -> str | None:
    """屏幕上 (x, y) 这点属于哪个进程（返回 exe 文件名，小写）。

    **坐标用逻辑像素**：本进程不是 DPI-aware，Windows 会自动帮我们换算。
    """
    try:
        hwnd = _user32.WindowFromPoint(_POINT(int(x), int(y)))
        if not hwnd:
            return None
        root = _user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(root, ctypes.byref(pid))
        if not pid.value:
            return None
        name = _exe_of_pid(pid.value)
        return name.lower() if name else None
    except Exception as exc:  # 探测失败不该影响拖拽
        log.debug("window_exe_at 失败：%s", exc)
        return None


def is_presentation_app(exe: str | None) -> bool:
    return bool(exe) and exe.lower() in PRESENTATION_EXES


# ---------------------------------------------------------------- COM
def _powerpoint():
    """取 PowerPoint / WPS 的 COM 对象（缓存）。失败返回 None。"""
    global _app, _app_progid, _app_fail
    if _app is not None:
        return _app
    if _app_fail >= 3:
        return None  # 连续失败：本轮先不试了（由 reset() 放行重试）
    try:
        import win32com.client as win32
    except Exception:
        _app_fail = 99
        return None
    for progid in ("PowerPoint.Application", "Kwpp.Application"):
        try:
            _app = win32.GetActiveObject(progid)
            _app_progid = progid
            _app_fail = 0
            return _app
        except Exception:
            continue
    _app_fail += 1
    return None


def reset() -> None:
    """清掉缓存（换文件 / 用户手动结束放映后调用）。"""
    global _app, _app_progid, _app_fail
    _app = None
    _app_progid = ""
    _app_fail = 0


def active_deck_path() -> str | None:
    """当前 PowerPoint 里打开的那份 PPT 的完整路径。"""
    global _app_fail
    app = _powerpoint()
    if app is None:
        return None
    try:
        full = str(app.ActivePresentation.FullName)
        _app_fail = 0
    except Exception:
        _app_fail += 1
        return None
    path = Path(full) if full else None
    return str(path) if path and path.exists() else None


def slideshow_index() -> int | None:
    """放映中的第几页（1 起）。**没在放映 / 没装 Office 一律 None。**"""
    global _app_fail
    app = _powerpoint()
    if app is None:
        return None
    try:
        windows = app.SlideShowWindows
        if int(windows.Count) < 1:
            return None
        view = windows(1).View
        index = int(view.Slide.SlideIndex)
        _app_fail = 0
        return index if index > 0 else None
    except Exception:
        # 编辑态 / 放映已结束 / COM 忙：都不是错误，只是「读不到」
        return None


def slideshow_total() -> int | None:
    app = _powerpoint()
    if app is None:
        return None
    try:
        windows = app.SlideShowWindows
        if int(windows.Count) < 1:
            return None
        return int(windows(1).Presentation.Slides.Count)
    except Exception:
        return None


def slideshow_step(delta: int) -> bool:
    """让**正在放映的 PowerPoint** 前进/后退一页。成功 True。

    为什么不是发按键：放映窗口不一定有焦点（用户在跟桌宠说话，焦点可能还在别处），
    发 VK_RIGHT 会打到别的窗口上。COM 的 `View.Next()/Previous()` 不依赖焦点，
    和我们读页码用的是同一个对象，行为最可控。

    没在放映 / COM 忙 / 已经是最后一页 —— 一律 False，调用方退回翻自己的舞台。
    """
    if not delta:
        return False
    app = _powerpoint()
    if app is None:
        return False
    try:
        windows = app.SlideShowWindows
        if int(windows.Count) < 1:
            return False
        view = windows(1).View
        if delta > 0:
            view.Next()
        else:
            view.Previous()
        return True
    except Exception as exc:
        log.debug("slideshow_step 失败：%s", exc)
        return False


def _app_or_start():
    """拿 PowerPoint：没在跑就**启动一个**（放动画必须它自己上，§13.63）。

    拿到的实例如果只有无窗口的演示（渲染器留下的自动化实例），**直接返回 None**：
    对它放映会永久卡住 COM。宁可退回静态舞台，也不能把界面挂死（§13.64）。
    """
    app = _powerpoint()
    if app is not None:
        if _headless_only(app):
            # 渲染器中断留下的自动化实例：占着单实例名额却放不了映。
            # 先清掉（只清没有标题窗口的，用户文稿安全），再重新拿一次。
            log.warning("只找到无窗口的 PowerPoint 实例（渲染残留），清理后重试")
            try:
                from core.render_worker import kill_orphan_powerpoint  # 延迟导入

                kill_orphan_powerpoint(min_age=3.0)
            except Exception as exc:  # noqa: BLE001
                log.debug("清理残留失败：%s", exc)
            reset()
            app = _powerpoint()
            if app is not None and _headless_only(app):
                log.warning("无窗口实例仍在，放弃放映")
                return None
        if app is not None:
            return app
    global _app, _app_progid, _app_fail
    try:
        import win32com.client as win32

        app = win32.Dispatch("PowerPoint.Application")
        try:
            app.Visible = True
        except Exception:
            pass
        _app, _app_progid, _app_fail = app, "PowerPoint.Application", 0
        return app
    except Exception as exc:
        log.warning("启动 PowerPoint 失败：%s", exc)
        _app_fail = 3
        return None


def _windowed(prs) -> bool:
    """这份演示有没有窗口。

    渲染器用 `Presentations.Open(..., WithWindow=0)` 打开文稿，得到的是**无窗口**
    的演示；对它调 `SlideShowSettings.Run()` 会把 COM 永久挂住（§13.64）。
    """
    try:
        return int(prs.Windows.Count) > 0
    except Exception:
        return False


def _headless_only(app) -> bool:
    """这个 PowerPoint 实例里是不是只有无窗口的演示（= 渲染器的自动化实例）。"""
    try:
        count = int(app.Presentations.Count)
    except Exception:
        return False
    if count <= 0:
        return False
    for i in range(1, count + 1):
        try:
            if _windowed(app.Presentations(i)):
                return False
        except Exception:
            continue
    return True


def _find_open(app, target: Path):
    """在已打开的演示里按完整路径找**有窗口**的同一份文件。

    无窗口的那种是渲染器留下的，不能拿来放映 —— 跳过它，宁愿新开一份。
    """
    try:
        count = int(app.Presentations.Count)
    except Exception:
        return None
    for i in range(1, count + 1):
        try:
            prs = app.Presentations(i)
            if not _windowed(prs):
                continue
            if Path(str(prs.FullName)).resolve() == target.resolve():
                return prs
        except Exception:
            continue
    return None


def start_slideshow(path: str | Path) -> bool:
    """让 PowerPoint 从头（当前页）开始放映这份文件。成功 True。

    为什么要它自己放：我们的舞台是静态 PNG，动画和视频放不出来。
    已经在放同一份就直接复用；已经在放别的就返回 False（不抢）。
    """
    target = Path(path)
    if not target.exists():
        return False
    app = _app_or_start()
    if app is None:
        return False
    try:
        if int(app.SlideShowWindows.Count) > 0:
            return True            # 已经在放映：直接接管页码同步
        prs = _find_open(app, target)
        if prs is None:
            prs = app.Presentations.Open(str(target.resolve()), ReadOnly=-1, WithWindow=-1)
        if not _windowed(prs):
            # 兜底：某些残留实例就算 WithWindow=True 也开不出窗口
            log.warning("打开的演示没有窗口，放弃放映（会卡住 COM）")
            return False
        prs.SlideShowSettings.Run()
        log.info("已启动 PowerPoint 放映：%s", target.name)
        return True
    except Exception as exc:
        log.warning("启动放映失败：%s", exc)
        return False


def goto_slide(index: int) -> bool:
    """放映中跳到第 index 页（1 起）。动画/视频的片子靠它跟讲稿同步。"""
    app = _powerpoint()
    if app is None:
        return False
    try:
        windows = app.SlideShowWindows
        if int(windows.Count) < 1:
            return False
        windows(1).View.GotoSlide(int(index))
        return True
    except Exception as exc:
        log.debug("goto_slide 失败：%s", exc)
        return False


def end_slideshow() -> bool:
    """结束放映（收尾时调用；用户已经自己按 Esc 的话会失败，属正常）。"""
    app = _powerpoint()
    if app is None:
        return False
    try:
        windows = app.SlideShowWindows
        if int(windows.Count) < 1:
            return False
        windows(1).View.Exit()
        return True
    except Exception as exc:
        log.debug("end_slideshow 失败：%s", exc)
        return False


def probe() -> dict:
    """一次性把状态摊开（日志/排障用）。"""
    return {
        "exe_under_pet": window_exe_at(0, 0),
        "com_ready": _app is not None,
        "progid": _app_progid,
        "deck": active_deck_path(),
        "slide": slideshow_index(),
    }
