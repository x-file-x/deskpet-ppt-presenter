"""ScriptGenerator：讲解稿生成（方案 §7）。

两条路：
- **LLM 路**：分批喂本页形状文本 + 备注，强制 JSON 输出，失败重试后逐页降级。
  支持「事实 + 见解」两类段落：见解只允许基于本页内容做判断/建议，仍不许编数字。
- **本地路**：没有 API key 时用「照读原句」规则生成，保证断网也能跑通

本地路刻意只搬运原文、不加事实，避免编造（方案 §11 高风险项）。
"""
from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from infra import cache, log
from infra.llm import LLMClient, LLMError
from core import persona as persona_mod
from core import script_validator
from core import web_context

log = log.get("script")

PROMPT_VERSION = 2
LOCAL_VERSION = 2  # 本地规则生成逻辑的版本，改了就必须进缓存键
BATCH_SIZE = 4
# 并发批次数。写讲稿是纯 IO 等待（单批实测 4.5 秒里 99% 是在等模型），
# 串行 8 批要 36 秒，3 并发约 13 秒。再多会撞服务端限流，得不偿失。
BATCH_WORKERS = 3

# 抽数字用来查「这段是不是编了个本页没有的数」。
# 只认阿拉伯数字本体，不认单位：`18%` 与 `18 个点` 都归到 `18`，宁松不误伤。
_NUM = re.compile(r"\d+(?:\.\d+)?")


def system_prompt(
    insight_max: int = 1,
    profile: "persona_mod.Persona | None" = None,
    extra_max: int = 0,
    web: "web_context.WebContext | None" = None,
) -> str:
    """按配置调见解密度：0 = 只讲事实，1~2 = 每页最多几句判断。

    人设段挂在最前面；没启用（`profile` 为空或没填内容）时**原样返回**，
    输出必须与不接人设时逐字节一致 —— 否则老用户会平白掉一次缓存。

    `extra_max=0` 且没有检索资料时，输出与升级前**逐字节相同**：
    新功能全部走「加参数才生效」的路子，不碰默认路径。
    """
    if insight_max <= 0:
        base = SYSTEM_PROMPT.replace("其中 insight 不超过 2 段", "不要输出 insight 段")
    else:
        base = SYSTEM_PROMPT.replace("其中 insight 不超过 2 段", f"其中 insight 不超过 {int(insight_max)} 段")
    if extra_max > 0:
        base = _add_extra(base, extra_max, has_web=bool(web and web.usable))
    block = profile.prompt_block() if profile is not None else ""
    out = f"{block}\n\n{base}" if block else base
    if web is not None and web.usable:
        out = f"{out}\n\n{web.block()}"
    return out


def _add_extra(base: str, extra_max: int, has_web: bool) -> str:
    """把 extra 段规则插进 prompt。只动两处字符串，不重写整个模板。"""
    base = base.replace("每页 1-4 段", f"每页 1-{4 + int(extra_max)} 段")
    base = base.replace("段落分两类：", "段落分三类：")
    if has_web:
        rule = (
            "另外增加一类 extra 段（延伸科普），排在 fact / insight 之后：\n"
            "- extra：只解释概念、口径、背景、行业惯例或常见误区，帮听众听懂这一页在讲什么。\n"
            "  ① 不许新增与本页同类的经营数字；引用下面资料里的数字必须原样照抄，不许改写或换算；\n"
            "  ② 开头用「顺便说一句」「这里多说一句」这类口语标记；\n"
            "  ③ 段末必须写「（网上查的，截至今天）」，因为这一段用了检索资料；\n"
            "  ④ 资料里如果有两处说法互相矛盾，就写「说法不一」，不要挑一个当成结论；\n"
            "  ⑤ 讲不出真正有用的背景就不要写，宁缺毋滥。"
        )
    else:
        rule = (
            "另外增加一类 extra 段（延伸科普），排在 fact / insight 之后：\n"
            "- extra：只解释概念、口径、背景或常见误区，帮听众听懂这一页在讲什么。\n"
            "  ① 这一段**没有任何联网资料**，所以不许出现任何具体数值（百分比、金额、数量）；\n"
            "  ② 开头用「顺便说一句」「这里多说一句」这类口语标记；\n"
            "  ③ 段末**不许写「网上查的」**，因为确实没查；\n"
            "  ④ 讲不出真正有用的背景就不要写，宁缺毋滥。"
        )
    return base.replace("硬性要求：", f"{rule}\n\n硬性要求：")



