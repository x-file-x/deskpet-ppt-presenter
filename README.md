# 桌宠 PPT 讲解助手

把 `.pptx` 拖到桌面上的小宠物身上，它会解析整份片子、生成讲解词；
开讲时宠物走到当前这一页要讲的内容旁边，用气泡把话说出来，并自己翻页。
还支持「辅助演讲」：你讲，它负责盯时间、到点提醒、被问住时补一句。

> 面向使用者的完整说明见 **[docs/使用说明.md](docs/使用说明.md)**；
> 接大模型见 **[docs/LLM接入说明.md](docs/LLM接入说明.md)**。

![状态](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)
![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green)

> **关于素材**：本仓库**只发布代码与文档**，不含宠物形象、动画包、模型和任何课件。
> 直接 clone 跑起来，宠物是「代码画的占位团子」；想换成自己的形象见
> [docs/使用说明.md §4](docs/使用说明.md)。第三方素材的版权与署名要求见
> **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**。

---

## 能做什么

| 能力 | 状态 |
|---|---|
| 拖入 `.pptx` → 解析文字 / 备注 / 形状坐标 | ✅ |
| 逐页渲染成 PNG（PowerPoint COM，子进程隔离） | ✅ |
| 讲解词：配了大模型就用大模型，没配走本地「照读」规则 | ✅ |
| 讲解时宠物按锚点移动 + 气泡打字机，段落级锚点（一个框里 3 条 bullet 能分别指） | ✅ |
| 键盘控制：开始/暂停、上一段/下一段、重讲、自动播放、全屏 | ✅ |
| 辅助演讲模式：你讲它补位，超时/到点提醒，空格/方向键翻页 | ✅ |
| 人设：名字 / 称呼 / 性格 / 爱好 / 口头禅 / 自定义台词，只改语气不改事实 | ✅ |
| 语音朗读（Edge TTS）+ 按住说话识别（faster-whisper，本地跑） | ✅ 可选 |
| 桌宠行为：待机四层动作、作息（困了自己睡）、拖拽、连点害羞、失败撅嘴 | ✅ |
| 便携：配置 / 缓存 / 素材全在程序目录，整个文件夹拷走即用 | ✅ |
| 断网可用（本地讲稿 + 已缓存图片） | ✅ |

**刻意没做**：多显示器适配、历史记录、接管本机 PowerPoint（B 路线）、
自动错误恢复。这些是权衡后的取舍，不是漏掉。

---

## 环境要求

- Windows 10 / 11（x64）
- Python 3.11+（开发用 3.13）；只跑 exe 则不需要 Python
- **Microsoft PowerPoint**（必需，WPS 不行）——用它把每页导成图片
- 可选：`edge-tts` + `faster-whisper`（语音功能）

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

python main.py
```

启动后把 `.pptx` 拖到宠物身上即可。

打包成便携 exe（给没装 Python 的电脑）：

```bash
python scripts/build_exe.py     # 产物在 dist\DeskPet\，整个文件夹拷走
```

> 别放 `C:\Program Files`（不可写）；首次运行会在 exe 同级生成 `config/`、`data/`、`logs/`。

## 快捷键（开讲时）

| 键 | 作用 |
|---|---|
| `空格` | 开始 / 暂停 |
| `→` / `←` | 下一段 / 上一段 |
| `R` | 重讲当前段 |
| `A` | 自动播放开关 |
| `F11` | 舞台全屏 |
| `Esc` | 退出讲解 |

## 配置（含「你自己的密钥填在哪」）

本仓库**不含任何密钥**，`config/settings.example.json` 里的 `api_key` 是空字符串。
第一次运行后程序会生成 `config/settings.json`（该文件已在 `.gitignore` 中，**不要提交**），
在其中填你自己的配置：

| 你要配的东西 | 填在哪 | 说明 |
|---|---|---|
| 大模型 API Key | `config/settings.json` → `llm.api_key` | 也可用环境变量 `DESKPET_LLM_KEY`（优先级更高） |
| 接口地址 | `config/settings.json` → `llm.base_url` | 任意 OpenAI 兼容接口；对应环境变量 `DESKPET_LLM_BASE_URL` |
| 模型名 | `config/settings.json` → `llm.model` | 对应环境变量 `DESKPET_LLM_MODEL` |
| 语音音色 / 语速 / 音高 | `config/settings.json` → `voice.voice_id` / `rate` / `pitch` | Edge TTS 免费音色，不需要 key |
| 语音识别模型大小 | `config/settings.json` → `voice.stt_model` | `small` 约 460 MB，首次使用时自动下载到 `data/models/` |

```json
"llm": {
  "provider": "openai-compatible",
  "base_url": "https://api.example.com/v1",
  "model": "your-model",
  "api_key": "sk-你的key"
}
```

```powershell
# 不想把 key 写进文件，就用环境变量（推荐）
$env:DESKPET_LLM_KEY = "sk-你的key"
$env:DESKPET_LLM_BASE_URL = "https://api.example.com/v1"
$env:DESKPET_LLM_MODEL = "your-model"
```

**注意**：`config/settings.json` 会被程序写入，但**永远不要 `git add -f` 它**；
提交前用 `git status` 确认它没出现在待提交列表里。没配 key 时程序不会报错，
自动走本地「照读」规则（只搬运原文、不编造）。

**打包给别人时**（`scripts/build_exe.py`）会自动把产物里 `config/settings*.json` 的
`api_key` 清空——整包拷给别人的东西不该带你的额度（人设备份文件里也有一份 key，
一并清）。对方拿到包后按上表填自己的 key，或设 `DESKPET_LLM_KEY`。

## 测试

```bash
python -m pytest tests/ -q --basetemp=D:/tmp/pytest
```

`tests/test_pipeline.py` 会真的调 PowerPoint，没装 Office 时自动跳过。
纯逻辑部分（布局求解、讲稿校验、状态机、人设）不需要 Office 和图形界面。

## 目录结构

```
main.py                  入口（含 --render-worker 子进程模式）
src/
  ui/                    PetWindow / BubbleWindow / StageWindow / 托盘装配
  engine/                状态机与落点求解（纯逻辑）
  core/                  解析 / 渲染 / 讲稿生成 / 校验 / 人设 / 辅助演讲
  infra/                 路径 / 配置 / 缓存 / LLM / 日志 / TTS / STT
