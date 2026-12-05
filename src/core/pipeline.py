"""导入流水线：拖入的 .pptx -> deck.json + 渲染图 + 讲解稿。

所有耗时步骤都通过 progress(stage, done, total) 回报，UI 在后台线程里跑它。
"""
from __future__ import annotations

import shutil
from pathlib import Path

from infra import cache, config, log, paths
from core import deck_parser, script_generator, slide_renderer

log = log.get("pipeline")


class ImportError_(RuntimeError):
    pass


def _existing_deck_ids() -> set[str]:
    if not paths.decks_dir().exists():
        return set()
    return {p.name for p in paths.decks_dir().iterdir() if p.is_dir()}


def import_deck(
    source: Path | str,
    settings: dict,
    progress=None,
    force_script: bool = False,
    renderer_backend: str | None = None,
) -> tuple[dict, dict]:
    """返回 (deck, script)。重复导入同一文件会复用已有解析与缓存。"""
    source = Path(source)
    if source.suffix.lower() != ".pptx":
        raise ImportError_(f"只支持 .pptx，当前是 {source.suffix or '未知格式'}")
    if not source.exists():
        raise ImportError_(f"文件不存在：{source}")

    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress:
            progress(stage, done, total)

    report("hash")
    sha = cache.sha256_file(source)

    # 同内容复用：已有 deck.json 直接读，避免重复渲染（方案 §7.4 缓存思想）
    deck_id = None
    for existing in _existing_deck_ids():
        data = cache.read_json(paths.deck_json_path(existing))
        if data and data.get("sha256") == sha:
            deck_id = existing
            report("cached")
            break

    deck_path = None
    if deck_id:
        deck_path = paths.deck_json_path(deck_id)
        deck = cache.read_json(deck_path) or {}
        if not deck.get("slides"):
            deck_id = None

    if not deck_id:
        deck_id = cache.make_deck_id(sha, _existing_deck_ids())

    target_dir = paths.deck_dir(deck_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    target_src = paths.deck_source_path(deck_id)
    if not target_src.exists():
        shutil.copyfile(source, target_src)

    if deck_id and deck_path and deck_path.exists():
        # 老缓存里没有播放能力（§13.63）：补算一次并回写，别让用户为了这个重新导入
        if "playback" not in deck and deck.get("source"):
            try:
                deck["playback"] = deck_parser.playback_info(paths.resolve(deck["source"]))
                cache.write_json(deck_path, deck)
            except Exception as exc:
                log.debug("补算播放能力失败：%s", exc)
        # 命中旧解析结果：只补渲染缺图
        missing = [s for s in deck["slides"] if not s.get("image") or not paths.resolve(s["image"]).exists()]
        if missing:
            backend = slide_renderer.render_deck(
                target_src,
                deck,
                progress=lambda d, t: report("render", d, t),
                backend=renderer_backend,
                notify=lambda stage: report(stage),
            )
            cache.write_json(deck_path, deck)
    else:
        report("parse")
        deck = deck_parser.parse_pptx(target_src, deck_id, sha)
        deck["source"] = paths.rel(target_src)
        report("parse")

        try:
            backend = slide_renderer.render_deck(
                target_src,
                deck,
                progress=lambda d, t: report("render", d, t),
                backend=renderer_backend,
                notify=lambda stage: report(stage),
            )
        except slide_renderer.RenderError as exc:
            # 缺渲染器：允许先看文字，但要明确报错，不静默降级
            deck["renderer"] = "none"
            deck["render_error"] = str(exc)
            log.error("渲染失败：%s", exc)
        cache.write_json(paths.deck_json_path(deck_id), deck)

    report("script")
    from infra.llm import LLMClient, LLMConfig

    client = LLMClient(LLMConfig.from_settings(settings))
    script = script_generator.generate(
        deck,
        settings,
        client=client,
        force=force_script,
        progress=lambda d, t: report("script", d, t),
        # 检索比写讲稿慢（2–5 秒），不报一句话用户会以为卡住了
        notify=lambda stage: report(stage),
    )

    _remember_deck(deck)
    report("done", len(deck["slides"]), len(deck["slides"]))
    return deck, script


def _remember_deck(deck: dict) -> None:
    """settings.decks 只存 id + 标题，不存绝对路径（方案 §13.3）。"""
    from datetime import datetime

    def mutate(settings: dict) -> None:
        decks = [d for d in settings.get("decks", []) if d.get("id") != deck["id"]]
        decks.insert(
            0,
            {
                "id": deck["id"],
                "title": deck.get("title", ""),
                "last_opened": datetime.now().astimezone().isoformat(timespec="seconds"),
            },
        )
        settings["decks"] = decks[:50]

    config.update_settings(mutate)


def load_deck(deck_id: str) -> tuple[dict | None, dict | None]:
    deck = cache.read_json(paths.deck_json_path(deck_id))
    script = cache.read_json(cache.script_path(deck_id))
    return deck, script