SYSTEM_PROMPT = """你是一名给老板做汇报的口语化 PPT 讲解员，既要讲清楚事实，也要给出自己的判断。

段落分两类：
- fact：复述本页写了什么，只允许使用本页文字与备注，不许补外部事实、不许编造数字。
- insight：你对这一页的判断、提醒或建议。必须从本页内容推得出来，可以带倾向性
  （比如"这个下滑更可能是素材老化，不是渠道问题"），但不许出现本页没有的新数字或新事实。

硬性要求：
1. fact 段不编造；insight 段不引入本页没有的数据、公司名、人名。
2. 每段 20-60 字，口语化，像当面说话；禁止"综上所述""旨在""本页展示了"这类书面语。
3. insight 段开头用"我的判断是""我担心的是""这里值得注意"这类口语标记，让听众知道这是观点。
4. 每页 1-4 段，其中 insight 不超过 2 段；信息不足就只出 1 段。
5. 每段必须给 anchor（本页形状 id），没有明确指向对象时填 null。
6. 只输出 JSON，不要解释、不要 Markdown 代码块。

输出格式：
{"slides":[{"index":3,"segments":[{"text":"...","anchor":"s3_07","kind":"fact"}]}]}"""

_LOCAL_PREFIX = ["这一页讲的是", "这里说的是", "接着看这块", "这块补充了"]


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _truncate(text: str, limit: int) -> str:
    text = _clean(text)
    if len(text) <= limit:
        return text
    cut = max(text.rfind("，", 0, limit), text.rfind("。", 0, limit))
    if cut < 12:
        cut = limit
    return text[:cut].rstrip("，。、；")


def _outline(deck: dict, limit: int = 20) -> str:
    lines = []
    for slide in deck["slides"][:limit]:
        title = ""
        best = 0.0
        for shape in slide["shapes"]:
            if shape["type"] == "text" and (shape.get("font_pt") or 0) > best:
                best = shape.get("font_pt") or 0
                title = shape["text"].split("\n")[0]
        lines.append(f"{slide['index']}. {title[:40]}")
    return "\n".join(lines)


def _slide_block(slide: dict, max_shapes: int = 14) -> str:
    rows = []
    for shape in slide["shapes"]:
        if shape["type"] not in ("text", "table") or not shape["text"].strip():
            continue
        text = _clean(shape["text"])[:220]
        rows.append(f'  [{shape["id"]}] (L{shape["level"]}) {text}')
        if len(rows) >= max_shapes:
            break
    notes = _clean(slide.get("notes", ""))[:300]
    return (
        f"第 {slide['index']} 页\n"
        f"备注：{notes or '（无）'}\n"
        f"文字块：\n" + ("\n".join(rows) if rows else "  （无文字）")
    )


def _extract_json(raw: str) -> dict:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.MULTILINE).strip()
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("响应中找不到 JSON")
    return json.loads(raw[start : end + 1])


# ------------------------------------------------------------------ 本地路
def local_script(deck: dict, settings: dict) -> dict:
    """照读式生成：不加事实，只把原文说出口。"""
    max_seg = int(settings["script"]["max_segments_per_slide"])
    max_chars = int(settings["script"]["max_chars"])

    slides = []
    for slide in deck["slides"]:
        shapes = [s for s in slide["shapes"] if s["type"] in ("text", "table") and s["text"].strip()]
        shapes.sort(key=lambda s: (s["bbox_pt"]["y"], s["bbox_pt"]["x"]))
        segments = []

        notes = _clean(slide.get("notes", ""))
        if notes:
            # 备注是整页旁白，指哪都算瞎指：留 null，宠物原地讲
            for part in script_validator.split_long_text(notes, max_chars)[:max_seg]:
                segments.append({"text": part, "anchor": None, "kind": "fact"})

        for i, shape in enumerate(shapes):
            if len(segments) >= max_seg:
                break
            body = _truncate(shape["text"], max_chars - len(_LOCAL_PREFIX[0]))
            if len(body) < 4:
                continue
            prefix = _LOCAL_PREFIX[min(len(segments), len(_LOCAL_PREFIX) - 1)]
            segments.append({"text": f"{prefix}{body}", "anchor": shape["id"], "kind": "fact"})

        for i, seg in enumerate(segments, start=1):
            seg["id"] = f"{slide['index']}-{i}"

        slides.append({"index": slide["index"], "segments": segments})

    return {
        "deck_id": deck["id"],
        "engine": "local",
        "model": "rule-based",
        "prompt_version": PROMPT_VERSION,
        "slides": slides,
    }


