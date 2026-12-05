"""LLM 接入自检：确认 key / 地址 / 模型能通，并看一段真实生成的讲解词。

    python scripts/check_llm.py
    python scripts/check_llm.py --base-url https://api.deepseek.com/v1 --model deepseek-chat --key sk-xxx

不传参数就读 config/settings.json（或环境变量 DESKPET_LLM_*）。
临时参数只对本次生效，不会写回配置。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from core import script_generator, script_validator  # noqa: E402
from infra import config  # noqa: E402
from infra.llm import LLMClient, LLMConfig, LLMError  # noqa: E402

DEMO_DECK = {
    "id": "d_demo",
    "title": "Q3 经营复盘",
    "slides": [
        {
            "index": 1,
            "notes": "先说结论：营收涨了，转化率掉了 0.6 个点。",
            "shapes": [
                {"id": "s1_01", "type": "text", "text": "Q3 经营复盘", "level": 0, "font_pt": 40},
                {"id": "s1_02", "type": "text", "text": "营收 1.2 亿，环比 +8%", "level": 0, "font_pt": 20},
                {"id": "s1_03", "type": "text", "text": "转化率 2.1%，环比 -0.6pt", "level": 0, "font_pt": 20},
            ],
        }
    ],
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", help="例如 https://api.deepseek.com/v1")
    ap.add_argument("--model", help="例如 deepseek-chat")
    ap.add_argument("--key", help="API Key（临时用，不写回配置）")
    ap.add_argument("--timeout", type=int, default=60)
    args = ap.parse_args()

    settings = config.load_settings()
    cfg = LLMConfig.from_settings(settings)
    if args.base_url:
        cfg.base_url = args.base_url.rstrip("/")
    if args.model:
        cfg.model = args.model
    if args.key:
        cfg.api_key = args.key
    cfg.timeout = args.timeout

    print("== 配置 ==")
    print(f"  base_url : {cfg.base_url or '（空）'}")
    print(f"  model    : {cfg.model or '（空）'}")
    print(f"  api_key  : {'已填（' + cfg.api_key[:4] + '…' + cfg.api_key[-4:] + '）' if cfg.api_key else '（空）'}")
    print(f"  insight  : 每页最多 {settings['script'].get('insight_max', 1)} 段见解")

    client = LLMClient(cfg)
    if not client.available:
        print("\n未配置完整（base_url / model / api_key 任一为空），无法自检。")
        print("改 config/settings.json 的 llm 段，或用 --base-url --model --key 临时试。")
        return 2

    prompt = script_generator.system_prompt(int(settings["script"].get("insight_max", 1)))
    user = (
        f"全片标题：{DEMO_DECK['title']}\n大纲：\n1. Q3 经营复盘\n\n"
        + script_generator._slide_block(DEMO_DECK["slides"][0])
    )

    print("\n== 请求中 ==")
    start = time.time()
    try:
        raw = client.chat(prompt, user)
    except LLMError as exc:
        print(f"  失败：{exc}")
        print("\n常见原因：地址少了 /v1、模型名不存在、key 无额度、公司网络拦截。")
        return 1
    elapsed = time.time() - start
    print(f"  成功，耗时 {elapsed:.1f}s，返回 {len(raw)} 字符")

    print("\n== 原始返回 ==")
    print(raw.strip()[:800])

    try:
        data = script_generator._extract_json(raw)
        cleaned, issues = script_validator.validate_script(
            DEMO_DECK,
            data,
            rate=float(settings["speech"]["rate_chars_per_sec"]),
            min_chars=int(settings["script"]["min_chars"]),
            max_chars=int(settings["script"]["max_chars"]),
        )
    except Exception as exc:
        print(f"\nJSON 解析失败：{exc}")
        print("模型没按 JSON 输出时，正式流程会自动重试 2 次，仍失败则降级为本地照读。")
        return 1

    print("\n== 校验后的讲解稿 ==")
    for slide in cleaned["slides"]:
        for seg in slide["segments"]:
            flag = "见解" if seg.get("kind") == "insight" else "事实"
            print(f"  [{flag}] {seg['text']}  （锚点 {seg['anchor'] or '无'}）")
    if issues:
        print("\n  提示：" + "；".join(issues[:5]))
    print("\n自检通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
