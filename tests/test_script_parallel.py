"""讲稿批次并发生成（§13.44）的测试。

守护三条线：
1. **并发时页序必须正确**：批次按完成顺序返回，但拼回去必须按 index 升序；
2. **workers=1 与 workers=N 行为等价**：默认配 3，但配成 1 要完全可回退；
3. **不丢页**：30 页进、30 页出，每页都有 segments。
"""
from __future__ import annotations

import json
import re
import threading
import time
from types import SimpleNamespace

from core import script_generator


class _FakeClient:
    """模拟 LLM：从 user_prompt 里抽页号，回一段讲解词。

    `time.sleep` 模拟网络往返，让并发收益能被测出来。
    """

    available = True
    config = SimpleNamespace(model="fake")

    def __init__(self, latency: float = 0.3):
        self.latency = latency
        self._calls = 0
        self._lock = threading.Lock()

    @property
    def calls(self) -> int:
        with self._lock:
            return self._calls

    def chat(self, sys: str, user: str, max_tokens=None) -> str:
        with self._lock:
            self._calls += 1
        time.sleep(self.latency)
        # user_prompt 里每页以「第 N 页\n备注」开头；把这一批的页号都抽出来
        nums = re.findall(r"第 (\d+) 页\n", user)
        slides = [
            {
                "index": int(n),
                "segments": [
                    {"text": f"第{n}页的讲解词，说点事实。", "anchor": None, "kind": "fact"}
                ],
            }
            for n in nums
        ]
        return json.dumps({"slides": slides}, ensure_ascii=False)


def _settings(workers: int) -> dict:
    s = __import__("copy").deepcopy(__import__("infra.config", fromlist=["DEFAULT_SETTINGS"]).DEFAULT_SETTINGS)
    s["script"]["batch_workers"] = workers
    return s


def _make_deck(n_pages: int) -> dict:
    return {
        "id": "d_test",
        "title": "测试用片",
        "slides": [
            {
                "index": i,
                "shapes": [{"id": f"s{i}_1", "type": "text", "text": f"第{i}页内容", "level": 0}],
                "notes": "",
            }
            for i in range(1, n_pages + 1)
        ],
    }


def test_parallel_keeps_page_order(data_root):
    """并发 3 跑 30 页：结果必须按 index 升序，不能按完成顺序乱排。"""
    deck = _make_deck(30)
    client = _FakeClient(latency=0.2)
    script, issues = script_generator.llm_script(deck, client, _settings(3))
    idxs = [s["index"] for s in script["slides"]]
    assert idxs == sorted(idxs), "页序乱了"
    assert idxs == list(range(1, 31))


def test_serial_keeps_page_order(data_root):
    """workers=1 也要页序正确（默认值是 3，配成 1 是回退路径）。"""
    deck = _make_deck(12)
    client = _FakeClient(latency=0.05)
    script, _ = script_generator.llm_script(deck, client, _settings(1))
    idxs = [s["index"] for s in script["slides"]]
    assert idxs == list(range(1, 13))


def test_parallel_faster_than_serial(data_root):
    """并发 3 跑 12 页（3 批）应该比串行快一半以上。"""
    deck = _make_deck(12)

    serial = _FakeClient(latency=0.25)
    t0 = time.time()
    script_generator.llm_script(deck, serial, _settings(1))
    serial_t = time.time() - t0

    parallel = _FakeClient(latency=0.25)
    t0 = time.time()
    script_generator.llm_script(deck, parallel, _settings(3))
    parallel_t = time.time() - t0

    # 串行 3 批 × 0.25 = 0.75s；并发 3 批同时跑 = 0.25s。留一倍余量
    assert parallel_t < serial_t * 0.6, f"并发没省时间：串行 {serial_t:.2f}s / 并发 {parallel_t:.2f}s"


def test_no_pages_lost(data_root):
    """30 页进去要 30 页出来，每页都要有 segments。"""
    deck = _make_deck(30)
    client = _FakeClient(latency=0.1)
    script, _ = script_generator.llm_script(deck, client, _settings(3))
    assert len(script["slides"]) == 30
    for sl in script["slides"]:
        assert len(sl["segments"]) >= 1


def test_single_batch_uses_serial_path(data_root):
    """只有 1 批时不走 ThreadPoolExecutor，避免无谓的线程开销。"""
    deck = _make_deck(4)  # BATCH_SIZE=4，正好 1 批
    client = _FakeClient(latency=0.05)
    script, _ = script_generator.llm_script(deck, client, _settings(3))
    assert len(script["slides"]) == 4
    assert client.calls == 1
