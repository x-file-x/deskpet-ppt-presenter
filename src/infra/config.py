"""配置读写：settings.json（可迁移）/ machine.json（跟机器走）。

刻意不用 QSettings —— 它默认写注册表，便携版换机必丢（方案 §13.9）。
"""
from __future__ import annotations

import copy
import json
import os
import platform
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from infra import log, paths

log = log.get("config")

SCHEMA_VERSION = 2

# ---------------------------------------------------------------- 默认值
DEFAULT_SETTINGS: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "ui": {
        "bubble": {
            "max_chars": 60,
            "font_scale": 1.0,
            "opacity": 0.95,
            # 气泡边框颜色。三种段落类型共用同一个边框，颜色只在这里改
            # （托盘 →「气泡…」）。改气泡底色/竖条请改 ui/bubble_window.py。
            "border_color": "#A0B4C8",
        },
        # 240 -> 285：素材画布在 2026-11-04 加高了 104（大幅动作的头顶/爱心被裁掉了），
        # 输出 392 -> 465 高；窗口按同比例放高，角色在屏幕上才和以前一样大（§13.34）
        "pet": {"height_px": 285, "idle_animation": "float"},
    },
    "speech": {
        "rate_chars_per_sec": 12,   # 打字机速度；4.5 太慢，实测 12 字/秒比较跟得上
        "auto_advance": True,       # 默认自动播放（自动翻段/翻页）
        "auto_advance_delay_ms": 900,
    },
    # 语音朗读（TTS）。默认关：关着时一行代码都不执行，行为与加语音前完全一致。
    # 这是**新增段**，靠 _deep_merge 补默认值，不升 schema_version —— 升了旧 exe
    # 会因为「配置来自更新版本」拒绝启动（和 persona 段同一个理由）。
    "voice": {
        "enabled": False,          # 讲稿朗读总开关
        # 晓伊 + 升 15Hz = 女童声（实测中位 F0 326Hz；晓晓是 250Hz）。
        # 换音色/音高一定要同时改 pitch：缓存键含它，改了不会读到旧音频
        "voice_id": "zh-CN-XiaoyiNeural",
        "rate": "+8%",             # edge 的语速，正数更快
        "pitch": "+15Hz",          # edge 的音高；0 = 原声。女童区约 +10~+20Hz
        "volume": 1.0,
        "precache": True,          # 导入完成后后台把讲稿全合成一遍
        "stt_enabled": True,       # 按住快捷键说话提问
        "stt_model": "small",      # base 快一半但错字多（实测见 §13.48）
        # PTT 快捷键：格式「修饰键+主键」，如 ctrl+alt+d / ctrl+shift+f9 / f9。
        # **不要用 space**：PPT 放映是下一页、舞台窗口是暂停讲解、输入法切全半角，
        # 组合里的 space 还会透传给前台窗口（§13.49）
        "ptt_key": "ctrl+alt+d",
        # 识别热词（§13.61）：英文专有名词/人名/术语容易被听成中文音译
        # （「Neuro-sama」→「牛肉丧满」）。这里填的会并进 whisper 的偏置通道。
        # 示例：["Neuro-sama", "Kurzgesagt", "DiffSinger"]
        "hotwords": [],
        # 自动把**当前页**上的英文词也当热词（页面上写着 Neuro-sama 就喂给它）。
        # 关掉的话只认上面那份手写词表。
        "dynamic_hotwords": True,
    },
    "playback": {
        # 片子里有动画/视频时，开讲交给 PowerPoint 自己放（§13.63）。
        # 关掉就永远用我们的静态舞台——动画和视频会被压成最后一帧 / 直接不放。
        "prefer_powerpoint": True,
    },
    "playback": {
        # 片子里有动画/视频时，开讲交给 PowerPoint 自己放（§13.63）。
        # 关掉就永远用我们的静态舞台——动画和视频会被压成最后一帧 / 直接不放。
        "prefer_powerpoint": True,
    },
    "llm": {
        "provider": "none",
        "model": "",
        "base_url": "",
        "api_key": "",
        "temperature": 0.3,
        # 单批输出上限。思考型模型的 reasoning 也算在里面，给小了正文会是空字符串
        "max_tokens": 3000,
        # True/False 才会下发 enable_thinking；null = 不发（OpenAI 等不认这个字段）
        "enable_thinking": None,
        # 只在「背景检索」那一次调用里打开，讲稿生成不用它（省钱，也不会让检索与否
        # 变成服务端说了算）。要开启这个功能还得把 script.extra_max 设成 >0。
        "enable_search": False,
    },
    # 辅助演讲：用户自己讲，桌宠负责限时提醒、随问随答、讲完补充。
    # 和 `speech`/`voice` 一样是**新增段**，靠 _deep_merge 补默认值，不升 schema_version。
    "assist": {
        "ask_mode_on_import": True,   # 导入完弹「AI 自主演讲 / 辅助演讲」
        "last_mode": "auto",          # 勾了「以后别问」之后沿用的模式
        "default_budget_min": 0,      # 模式框里限时的默认值（0 = 不限）
    },
    "script": {
        "prompt_version": 1,
        "max_segments_per_slide": 4,
        "min_chars": 20,
        "max_chars": 60,
        "insight_max": 1,   # 每页最多几句"我的判断"；0 = 只讲事实
        # 每页最多几段"延伸科普"。0 = 关闭，此时提示词与旧版逐字节一致（老稿继续命中）。
        "extra_max": 0,
        # 讲稿批次并发数。写稿是纯 IO 等待，3 并发 30 页 15s（串行 36s）；撞限流就调回 1。
        "batch_workers": 3,
    },
    # 人设：默认关闭。enable=False 时 prompt 与台词与旧版逐字节一致（见 core/persona.py）。
    # 注意这里是**新增段**，靠 _deep_merge 补默认值，不升 schema_version ——
    # 升了旧 exe 会因为「配置来自更新版本」拒绝启动，回退包就废了。
    "persona": {
        "enable": False,
        "name": "",
        "user_title": "老板",
        "traits": [],          # 性格，如 ["温柔", "有点迷糊"]
        "hobbies": "",
        "verbal_tics": "",     # 说话习惯 / 口头禅
        "taboo": "",
        "persona_text": "",    # 自由人设词
        "lines": [],           # 自定义单击台词，一行一句；留空按性格用预设包
    },
    "decks": [],
}

