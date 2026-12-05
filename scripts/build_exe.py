"""打包成 exe（PyInstaller onedir）。

    python scripts/build_exe.py

为什么用 onedir 不用 onefile：onefile 会把资源解压到临时目录，
数据根跟着跑到 %TEMP%，退出即失（方案 §13.9 明确列过这个坑）。
onedir 的数据根就是 exe 所在目录，整个文件夹拷走即可便携。

产物：
    dist/DeskPet/DeskPet.exe
    dist/DeskPet/assets/pet/...      ← 形象素材放在 exe 旁边（数据根）
    dist/DeskPet/使用说明.txt
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist" / "DeskPet"

README_TEXT = """桌宠 PPT 讲解助手
=================

1. 双击 DeskPet.exe 启动，桌宠会出现在主屏右下角（托盘也有图标）。
2. 把 .pptx 拖到桌宠身上，等气泡报完进度。
   喂完不会自己弹窗，桌宠会提示「N 页准备好了」。
3. 双击桌宠开始讲，讲解直接全屏打开。
   空格暂停/继续，→ 下一段，← 上一段，R 重讲，A 自动播放，
   F11 全屏，Esc 退出讲解。单击画面 / 滚轮 = 翻页（键盘 → 仍是「下一段」）。
   片子有动画/视频时，会自动改用 PowerPoint 放映（动画和视频都能放）；
   这时空格和方向键归 PowerPoint，暂停讲解请用托盘菜单。
   单击桌宠只是逗它（Q 弹 + 台词）。

语音（默认开）：
   托盘右键 →「语音朗读」控制念不念稿；
   按住 Ctrl+Alt+D 说话，松开识别，识别结果按「指令 / 提问」自动分流——
   说「下一页 / 上一页 / 翻一页」它会翻真片子；说别的就当提问回答。
   识别模型已放在 data\\models\\faster-whisper-small（464MB），不联网也能用。

辅助演讲：把 .pptx 拖到桌宠身上后，选「辅助演讲」＝ 你讲、它补位。
   想限时说「只有五分钟」，它会按进度提醒；问知识点会给拓展讲解。

换一台电脑用（整包拷走）：
   1. 整个 DeskPet 文件夹一起拷，别只拷 exe（运行库、素材、模型都在旁边）。
   2. 目标机要装 Microsoft PowerPoint（WPS 不行）：新 PPT 的页面渲染、
      动画/视频播放都靠它。已经导入过的课件不装也能静态讲。
   3. 放到可写目录（如 D:\\DeskPet），别放 C:\\Program Files（写不了日志和缓存）。
   4. 拷过去后删掉 config\\machine.json（里面记的是原来那台机器的屏幕尺寸）。
   5. 生成新讲稿 / 语音合成要联网；只念已有讲稿 + 语音识别可以离线。
   6. 放映时桌宠会压在 PowerPoint 上面；快捷键 Ctrl+Alt+D 若被别的软件占用，
      可在 config\\settings.json 的 voice.ptt_key 改。

常见问题：
- 没看到桌宠：删掉 config\\machine.json 再启动（坐标跑到屏幕外了）。
- 导入新 PPT 报「缺渲染器」：那台机器没装 PowerPoint。
- 想换形象：替换 assets\\pet\\pet.png（透明底 PNG）。
- 想让它换个性格：托盘图标右键 →「人设…」，填名字/性格/爱好，保存即生效；
  改完会问要不要按新人设重写当前 PPT 的讲稿（约 7 秒）。
- 想让讲稿更聪明：这个包**没带密钥**（打包时清空了）。在 config\\settings.json 的
  llm 段填自己的 api_key，或设环境变量 DESKPET_LLM_KEY；不填也能讲，只是照读原文。
