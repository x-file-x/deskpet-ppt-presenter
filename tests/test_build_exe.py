"""打包脚本里「清空密钥」那一步的测试（§13.67）。

这件事没法靠肉眼保证：`config/settings.json` 今天没 key，明天可能又填上，
下次打包就又把额度打进包里发出去。所以钉一条测试。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.build_exe import strip_api_key


def _write(dist: Path, data: dict) -> Path:
    cfg = dist / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    path = cfg / "settings.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_strip_api_key_clears_only_the_key(tmp_path):
    """清掉 key，其余 LLM 字段（地址/模型）必须原样留着 —— 别人拿到包也要能直接用。"""
    dist = tmp_path / "DeskPet"
    path = _write(dist, {
        "llm": {
            "provider": "openai-compatible",
            "base_url": "https://api.example.com/v1",
            "model": "some-model",
            "api_key": "sk-real-secret",
            "temperature": 0.3,
        },
        "voice": {"enabled": True},
    })

    assert strip_api_key(dist) is True

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["llm"]["api_key"] == ""
    assert data["llm"]["base_url"] == "https://api.example.com/v1"
    assert data["llm"]["model"] == "some-model"
    assert data["llm"]["temperature"] == 0.3
    assert data["voice"]["enabled"] is True
    assert "sk-real-secret" not in path.read_text(encoding="utf-8")


def test_strip_api_key_is_idempotent(tmp_path):
    """已经空的不要重复写盘，也不要报错（打包脚本每次都会调它）。"""
    dist = tmp_path / "DeskPet"
    _write(dist, {"llm": {"base_url": "https://api.example.com/v1", "api_key": ""}})

    assert strip_api_key(dist) is False


def test_strip_api_key_also_cleans_settings_backups(tmp_path):
    """人设备份（settings.pre_whale.json 这类）里同样有完整 key —— 第一次打包漏过它，
    grep 整个包才翻出来（§13.67）。凡是 `settings*.json` 都必须清。"""
    dist = tmp_path / "DeskPet"
    _write(dist, {"llm": {"api_key": "sk-in-main"}})
    backup = dist / "config" / "settings.pre_whale.json"
    backup.write_text(json.dumps({"llm": {"api_key": "sk-in-backup"}}), encoding="utf-8")

    assert strip_api_key(dist) is True

    assert json.loads((dist / "config/settings.json").read_text(encoding="utf-8"))["llm"]["api_key"] == ""
    assert json.loads(backup.read_text(encoding="utf-8"))["llm"]["api_key"] == ""


def test_strip_api_key_without_settings_file(tmp_path):
    """没带配置（--no-config 之类）时只该安静跳过，不能让打包整个失败。"""
    assert strip_api_key(tmp_path / "DeskPet") is False


def test_strip_api_key_without_llm_section(tmp_path):
    dist = tmp_path / "DeskPet"
    _write(dist, {"voice": {"enabled": True}})

    assert strip_api_key(dist) is False


def test_strip_api_key_on_broken_json(tmp_path):
    """配置被人手改坏（多余逗号、中文引号）时不能抛异常，否则打包半途而废。"""
    dist = tmp_path / "DeskPet"
    (dist / "config").mkdir(parents=True)
    (dist / "config" / "settings.json").write_text('{"llm": {"api_key": "sk-x",}}', encoding="utf-8")

    assert strip_api_key(dist) is False


def test_strip_api_key_only_touches_its_argument(tmp_path):
    """只清产物那一份，本机源码配置的 key 必须留着（不然本机自己也讲不动了）。

    `strip_api_key` 按参数定位文件、不读全局 ROOT，这条测试把这点钉住。
    """
    src_cfg = tmp_path / "source" / "config" / "settings.json"
    src_cfg.parent.mkdir(parents=True)
    src_cfg.write_text(json.dumps({"llm": {"api_key": "sk-local-only"}}), encoding="utf-8")

    dist = tmp_path / "Dist"
    (dist / "config").mkdir(parents=True)
    (dist / "config" / "settings.json").write_text(
        json.dumps({"llm": {"api_key": "sk-local-only"}}), encoding="utf-8")

    assert strip_api_key(dist) is True

    assert json.loads(src_cfg.read_text(encoding="utf-8"))["llm"]["api_key"] == "sk-local-only"
    assert json.loads((dist / "config/settings.json").read_text(encoding="utf-8"))["llm"]["api_key"] == ""
