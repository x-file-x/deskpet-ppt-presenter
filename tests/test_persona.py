"""人设（`core/persona.py`）的纯逻辑测试。

守三条线，任何一条破了都别改测试去迁就代码：

1. **关掉人设时逐字节不变**：prompt 必须和旧版一模一样，否则老用户平白掉一次缓存；
2. **改人设必须改变缓存键**：不然就是「改了人设，讲稿一字不变」（§6 坑 #13 同源）；
3. **配置写坏不能把单击互动弄哑**：台词永远有兜底。
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from core import persona, script_generator
from infra import cache, config


def _settings(**persona_fields) -> dict:
    settings = copy.deepcopy(config.DEFAULT_SETTINGS)
    settings["persona"].update(persona_fields)
    return settings


# ------------------------------------------------------------------ 默认 / 关闭
def test_default_persona_is_off_and_silent():
    p = persona.Persona.from_settings(config.DEFAULT_SETTINGS)
    assert p.enable is False
    assert p.prompt_block() == ""
    assert p.fingerprint() == ""


def test_disabled_persona_keeps_prompt_byte_identical():
    """老用户红线：没开人设时 system_prompt 必须一模一样。"""
    p = persona.Persona.from_settings(_settings(enable=False, name="小蓝", traits=["温柔"]))
    assert p.prompt_block() == ""
    for insight in (0, 1, 2):
        assert script_generator.system_prompt(insight, p) == script_generator.system_prompt(insight)


def test_enable_without_content_is_same_as_disabled():
    """勾了开关、一个字没填 → 等于没开，不许往 prompt 里塞空段。"""
    p = persona.Persona.from_settings(_settings(enable=True))
    assert p.prompt_block() == ""
    assert p.fingerprint() == ""
    assert script_generator.system_prompt(1, p) == script_generator.system_prompt(1)
    assert p.click_lines(True) == persona.DEFAULT_LINES, "没内容时台词也不该偷偷换"


# ------------------------------------------------------------------ prompt 段
def test_persona_fields_land_in_prompt():
    p = persona.Persona.from_settings(
        _settings(
            enable=True,
            name="小蓝",
            user_title="老板",
            traits=["温柔", "有点迷糊"],
            hobbies="喝茶、看云",
            verbal_tics="句尾偶尔带「呀」",
            taboo="不用网络流行语",
            persona_text="陪人加班的小家伙。",
        )
    )
    block = p.prompt_block()
    for piece in ("小蓝", "老板", "温柔", "有点迷糊", "喝茶", "呀", "网络流行语", "陪人加班", "【人设】"):
        assert piece in block
    assert script_generator.system_prompt(1, p).startswith(block)


def test_prompt_has_anti_fabrication_guard():
    """人设不许被当成内容：这句删了模型就会编「我上次去…」，validator 查不出来。"""
    block = persona.Persona.from_settings(_settings(enable=True, hobbies="旅行")).prompt_block()
    assert "不是 PPT 的内容" in block
    assert "不许" in block and "编造" in block
    assert "fact 段" in block


def test_empty_fields_do_not_emit_dangling_labels():
    block = persona.Persona.from_settings(_settings(enable=True, name="小蓝")).prompt_block()
    for label in ("性格：", "爱好：", "说话习惯：", "忌讳：", "补充设定："):
        assert label not in block
    assert "None" not in block


# ------------------------------------------------------------------ 缓存键
def test_fingerprint_changes_with_persona():
    a = persona.Persona.from_settings(_settings(enable=True, name="小蓝"))
    b = persona.Persona.from_settings(_settings(enable=True, name="小绿"))
    c = persona.Persona.from_settings(_settings(enable=True, name="小蓝"))
    assert a.fingerprint() and a.fingerprint() != b.fingerprint()
    assert a.fingerprint() == c.fingerprint()


def test_click_lines_do_not_change_fingerprint():
    """改几句台词不该让讲解稿重新烧一遍 token。"""
    a = persona.Persona.from_settings(_settings(enable=True, name="小蓝"))
    b = persona.Persona.from_settings(_settings(enable=True, name="小蓝", lines=["嘿嘿"]))
    assert a.fingerprint() == b.fingerprint()


def test_cache_key_follows_persona():
    base = cache.script_cache_key("sha", 1, "m", extra="")
    p = persona.Persona.from_settings(_settings(enable=True, name="小蓝"))
    assert cache.script_cache_key("sha", 1, "m", extra=p.fingerprint()) != base
    # 关掉人设 → 指纹空 → 键与旧版一致（老稿继续命中）
    off = persona.Persona.from_settings(_settings(enable=False))
    assert cache.script_cache_key("sha", 1, "m", extra=off.fingerprint()) == base


class _StubClient:
    """够 generate() 用就行：它只读 available 和 config.model。"""

    available = True
    config = SimpleNamespace(model="stub-model")


def test_generate_actually_keys_on_persona(data_root, parsed_deck, monkeypatch):
    def fake_llm(deck, client, settings, progress=None, profile=None, web=None):
        return {"deck_id": deck["id"], "engine": "llm", "model": "stub", "slides": []}, []

    monkeypatch.setattr(script_generator, "llm_script", fake_llm)
    plain = script_generator.generate(parsed_deck, _settings(), client=_StubClient())
    styled = script_generator.generate(
        parsed_deck, _settings(enable=True, name="小蓝", traits=["温柔"]), client=_StubClient()
    )
    assert styled["cache_key"] != plain["cache_key"], "改了人设还命中旧稿 = 白改"


# ------------------------------------------------------------------ 台词池
def test_click_lines_default_when_disabled():
    p = persona.Persona.from_settings(_settings())
    assert p.click_lines(True) == persona.DEFAULT_LINES
    assert p.click_lines(False) == persona.DEFAULT_LINES_NO_DECK


def test_every_persona_pack_teaches_double_click():
    """每套台词都得留一条把「双击开讲」说出来，否则入口藏起来用户找不到。"""
    for trait in persona.TRAIT_PRESETS:
        p = persona.Persona.from_settings(_settings(enable=True, traits=[trait]))
        deck_lines = p.click_lines(True)
        no_deck = p.click_lines(False)
        assert any("双击" in line for line in deck_lines), trait
        assert any("双击" in line or "拖" in line for line in no_deck), trait


def test_trait_pack_matches_by_substring():
    """「有点迷糊」也要能命中「迷糊」这套台词。"""
    p = persona.Persona.from_settings(_settings(enable=True, traits=["有点迷糊"]))
    assert "欸？你刚才说什么…" in p.click_lines(True)


def test_custom_lines_override_pack_and_fill_placeholders():
    p = persona.Persona.from_settings(
        _settings(enable=True, name="小蓝", user_title="老板", lines=["嗨 {user}，我是 {name}"])
    )
    assert p.click_lines(True) == ("嗨 老板，我是 小蓝",)
    # 没喂 PPT 时也用同一套自定义台词，不偷偷换回预设
    assert p.click_lines(False) == ("嗨 老板，我是 小蓝",)


def test_click_lines_never_empty():
    p = persona.Persona.from_settings(_settings(enable=True, name="小蓝", lines=["", "   "]))
    assert p.click_lines(True)
    assert p.click_lines(False)


# ------------------------------------------------------------------ 容错
@pytest.mark.parametrize(
    "raw",
    [
        None,
        "就直接写成一段话",
        123,
        [],
        {"enable": "是", "traits": 42, "lines": 42, "name": None},
        {"enable": True, "traits": ["温柔", "温柔", 3], "lines": {"a": 1}},
    ],
)
def test_broken_persona_config_does_not_crash(raw):
    p = persona.Persona.from_settings({"persona": raw})
    assert isinstance(p.prompt_block(), str)
    assert p.click_lines(True)


def test_traits_accept_string_and_split_commas():
    p = persona.Persona.from_settings(_settings(enable=True, traits="温柔，有点迷糊/毒舌"))
    assert p.traits == ("温柔", "有点迷糊", "毒舌")


def test_text_and_lines_are_capped():
    p = persona.Persona.from_settings(
        _settings(enable=True, persona_text="字" * 5000, lines=[f"第{i}句" for i in range(100)])
    )
    assert len(p.persona_text) == persona.MAX_TEXT
    assert len(p.lines) == persona.MAX_LINES
