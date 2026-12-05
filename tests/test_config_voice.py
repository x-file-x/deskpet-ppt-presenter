"""音色配置：默认值 + 老配置的迁移（§13.56）。

这块容易「改了代码但用户那份 settings.json 还是老音色」，所以单独盯两件事：
1. 默认值就是女童声；
2. 磁盘上没有 `pitch` 的老配置，读出来会自动升级成新音色。
"""
from __future__ import annotations

import json

from infra import config, paths


def _write_settings(payload: dict) -> None:
    paths.settings_path().write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def test_default_voice_is_childlike():
    voice = config.DEFAULT_SETTINGS["voice"]
    assert voice["voice_id"].endswith("XiaoyiNeural")
    assert voice["pitch"].startswith("+")
    assert voice["rate"].startswith("+")


def test_old_config_without_pitch_is_upgraded(data_root):
    """老配置：晓晓 + 没有 pitch -> 读出来必须是晓伊 + 升调。"""
    _write_settings(
        {
            "schema_version": 2,
            "voice": {"enabled": True, "voice_id": "zh-CN-XiaoxiaoNeural", "rate": "+8%"},
        }
    )
    voice = config.load_settings()["voice"]
    assert voice["voice_id"] == "zh-CN-XiaoyiNeural"
    assert voice["pitch"] == config.DEFAULT_SETTINGS["voice"]["pitch"]
    assert voice["rate"] == "+8%"  # 用户自己的语速不动


def test_user_who_already_set_pitch_is_left_alone(data_root):
    """写过 pitch 说明自己调过：音色和音高都别动。"""
    _write_settings(
        {
            "schema_version": 2,
            "voice": {
                "enabled": True,
                "voice_id": "zh-CN-XiaoxiaoNeural",
                "rate": "+8%",
                "pitch": "-20Hz",
            },
        }
    )
    voice = config.load_settings()["voice"]
    assert voice["voice_id"] == "zh-CN-XiaoxiaoNeural"
    assert voice["pitch"] == "-20Hz"


def test_missing_voice_section_gets_full_defaults(data_root):
    _write_settings({"schema_version": 2})
    voice = config.load_settings()["voice"]
    assert voice["voice_id"] == config.DEFAULT_SETTINGS["voice"]["voice_id"]
    assert voice["pitch"] == config.DEFAULT_SETTINGS["voice"]["pitch"]
