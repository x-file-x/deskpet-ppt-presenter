"""桌宠 PPT 讲解助手 · 启动入口。

    python main.py                 正常启动
    python main.py --render-worker ...   内部使用：PowerPoint 导出子进程

依赖见 requirements.txt；数据根 = 本文件所在目录（便携，方案 §13.2）。
打包成 exe 后，`sys.executable` 就是 exe 本身，所以子进程用 `--render-worker` 复用同一个程序。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 开发态用文件位置；打包后 __file__ 在 _MEIPASS 里，数据根必须是 exe 所在目录
if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
else:
    ROOT = Path(__file__).resolve().parent
    if str(ROOT / "src") not in sys.path:
        sys.path.insert(0, str(ROOT / "src"))

WORKER_FLAG = "--render-worker"


def main() -> int:
    if WORKER_FLAG in sys.argv:
        # 渲染子进程：把除标记以外的参数原样交给 worker
        from core.render_worker import main as worker_main

        return worker_main([a for a in sys.argv[1:] if a != WORKER_FLAG])

    from ui.app import run

    return run()


if __name__ == "__main__":
    sys.exit(main())