# ------------------------------------------------------------------ 数字审计
def _page_text(slide: dict | None) -> str:
    if not slide:
        return ""
    parts = [slide.get("notes") or ""]
    for shape in slide.get("shapes", []):
        parts.append(shape.get("text") or "")
    return "\n".join(parts)


def audit_extra_numbers(deck: dict, slides: list[dict], web: "web_context.WebContext | None") -> list[str]:
    """延伸段里出现的数字，必须在本页文字或检索资料里出现过。

    `fact` 段本来就不许编数字，靠 prompt 约束就够了；`extra` 段是唯一允许
    「说本页之外的事」的地方，所以要单独盯 —— 它最容易顺手编一个百分比出来。
    """
    issues: list[str] = []
    by_index = {s.get("index"): s for s in deck.get("slides", [])}
    web_nums = set(_NUM.findall(web.text)) if web and web.usable else set()

    for slide in slides:
        index = int(slide.get("index", 0))
        allowed = set(_NUM.findall(_page_text(by_index.get(index)))) | web_nums
        for seg in slide.get("segments", []):
            if seg.get("kind") != "extra":
                continue
            bad = sorted(set(_NUM.findall(seg.get("text", ""))) - allowed)
            if bad:
                seg["warn"] = True
                seg["suspect_numbers"] = bad
                issues.append(
                    f"第 {index} 页的延伸段出现了本页和资料里都没有的数字：{'、'.join(bad)}，已标黄"
                )
    return issues


# ------------------------------------------------------------------ LLM 路
def _batch_prompt(deck: dict, batch: list[dict]) -> str:
    return (
        f"全片标题：{deck['title']}\n大纲：\n{_outline(deck)}\n\n"
        f"请为下面 {len(batch)} 页写讲解词：\n\n"
        + "\n\n".join(_slide_block(s) for s in batch)
    )


def _run_batch(
    deck: dict, batch: list[dict], client: LLMClient, sys_p: str, settings: dict
) -> tuple[list[dict], list[str]]:
    """跑一批（最多重试 3 次）。纯函数式，可以被多个线程同时调用。"""
    issues: list[str] = []
    user_prompt = _batch_prompt(deck, batch)
    data = None
    for attempt in range(3):
        try:
            raw = client.chat(sys_p, user_prompt)
            data = _extract_json(raw)
            break
        except (LLMError, ValueError, json.JSONDecodeError) as exc:
            issues.append(f"第 {batch[0]['index']} 页起批次第 {attempt + 1} 次生成失败：{exc}")
            log.warning("LLM 批次失败（第 %s 次）：%s", attempt + 1, exc)
            if attempt < 2:
                time.sleep(1 if attempt == 0 else 3)

    if not data:
        # 整批降级为本地规则，UI 标黄
        fallback = local_script({"id": deck["id"], "slides": batch}, settings)
        for slide in fallback["slides"]:
            slide["degraded"] = True
        issues.append(f"第 {batch[0]['index']} 页起的批次已降级为本地照读")
        return fallback["slides"], issues
    return data.get("slides", []), issues