DEFAULT_MACHINE: dict[str, Any] = {
    "machine_id": "",
    "display": {},
    "pet_position": None,
    "render_backend": "unknown",
    "sticky_note": "",
}


def _deep_merge(base: dict, override: dict) -> dict:
    """override 覆盖 base，缺失键用默认值补齐（新增配置项老文件也能跑）。"""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _atomic_write_json(path: Path, data: dict) -> None:
    """写临时文件再 replace —— U 盘热拔不会留半个坏文件（方案 §13.9）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError) as exc:
        log.error("读取 %s 失败：%s，改用默认配置", path.name, exc)
        if path.exists():
            backup = paths.config_backup_dir() / f"{path.stem}.broken.{int(datetime.now().timestamp())}.json"
            try:
                backup.parent.mkdir(parents=True, exist_ok=True)
                backup.write_bytes(path.read_bytes())
                log.warning("已备份损坏文件到 %s", backup)
            except OSError:
                pass
        return {}


def _migrate(data: dict) -> dict:
    """前向迁移，只写「从旧版本升上来」的动作，不写回退。"""
    version = int(data.get("schema_version", SCHEMA_VERSION))
    if version > SCHEMA_VERSION:
        raise ValueError(
            f"配置来自更新版本的程序（schema_version={version} > {SCHEMA_VERSION}），拒绝启动以免覆盖"
        )

    if version < 2:
        # v2：打字机默认提速 + 默认自动播放。只在用户没改过旧默认值时才动。
        speech = data.setdefault("speech", {})
        try:
            if float(speech.get("rate_chars_per_sec", 4.5)) == 4.5:
                speech["rate_chars_per_sec"] = 12
        except (TypeError, ValueError):
            speech["rate_chars_per_sec"] = 12
        if speech.get("auto_advance") is False:
            speech["auto_advance"] = True

    # 音色补丁（**不升 schema_version**）：老配置里没有 `pitch`，音色还是成年女声「晓晓」。
    # 只在用户**没自己写过 pitch** 时动 —— 写过了说明他调过，尊重原样。
    # 见 docs/项目交接.md §13.56
    voice = data.get("voice")
    if isinstance(voice, dict) and "pitch" not in voice:
        voice["pitch"] = DEFAULT_SETTINGS["voice"]["pitch"]
        if str(voice.get("voice_id") or "") in ("", "zh-CN-XiaoxiaoNeural"):
            voice["voice_id"] = DEFAULT_SETTINGS["voice"]["voice_id"]

    data["schema_version"] = SCHEMA_VERSION
    return data


# ---------------------------------------------------------------- settings
def load_settings() -> dict:
    raw = _read_json(paths.settings_path())
    raw = _migrate(raw)
    return _deep_merge(DEFAULT_SETTINGS, raw)


def ensure_current() -> dict:
    """读配置；如果磁盘上还是旧版本，顺手把迁移结果落盘（避免每次启动重复迁移）。"""
    settings = load_settings()
    raw = _read_json(paths.settings_path())
    if int(raw.get("schema_version", 0)) < SCHEMA_VERSION:
        save_settings(settings)
    return settings


def save_settings(settings: dict) -> None:
    _atomic_write_json(paths.settings_path(), settings)
    log.info("配置已保存：%s", paths.settings_path())


def update_settings(mutator) -> dict:
    """读-改-写一步到位。"""
    settings = load_settings()
    mutator(settings)
    save_settings(settings)
    return settings


# ---------------------------------------------------------------- machine
def _detect_display() -> dict:
    """尽力探测显示器信息；拿不到就留空，不阻塞启动。"""
    info: dict[str, Any] = {"platform": platform.platform()}
    try:
        from PySide6.QtGui import QGuiApplication

        app = QGuiApplication.instance()
        if app is not None:
            screens = app.screens()
            info["screens"] = len(screens)
            if screens:
                primary = app.primaryScreen()
                geo = primary.geometry()
                info["primary"] = {
                    "w": geo.width(),
                    "h": geo.height(),
                    "dpr": primary.devicePixelRatio(),
                }
            union = screens[0].geometry() if screens else None
            for s in screens[1:]:
                union = union.united(s.geometry())
            if union:
                info["virtual_bounds"] = {
                    "x": union.x(),
                    "y": union.y(),
                    "w": union.width(),
                    "h": union.height(),
                }
    except Exception as exc:  # Qt 还没起来或无人值守环境
        log.debug("显示器探测失败：%s", exc)
    return info


def load_machine() -> dict:
    """没有就建一份。永远不参与迁移。"""
    machine = _read_json(paths.machine_path())
    changed = False
    for key, value in DEFAULT_MACHINE.items():
        if key not in machine:
            machine[key] = copy.deepcopy(value)
            changed = True
    if not machine.get("machine_id"):
        machine["machine_id"] = str(uuid.uuid4())
        changed = True
    if changed:
        _atomic_write_json(paths.machine_path(), machine)
    return machine


def save_machine(machine: dict) -> None:
    _atomic_write_json(paths.machine_path(), machine)


def refresh_display_info() -> dict:
    machine = load_machine()
    machine["display"] = _detect_display()
    save_machine(machine)
    return machine