tests/                   pytest（纯逻辑 + 离屏 UI + 真实 PowerPoint）
scripts/                 打包、样例课件、截图、形象预处理、LLM 自检
docs/                    使用说明、LLM 接入说明
config/                  settings.json（可迁移）/ machine.json（跟机器走）
anime/frames/            动画素材包（**不入库**，格式见使用说明 §4）
assets/pet/              静态立绘（**不入库**）
data/                    导入的 PPT、渲染图、讲稿、模型（**不入库**）
```

## 设计要点（踩过的坑，改代码前值得看）

- **路径只在一处拼**：`src/infra/paths.py`。数据根 = `main.py` 所在目录，`DESKPET_ROOT` 可覆盖；
  内部一律存相对路径，换盘/换机不用改配置。
- **`machine.json` 不跟机器走**：窗口坐标、显示器、DPI 存在这里，删掉自动重建；
  换机不删它就会出现「宠物跑到屏幕外」。
- **渲染走子进程**：PowerPoint COM 是同步跨进程调用，放主线程会把 UI 卡死，
  所以 `--render-worker` 单独跑，超时直接 kill。
- **UI 线程永不碰 COM**：一律走后台通道 + 超时熔断。
- **动作过渡不混合两张图**：混合会产生双轮廓/边缘发虚，改用 2px 落位。
- **渲染帧率必须等于素材帧率**：素材 24fps 就按 24fps 渲染，否则出现「定住再跳」。
- **解码不上主线程**：切动作走后台加载，没就绪就继续播当前动作。

## 已知限制

1. 只支持单屏；跨屏拖动时坐标不重算。
2. 讲解时宠物不动嘴——素材里没有干净的「站立说话」片段，说话全靠气泡。
3. 密集页（标题占满整行 + 正文铺开）时宠物可能被挤到舞台角落。
4. 不用原片的切换/入场动画（渲染路线决定的固有代价）。
5. 导入时会短暂拉起 PowerPoint 窗口，这是 Office 的限制。
6. LibreOffice 渲染分支写了但未实测。

## 隐私

导入的课件、渲染图、讲稿、语音缓存全部落在本机程序目录，不上传。
只有三处联网：你自己的 LLM 接口、Edge TTS 合成、首次下载识别模型。

## 许可与第三方

- 本仓库代码与文档：**MIT**（见 [LICENSE](LICENSE)）
- 运行依赖、宠物形象与动画素材、外部服务：见 **[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)**
- 宠物形象「大肥鱼 / 鲸鱼娘」版权属原作者，CC BY-NC-SA 4.0，**不可商用**；
  本项目**不含**这些素材，仅在使用者本机按上游许可使用。

## 致谢

- [PC2005-cloud/dsh-pet](https://github.com/PC2005-cloud/dsh-pet) —— 动画素材与宠物交互思路
- [MerZlin/dsh-pet-indesktop](https://github.com/MerZlin/dsh-pet-indesktop) —— 桌面端移植实现参考
- 角色设计：B 站 [@ZipZipPipe](https://space.bilibili.com/4168597)，原型「溟月」出自 [@上善无形](https://space.bilibili.com/4456176)
- PySide6 / Qt、python-pptx、comtypes、pywin32、Pillow、edge-tts、faster-whisper 等开源项目
