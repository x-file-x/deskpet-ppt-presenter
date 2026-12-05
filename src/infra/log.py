"""日志：统一写到 <数据根>/logs/app.log。"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from infra import paths

_configured = False


def setup(level: int = logging.INFO) -> logging.Logger:
    global _configured
    root = logging.getLogger("deskpet")
    if _configured:
        return root

    root.setLevel(level)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    try:
        paths.logs_dir().mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            paths.logs_dir() / "app.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass  # 只读目录时不阻断启动，控制台仍可见

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    _configured = True
    return root


def get(name: str) -> logging.Logger:
    return setup().getChild(name)