- 想看日志：logs\\app.log。
"""


def write_readme(dist: Path) -> None:
    (dist / "使用说明.txt").write_text(README_TEXT, encoding="utf-8")


def strip_api_key(dist: Path) -> bool:
    """把产物里所有 `config/settings*.json` 的 `llm.api_key` 清空，**只改 dist，不动源码**。

    为什么必须清：`config/settings.json` 会被整包拷给别人（换电脑、发同事）。
    带着 key 发出去 = 把自己的额度送人，而且事后没法追回（对方已经拿到了）。

    为什么是 `settings*.json` 而不是只改 `settings.json`：换人设、改配置时程序会留
    `settings.pre_whale.json` 这类备份，里面**同样有完整的 key**（第一次打包就漏了
    这一个，grep 才翻出来）。只要前缀是 `settings` 就一起清。

    清空后程序照常启动：`llm.py` 的 `is_ready()` 返回 False → 讲稿退回本地
    「照读」规则，不报错。要用的话，对方在 `config/settings.json` 填自己的 key，
    或设环境变量 `DESKPET_LLM_KEY`（环境变量优先级更高，不会被配置覆盖）。

    返回 True 表示确实清掉了至少一个非空的 key（打印用）。
    """
    import json

    cfg_dir = dist / "config"
    if not cfg_dir.is_dir():
        return False
    cleaned = False
    for path in sorted(cfg_dir.glob("settings*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print(f"提示：{path.name} 读不出来，跳过（打包后请手动检查）")
            continue
        llm = data.get("llm")
        if not isinstance(llm, dict):
            continue
        if not str(llm.get("api_key") or "").strip():
            continue
        llm["api_key"] = ""
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if path.name != "settings.json":
            print(f"已清空 {path.name} 里的 api_key（历史备份也带 key）")
        cleaned = True
    return cleaned


def make_icon() -> Path | None:
    """用现成形象生成 exe 图标，省得再画一个。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    src = ROOT / "assets" / "pet" / "pet.png"
    if not src.exists():
        return None
    icon = ROOT / "assets" / "icon.ico"
    img = Image.open(src).convert("RGBA")
    img.thumbnail((256, 256), Image.LANCZOS)
    canvas = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    canvas.paste(img, ((256 - img.width) // 2, (256 - img.height) // 2), img)
    canvas.save(icon, "ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return icon


def main() -> int:
    if shutil.which("pyinstaller") is None:
        try:
            subprocess.run([sys.executable, "-m", "PyInstaller", "--version"], check=True, capture_output=True)
        except Exception:
            print("没装 PyInstaller：pip install pyinstaller")
            return 1

    icon = make_icon()
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",           # 不要控制台；日志写 logs/app.log
        "--name",
        "DeskPet",
        "--paths",
        str(ROOT / "src"),      # 让 PyInstaller 静态分析找得到 ui/core/engine/infra
        "--collect-data",
        "pptx",                 # python-pptx 自带模板
        "--collect-submodules",
        "comtypes",             # COM 动态生成的模块
        "--hidden-import",
        "pythoncom",
        "--hidden-import",
        "win32com",
    ]
    if icon:
        cmd += ["--icon", str(icon)]

    # ---------------------------------------------------------------- 语音（V1）
    # edge_tts 是延迟 import（没装走 SAPI 兜底），PyInstaller 静态分析扫不到。
    # 不收集的话，打出来的包明明能出声，但永远是机械音。
    try:
        import edge_tts  # noqa: F401

        cmd += ["--collect-submodules", "edge_tts"]
    except Exception:
        print("提示：没装 edge-tts，这个包只能用系统 SAPI 的机械音色")

    # ---------------------------------------------------------------- 语音识别（STT）
    # faster_whisper 是在 infra/stt.py 的函数内部延迟 import 的（为了没装这个包时
    # 模块也能加载），PyInstaller 静态扫不到 → 打出来的包里「按住说话」直接 ImportError。
    # 顺着它把二进制依赖一起收：ctranslate2（推理引擎 DLL）、onnxruntime（VAD）、
    # tokenizers、av、huggingface_hub；numpy 也是延迟 import，必须显式加。
    for pkg in ("faster_whisper", "ctranslate2", "onnxruntime", "tokenizers", "av",
                "huggingface_hub"):
        try:
            __import__(pkg)
        except Exception:
            print(f"提示：没装 {pkg}，这个包只能按住说话 → 报错（先 pip install -r requirements-voice.txt）")
            continue
        cmd += ["--collect-all", pkg]     # collect-all 会带上 assets/（silero_vad_v6.onnx 在这）
    cmd += ["--hidden-import", "numpy"]

    # QtMultimedia 插件：PyInstaller 对 PySide6 的 multimedia 插件经常漏打
    # （pyinstaller#7352），症状是启动后「could not load multimedia backend」，
    # 语音整体不可用。这里按实际安装路径显式加。
    try:
        import PySide6

        mm = Path(PySide6.__file__).parent / "plugins" / "multimedia"
        if mm.is_dir():
            cmd += ["--add-data", f"{mm}{os.pathsep}PySide6/plugins/multimedia"]
    except Exception:
        pass

    cmd.append(str(ROOT / "main.py"))

    print("打包中…（首次约 1–3 分钟）")
    result = subprocess.run(cmd, cwd=str(ROOT))
    if result.returncode != 0:
        print("打包失败，看上面的日志")
        return result.returncode

    # 数据根在 exe 旁边：素材必须一起带过去，否则启动就是占位团子
    src_assets = ROOT / "assets"
    if src_assets.exists() and DIST.exists():
        shutil.copytree(src_assets, DIST / "assets", dirs_exist_ok=True)

    # 动画帧是可选的：缺了 PetWindow 会自动退回 assets/pet/pet.png
    src_anim = ROOT / "anime" / "frames"
    if src_anim.exists() and DIST.exists():
        shutil.copytree(src_anim, DIST / "anime" / "frames", dirs_exist_ok=True)

    # 配置：settings.json 里有 LLM 的 base_url/model 和音色，不带过去的话新包
    # 第一次启动是空的，得重新填一遍才讲得动。machine.json **不拷**——那是窗口坐标，
    # 换台机器可能跑到屏幕外（使用说明里也写了删它）。
    # **api_key 例外：拷完立刻清空**，这个包是打算发给别人的，不能带自己的额度。
    src_settings = ROOT / "config" / "settings.json"
    if src_settings.exists() and DIST.exists():
        (DIST / "config").mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_settings, DIST / "config" / "settings.json")
        if strip_api_key(DIST):
            print("已清空 config/settings.json 里的 llm.api_key（换机/发人前必做）")
        print("已带上 config/settings.json（LLM 地址与音色配置，不含密钥）")

    # 识别模型：464MB，默认跟着走 —— 否则第一次按 Ctrl+Alt+D 得先下 464MB，
    # 断网就直接没声音识别。想瘦身就加 --no-model，运行时用 hf-mirror 现下。
    if "--no-model" not in sys.argv:
        model = ROOT / "data" / "models" / "faster-whisper-small"
        if model.exists() and DIST.exists():
            dst = DIST / "data" / "models" / "faster-whisper-small"
            print("拷贝识别模型（464MB，约 10–30 秒）…")
            shutil.copytree(model, dst, dirs_exist_ok=True)
        else:
            print("提示：没找到 data/models/faster-whisper-small，首次按住说话会从 hf-mirror 现下")

    # 课件与缓存：不拷的话包里 `settings.decks` 有 6 条记录、`data/decks` 却是空的
    # → 托盘里的课件点了「载入失败」，缓存里的渲染图和讲稿也全废（换电脑等于要重新导入）。
    # 这两份都是相对路径（deck.json 的 source / slides[].image 都相对数据根），可以整体搬。
    for name in ("decks", "cache"):
        src_dir = ROOT / "data" / name
        if src_dir.exists() and DIST.exists():
            dst_dir = DIST / "data" / name
            shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
            size = sum(f.stat().st_size for f in src_dir.rglob("*") if f.is_file()) / 1024 / 1024
            print(f"已带上 data/{name}（{size:.0f} MB：课件 / 渲染图 / 讲稿 / 语音缓存）")

    # 机器本地配置绝不进包：里面记的是**本机**屏幕尺寸与 machine_id（§13.66）。
    # 拷到别的电脑上，尺寸对不上会让桌宠落到屏幕外/尺寸怪异。
    stale_machine = DIST / "config" / "machine.json"
    if stale_machine.exists():
        stale_machine.unlink()
        print("已删掉 config/machine.json（机器本地配置，不进包）")

    write_readme(DIST)

    if DIST.exists():
        # 版本戳：换包后能一眼看出这是哪个提交打的，省得「到底跑的是新的还是旧的」
        try:
            commit = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT),
                capture_output=True, text=True,
            ).stdout.strip() or "unknown"
        except Exception:
            commit = "unknown"
        (DIST / "版本.txt").write_text(
            f"构建时间：{datetime.now():%Y-%m-%d %H:%M}\nGit 提交：{commit}\n",
            encoding="utf-8",
        )

    print(f"\n完成：{DIST / 'DeskPet.exe'}")
    print("把整个 DeskPet 文件夹拷走即可便携使用。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
