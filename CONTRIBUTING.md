# 贡献说明（Contributing）

感谢愿意帮忙。这个项目是「一个人自用为主」的小工具，所以优先级是**能跑、可维护**，
而不是功能数量。提交之前请先看一眼下面的约定。

---

## 1. 开发环境

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-voice.txt     # 只有动语音相关代码时才需要
```

- Python 3.11+，Windows 10/11。
- 需要本机装 **Microsoft PowerPoint**（`tests/test_pipeline.py` 会真的调 COM；
  没装时该文件里的用例会自动跳过）。

## 2. 跑测试

```bash
# Windows 上建议把临时目录放到达盘，别让 C 盘被 pytest 堆满
python -m pytest tests/ -q --basetemp=D:/tmp/pytest

# 纯逻辑、不需要 Office / 图形界面
python -m pytest tests/test_layout_solver.py tests/test_script_validator.py \
                 tests/test_presenter_engine.py tests/test_persona.py -q
```

跑 `tests/test_pipeline.py` 之前先关掉所有 PowerPoint 进程，否则 COM 可能卡住：

```powershell
Stop-Process -Name POWERPNT -Force -ErrorAction SilentlyContinue
```

**提交前请保证 `pytest` 全绿**（或明确说明哪条因为环境跑不了）。

## 3. 代码约定

- 目录边界不要打破：
  - `src/core/` **纯逻辑，不 import Qt**（能脱网单测）
  - `src/infra/` 除 `stt`/`tts` 外的模块尽量不碰 Qt
  - 所有会碰 `QMediaPlayer` 的东西放 `src/ui/`
- **路径一律走 `src/infra/paths.py`**，不要在别处自己拼 `Path(__file__).parent`；
  内部存的是**相对数据根**的路径，绝不写绝对路径（否则换机就炸）。
- 注释里出现 `§xx` 的，指向作者本地设计文档的章节号，作为背景说明保留即可，不影响运行。
- 中文注释、中文日志是这个项目的习惯，不用改成英文。

## 4. 不要提交这些东西

| 禁止入库 | 原因 |
|---|---|
| `data/`、`logs/`、`config/settings.json`、`config/machine.json` | 含你的课件、缓存、密钥、屏幕信息 |
| `dist/`、`build/`、`*.spec`、`*.zip` | 产物，体积大且可重建 |
| `anime/`、`assets/pet/*.png`、`models/` | **第三方版权素材**，许可见 `THIRD_PARTY_NOTICES.md` |
| 任何真实 PPT / 截图里的公司数据 | 隐私 |

`.gitignore` 已经覆盖了以上内容，`git status` 里如果出现它们，说明 ignore 规则漏了，请补规则而不是 `-f` 强推。

## 5. 提交与 PR

- 一个提交只做一件事，提交信息写清楚**改了什么、为什么**（中文可以）。
- 大改之前先开 issue 说场景，避免白做。
- PR 里请说明：怎么验证的（跑了哪些测试、手动点了什么）。
- 涉及素材（换形象、加动作）的 PR，请**只提交代码与配置**，素材走外部引用。

## 6. 许可

- 你提交的代码按本仓库的 **MIT** 许可授权。
- 不要把第三方素材（尤其是 CC BY-NC-SA 的宠物形象）提交进仓库；
  如果确实需要，请在 PR 里附上来源与授权说明，并同步更新 `THIRD_PARTY_NOTICES.md`。

## 7. 报告问题

请附上：

1. 复现步骤；
2. `logs/app.log` 里相关片段（**注意先删掉路径里的用户名**）；
3. 系统版本、Python 版本、是否装了 PowerPoint；
4. 是否开了语音 / 人设。