def llm_script(
    deck: dict,
    client: LLMClient,
    settings: dict,
    progress=None,
    profile: "persona_mod.Persona | None" = None,
    web: "web_context.WebContext | None" = None,
) -> tuple[dict, list[str]]:
    issues: list[str] = []
    total = len(deck["slides"])
    insight_max = int(settings["script"].get("insight_max", 1))
    extra_max = int(settings["script"].get("extra_max", 0) or 0)
    sys_p = system_prompt(insight_max, profile, extra_max, web)

    batches = [deck["slides"][i : i + BATCH_SIZE] for i in range(0, total, BATCH_SIZE)]
    workers = max(1, int(settings["script"].get("batch_workers", BATCH_WORKERS) or 1))

    if workers == 1 or len(batches) <= 1:
        # 串行：保留原来的逐批顺序与 issues 顺序（默认值也是 3，但配成 1 要完全可回退）
        slides: list[dict] = []
        done = 0
        for batch in batches:
            part, more = _run_batch(deck, batch, client, sys_p, settings)
            slides.extend(part)
            issues.extend(more)
            done += len(batch)
            if progress:
                progress(min(done, total), total)
    else:
        # 结果按批次下标回收再拼回去，不能按完成顺序拼 —— 否则讲稿页序会乱
        parts: dict[int, list[dict]] = {}
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="script") as pool:
            futures = {
                pool.submit(_run_batch, deck, batch, client, sys_p, settings): i
                for i, batch in enumerate(batches)
            }
            finished = 0
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    part, more = future.result()
                except Exception as exc:  # noqa: BLE001
                    # 兜底：连 _run_batch 都炸了（不该发生），这一批降级
                    batch = batches[idx]
                    part = local_script({"id": deck["id"], "slides": batch}, settings)["slides"]
                    for slide in part:
                        slide["degraded"] = True
                    more = [f"第 {batch[0]['index']} 页起的批次异常：{exc}"]
                parts[idx] = part
                issues.extend(more)
                finished += len(batches[idx])
                if progress:
                    progress(min(finished, total), total)
        slides = [s for i in sorted(parts) for s in parts[i]]

    issues.extend(audit_extra_numbers(deck, slides, web))

    script = {
        "deck_id": deck["id"],
        "engine": "llm",
        "model": client.config.model,
        "prompt_version": PROMPT_VERSION,
        "slides": slides,
    }
    return script, issues


# ------------------------------------------------------------------ 入口
def generate(
    deck: dict,
    settings: dict,
    client: LLMClient | None = None,
    force: bool = False,
    progress=None,
    notify=None,
    web: "web_context.WebContext | None" = None,
) -> dict:
    """生成并落盘。命中缓存直接返回（键含 sha + prompt_version + model + 人设指纹）。

    `notify` 用于把「正在联网查资料」这类阶段回报给 UI；`web` 允许外部先查好传进来。
    """
    prompt_version = int(settings["script"].get("prompt_version", PROMPT_VERSION))
    profile = persona_mod.Persona.from_settings(settings)
    use_llm = bool(client and client.available)
    model = client.config.model if use_llm else f"local-v{LOCAL_VERSION}"
    extra_max = int(settings["script"].get("extra_max", 0) or 0)
    search_on = bool(use_llm and settings.get("llm", {}).get("enable_search") and extra_max > 0)

    # extra 放人设指纹：没启用人设时是空串，缓存键与旧版完全一致（老稿继续命中）；
    # 一旦启用/改动人设，键就变 —— 否则会出现「改了人设，讲稿一字不变」（§6 坑 #13 同源）。
    #
    # 新功能只「加开关位」：extra_max=0 且没开搜索时，下面两个条件都不成立，
    # 拼出来的 extra 与人设指纹完全相同，老缓存照旧命中。
    bits = [profile.fingerprint()]
    if extra_max > 0:
        bits.append(f"x{extra_max}")
    if search_on:
        bits.append("s1")
    key = cache.script_cache_key(
        deck.get("sha256", ""), prompt_version, model, extra="|".join(b for b in bits if b)
    )
    path = cache.script_path(deck["id"])

    if not force:
        cached = cache.read_json(path)
        if cached and cached.get("cache_key") == key:
            log.info("命中讲解稿缓存：%s", path)
            return cached

    issues: list[str] = []
    if client and client.available:
        # 检索放在「确定要重新生成」之后：缓存命中就一次都不查，不白花钱。
        if search_on and web is None:
            if notify:
                notify("web")
            web = web_context.fetch(deck, client)
        raw_script, issues = llm_script(deck, client, settings, progress, profile=profile, web=web)
    else:
        raw_script = local_script(deck, settings)
        issues.append("未配置 LLM，使用本地照读讲解")
        if progress:
            progress(len(deck["slides"]), len(deck["slides"]))

    cleaned, v_issues = script_validator.validate_script(
        deck,
        raw_script,
        rate=float(settings["speech"]["rate_chars_per_sec"]),
        min_chars=int(settings["script"]["min_chars"]),
        max_chars=int(settings["script"]["max_chars"]),
    )
    cleaned["cache_key"] = key
    cleaned["issues"] = issues + v_issues
    cleaned["generated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    cleaned["web"] = (
        {"searched": web.searched, "chars": len(web.text), "at": web.fetched_at, "error": web.error}
        if web is not None
        else {}
    )
    cache.write_json(path, cleaned)
    return cleaned
