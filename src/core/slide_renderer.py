"""SlideRenderer：把每页渲染成 PNG（方案 §2.2）。

后端按本机环境自动选：
- 有 PowerPoint -> COM 逐页导出，**在独立子进程里跑**（见 core/render_worker.py）
- 有 LibreOffice -> headless 转 PDF 再用 PyMuPDF 切图（本机未装 LO，此路径未实测）
- 都没有 -> 明确报「缺渲染器」，**不**静默降级成自绘

为什么 PowerPoint 要起子进程：主进程持有 COM 引用后，解释器退出会卡在
Release/Quit 上（表现为「pytest 全过但进程不退出」「应用关不掉」）。子进程隔离后
超时可以直接 kill，主进程不残留任何 COM 状态。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from infra import log, paths

log = log.get("renderer")

BACKEND_PPT = "powerpoint-com"
BACKEND_LO = "libreoffice"
BACKEND_NONE = "none"

_PPT_CANDIDATES = (
    r"C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE",
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\POWERPNT.EXE",
    r"C:\Program Files\Microsoft Office\Office16\POWERPNT.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office16\POWERPNT.EXE",
    # 2013 / 2010 的 MSI 安装（换电脑最常见的「装了 Office 却认不出」）
    r"C:\Program Files\Microsoft Office\Office15\POWERPNT.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office15\POWERPNT.EXE",
    r"C:\Program Files\Microsoft Office\Office14\POWERPNT.EXE",
    r"C:\Program Files (x86)\Microsoft Office\Office14\POWERPNT.EXE",
)

# 注册表里的 PowerPoint（装在非标准目录、或 32 位 Office 在 64 位系统上）
_PPT_REG_EXE = (
    r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\POWERPNT.EXE",
    r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\POWERPNT.EXE",
)
_PPT_REG_APP = (
    r"SOFTWARE\Classes\PowerPoint.Application\CurVer",
    r"SOFTWARE\WOW6432Node\Classes\PowerPoint.Application\CurVer",
)


class RenderError(RuntimeError):
    pass


def _ppt_from_registry() -> bool:
    """查注册表判断有没有 PowerPoint（不看安装路径）。

    换机踩过：Office 2013 装在 `Office15`，写死的候选路径全落空 →
    明明有 PowerPoint 却报「缺渲染器」。注册表里 App Paths / CurVer 有就说明能用。
    """
    try:
        import winreg
    except ImportError:
        return False
    hives = (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER)
    for sub in _PPT_REG_EXE:
        for hive in hives:
            try:
                with winreg.OpenKey(hive, sub) as key:
                    path, _ = winreg.QueryValueEx(key, "")
                if path and Path(str(path).strip('"')).exists():
                    return True
            except OSError:
                continue
    for sub in _PPT_REG_APP:
        for hive in hives:
            try:
                with winreg.OpenKey(hive, sub):
                    return True
            except OSError:
                continue
    return False


def find_soffice() -> str | None:
    for name in ("soffice.exe", "soffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def has_powerpoint() -> bool:
    if any(Path(p).exists() for p in _PPT_CANDIDATES):
        return True
    return _ppt_from_registry()


def detect_backend() -> str:
    if has_powerpoint():
        return BACKEND_PPT
    if find_soffice():
        return BACKEND_LO
    return BACKEND_NONE


def render_deck(
    source: Path,
    deck: dict,
    out_dir: Path | None = None,
    width: int = 1920,
    progress=None,
    backend: str | None = None,
    notify=None,
) -> str:
    """渲染全片，回填 deck["slides"][i]["image"] / ["image_px"]，返回所用后端。

    progress(done, total) 用于 UI 进度；图片路径统一转成相对数据根。
    notify(stage) 报阶段名（`render_open` = 还在启动 PowerPoint / 打开文件），
    大文件前十几秒没这一句的话，UI 会停在「渲染第 0 页」上像卡死。
    """
    backend = backend or detect_backend()
    deck_id = deck["id"]
    out_dir = out_dir or paths.deck_cache_dir(deck_id) / "slides"
    out_dir.mkdir(parents=True, exist_ok=True)

    size_pt = deck["slide_size_pt"]
    height = max(1, int(round(width * size_pt["h"] / size_pt["w"])))

    if backend == BACKEND_PPT:
        _render_powerpoint(Path(source), deck, out_dir, width, height, progress, notify)
    elif backend == BACKEND_LO:
        _render_libreoffice(Path(source), deck, out_dir, width, height, progress)
    else:
        raise RenderError("没找到 PowerPoint 或 LibreOffice，无法渲染幻灯片。请安装其中之一后重试。")

    deck["renderer"] = backend
    if out_dir.is_relative_to(paths.data_root()):
        base = out_dir.relative_to(paths.data_root()).as_posix()
        for slide in deck["slides"]:
            if slide["image"]:
                slide["image"] = f"{base}/{Path(slide['image']).name}"
    return backend


# ------------------------------------------------------------------ PowerPoint
# 卡死判定：不是看总时长（30 页 PPT 正常也要 20 秒），而是看「多久没有新进展」。
# 启动阶段给得宽（大文件打开本来慢），导出阶段每页实测 0.3 秒，90 秒没动静就是死了。
STALL_OPEN_SEC = 120.0
STALL_EXPORT_SEC = 90.0


def _render_powerpoint(
    source: Path, deck: dict, out_dir: Path, width: int, height: int, progress, notify=None
) -> None:
    """起子进程导出。结果文件轮询进度，进程退出后读最终结果。"""
    total = len(deck["slides"])
    result_path = out_dir / "_render_result.json"
    try:
        result_path.unlink(missing_ok=True)
    except OSError:
        pass

    frozen = getattr(sys, "frozen", False)
    if frozen:
        # 打包成 exe 后，子进程就是自己 + --render-worker
        cmd = [sys.executable, "--render-worker"]
    else:
        cmd = [sys.executable, "-m", "core.render_worker"]

    cmd += [
        "--source", str(source.resolve()),
        "--out", str(out_dir.resolve()),
        "--count", str(total),
        "--width", str(width),
        "--height", str(height),
        "--result", str(result_path.resolve()),
    ]

    env = dict(os.environ)
    if not frozen:
        env["PYTHONPATH"] = str(paths.project_root() / "src")
    env["PYTHONIOENCODING"] = "utf-8"

    if notify:
        notify("render_open")

    # 起子进程前先清掉残留实例：PowerPoint 是单实例应用，CreateObject 会复用
    # 已有实例，而上一次被 kill 留下的自动化实例不会再响应 COM，新任务连上去
    # 就永远卡在 Open/Export。worker 内部还会再扫一次兜底，但主进程这里做能
    # 留出 1.5 秒让 COM 注册表释放干净，避免「刚 kill 完立刻 CreateObject 又卡住」
    from core.render_worker import kill_orphan_powerpoint

    kill_orphan_powerpoint()
    time.sleep(1.5)

    proc = subprocess.Popen(
        cmd,
        cwd=str(paths.project_root()),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )

    started = time.time()
    last_progress = started
    last_done = 0
    last_phase = ""
    payload: dict = {}
    deadline = started + max(180, total * 10)
    while True:
        try:
            proc.wait(timeout=0.3)
            break
        except subprocess.TimeoutExpired:
            pass

        data = _read_result(result_path)
        if data:
            payload = data
            done = int(data.get("done", 0))
            phase = str(data.get("phase") or "")
            if done > last_done or phase != last_phase:
                last_done = max(last_done, done)
                last_phase = phase
                last_progress = time.time()
                if progress and done > 0:
                    progress(done, total)

        # 无进展判定：比总时长靠谱得多 —— 卡死时 done 永远不动
        stall = time.time() - last_progress
        limit = STALL_EXPORT_SEC if last_phase == "exporting" else STALL_OPEN_SEC
        if stall > limit:
            proc.kill()
            where = "打开文件" if last_phase != "exporting" else "导出"
            raise RenderError(
                f"PowerPoint {where}阶段卡住 {int(stall)} 秒没有任何进展，已终止渲染进程"
                f"（可能是上一次的 PowerPoint 残留实例未清理，请关掉所有 PowerPoint 后重试）"
            )

        if time.time() > deadline:
            proc.kill()
            raise RenderError(f"PowerPoint 导出超时（{int(time.time() - started)}s），已终止渲染进程")

    data = _read_result(result_path) or payload
    images = {item["index"]: item for item in data.get("images", [])}
    if not images:
        detail = data.get("error") or f"worker 退出码 {proc.returncode}"
        raise RenderError(f"PowerPoint 导出失败：{detail}")

    errors = data.get("errors") or []
    for slide in deck["slides"]:
        item = images.get(slide["index"])
        if item:
            slide["image"] = item["path"]
            slide["image_px"] = {"w": item["w"], "h": item["h"]}
    if errors:
        deck["render_errors"] = errors
        log.warning("渲染失败页：%s", "、".join(errors))


def _read_result(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


# ------------------------------------------------------------------ LibreOffice
def _render_libreoffice(source: Path, deck: dict, out_dir: Path, width: int, height: int, progress) -> None:
    soffice = find_soffice()
    if not soffice:
        raise RenderError("没有找到 LibreOffice")
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:
        raise RenderError("LibreOffice 渲染路径需要 PyMuPDF（pip install pymupdf）") from exc

    with tempfile.TemporaryDirectory() as tmp:
        cmd = [
            soffice,
            "--headless",
            "--norestore",
            "--convert-to",
            "pdf",
            "--outdir",
            tmp,
            str(source.resolve()),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=300)
        pdf_path = Path(tmp) / (source.stem + ".pdf")
        if proc.returncode != 0 or not pdf_path.exists():
            raise RenderError(f"LibreOffice 转 PDF 失败：{proc.stderr.decode('utf-8', 'ignore')[:300]}")

        doc = fitz.open(pdf_path)
        total = len(deck["slides"])
        try:
            for i, slide in enumerate(deck["slides"], start=1):
                target = out_dir / f"slide_{i:03d}.png"
                page = doc.load_page(i - 1)
                zoom = width / page.rect.width
                pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
                pix.save(str(target))
                slide["image"] = str(target)
                slide["image_px"] = {"w": pix.width, "h": pix.height}
                if progress:
                    progress(i, total)
        finally:
            doc.close()
