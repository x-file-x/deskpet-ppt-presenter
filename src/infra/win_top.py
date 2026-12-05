"""把窗口顶回「置顶层最前」。

为什么需要：Qt 的 `WindowStaysOnTopHint` 只保证「在**非**置顶窗口之上」，
并不保证「在**所有**置顶窗口之上」。全屏放映的 PowerPoint 自己也是置顶窗口
（WS_EX_TOPMOST），置顶层内部按**激活顺序**排——用户只要在放映里按一下键，
它的窗口就跑到我们前面，桌宠看着就是「凭空消失」了（§13.55）。

`SetWindowPos(HWND_TOPMOST)` 配合 `SWP_NOACTIVATE` 只挪 z 序、不抢焦点，
正好治这个：定时（跟着辅助演讲的轮询）调一次，桌宠就一直在放映上面。

**只在 Windows 上有意义**：其它平台 `SetWindowPos` 不存在，函数直接返回 False，
调用方不用判断平台。
"""
from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes

log = logging.getLogger("deskpet.win-top")

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_NOOWNERZORDER = 0x0200
_HWND_TOPMOST = wintypes.HWND(-1)

_user32 = ctypes.WinDLL("user32", use_last_error=True) if sys.platform == "win32" else None

if _user32 is not None:
    # 必须显式声明：ctypes 默认把整型参数按 C int 传，64 位下会把 HWND 截成 32 位
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL


def keep_above(hwnd: int | None) -> bool:
    """把 hwnd 挪到置顶层最前（不激活、不改位置和大小）。失败返回 False。"""
    if not hwnd or _user32 is None:
        return False
    try:
        ok = _user32.SetWindowPos(
            wintypes.HWND(int(hwnd)),
            _HWND_TOPMOST,
            0,
            0,
            0,
            0,
            _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER,
        )
        return bool(ok)
    except Exception as exc:  # 窗口刚销毁 / handle 失效：下一轮再来
        log.debug("SetWindowPos 失败：%s", exc)
        return False


def keep_widget_above(widget) -> bool:
    """同上，参数换成 Qt 窗口。窗口没创建（还没 `show()`）就跳过。"""
    try:
        return keep_above(int(widget.winId()))
    except Exception as exc:
        log.debug("取 winId 失败：%s", exc)
        return False
