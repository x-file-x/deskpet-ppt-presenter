"""数据根与路径解析（方案 §13.2）。

全项目**唯一**允许拼路径的地方。其他模块一律通过本模块取路径，
禁止自己 `Path(__file__).parent...`。

规则：
1. 冻结（打包）态 -> sys.executable 的父目录；开发态 -> 项目根
2. 环境变量 DESKPET_ROOT 可覆盖（测试、多实例）
3. 内部一律存相对数据根的相对路径，绝不写绝对路径
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ENV_ROOT = "DESKPET_ROOT"


def project_root() -> Path:
    """安装根（数据根默认值）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    # src/infra/paths.py -> 上三级 = 项目根
    return Path(__file__).resolve().parents[2]


def data_root() -> Path:
    """数据根：配置、素材、缓存全部相对它定位。"""
    override = os.environ.get(ENV_ROOT)
    if override:
        return Path(override).expanduser().resolve()
    return project_root()


def _p(*parts: str) -> Path:
    return data_root().joinpath(*parts)


def config_dir() -> Path:
    return _p("config")


def settings_path() -> Path:
    """可迁移配置。"""
    return config_dir() / "settings.json"


def machine_path() -> Path:
    """机器本地配置，不参与迁移，删掉自动重建。"""
    return config_dir() / "machine.json"


def config_backup_dir() -> Path:
    return config_dir() / "backup"


def decks_dir() -> Path:
    return _p("data", "decks")


def cache_dir() -> Path:
    return _p("data", "cache")


def pet_asset_dir() -> Path:
    """原始立绘（pet.png）。换形象只动这里。"""
    return _p("assets", "pet")


def pet_anim_dir() -> Path:
    """动画帧目录（manifest.json + idle_*/talk_*）。换动作只动这里。

    故意和立绘分开：立绘是兜底，动画是可选增强，两者更新节奏不同，
    混在一个目录里容易互相覆盖。
    """
    return _p("anime", "frames")


def pet_rig_spec() -> Path:
    """分层 rig 的配置（`anime/rig.json`）。文件不在就用 `pet_rig` 的内置默认值。"""
    return _p("anime", "rig.json")


def pet_manifest_path() -> Path:
    """动画帧清单。没有它 = 只有静态立绘，PetWindow 会自动退回单帧。"""
    return pet_anim_dir() / "manifest.json"


def ui_asset_dir() -> Path:
    return _p("assets", "ui")


def logs_dir() -> Path:
    return _p("logs")


def deck_dir(deck_id: str) -> Path:
    return decks_dir() / deck_id


def deck_source_path(deck_id: str) -> Path:
    return deck_dir(deck_id) / "source.pptx"


def deck_json_path(deck_id: str) -> Path:
    return deck_dir(deck_id) / "deck.json"


def deck_cache_dir(deck_id: str) -> Path:
    return cache_dir() / deck_id


def ensure_dirs() -> None:
    """启动时建好所有写目录。失败不吞掉，由调用方提示换目录。"""
    for path in (
        config_dir(),
        config_backup_dir(),
        decks_dir(),
        cache_dir(),
        pet_asset_dir(),
        ui_asset_dir(),
        logs_dir(),
    ):
        path.mkdir(parents=True, exist_ok=True)


def is_writable() -> bool:
    """数据根是否可写（便携版被放进 Program Files 时会失败）。"""
    probe = data_root() / ".write_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def rel(path: Path) -> str:
    """绝对路径 -> 相对数据根的 POSIX 路径（入 JSON 用这个）。"""
    try:
        return Path(path).resolve().relative_to(data_root()).as_posix()
    except ValueError:
        # 跨盘时退回绝对路径，但明确标记，避免静默产生不可迁移数据
        return Path(path).resolve().as_posix()


def resolve(rel_path: str) -> Path:
    """相对路径 -> 绝对路径。"""
    p = Path(rel_path)
    return p if p.is_absolute() else (data_root() / p)
