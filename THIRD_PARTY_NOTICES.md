# 第三方声明（Third-Party Notices）

本仓库**只发布源代码与文档**，不包含任何宠物形象、动画素材、语音模型或课件文件。
下面列出项目在运行时使用、或开发时参考过的外部项目与资源，以及各自的许可义务。

如果你要**基于本项目做公开分发**（包括打好的 exe 或带素材的整合包），请把本文件一起带上，
并保留其中的署名与链接。

---

## 一、运行依赖（Python 包）

| 模块 / 文件 | 项目 | 来源 | 许可 | 本项目怎么用 | 你需要遵守 |
|---|---|---|---|---|---|
| `src/ui/*`、`main.py` | **PySide6 / Qt for Python** | <https://github.com/qtproject/pyside-python> · <https://www.qt.io/qt-for-python> | **LGPL-3.0**（或商业许可） | 三个窗口与全部 UI | 动态链接即可闭源分发；随包分发需附 LGPL 文本，并允许用户替换 Qt 库 |
| `src/core/deck_parser.py` | **python-pptx** | <https://github.com/scanny/python-pptx> | MIT | 解析 `.pptx` 文字/备注/坐标 | 保留版权与许可声明 |
| `src/core/slide_renderer.py`、`src/core/render_worker.py` | **comtypes** | <https://github.com/enthought/comtypes> | MIT | 调 PowerPoint COM 导出每页 PNG | 保留声明 |
| `src/core/slide_renderer.py`、`src/infra/tts.py`（SAPI 兜底） | **pywin32** | <https://github.com/mhammond/pywin32> | PSF-2.0 | COM 公寓初始化、SAPI 兜底 | 保留 PSF 许可文本 |
| `src/ui/pet_window.py`、`scripts/prepare_pet_asset.py` | **Pillow** | <https://python-pillow.org> | MIT-CMU（HPND） | 图片校验、遮罩、去底 | 保留声明 |
| `src/infra/tts.py`（可选） | **edge-tts** | <https://github.com/rany2/edge-tts> | **LGPL-3.0** | 语音合成（走微软 Edge 在线 TTS） | 同 PySide6：动态引用 + 附 LGPL/GPL 文本；**服务本身另有使用条款** |
| `src/infra/stt.py`（可选） | **faster-whisper** | <https://github.com/SYSTRAN/faster-whisper> | MIT | 本地语音识别 | 保留声明 |
| 同上（间接依赖） | **CTranslate2** | <https://github.com/OpenNMT/CTranslate2> | MIT | Whisper 推理后端 | 保留声明 |
| 同上（间接依赖） | **onnxruntime**、**silero-vad** | <https://github.com/microsoft/onnxruntime> · <https://github.com/snakers4/silero-vad> | MIT | VAD 语音活动检测 | 保留声明 |
| 间接依赖 | **numpy** / **lxml** / **PyAV(av)** | numpy.org / lxml.de / <https://github.com/PyAV-Org/PyAV> | BSD-3-Clause | 数值、XML、音频解码 | 保留声明 |
| `tests/` | **pytest** | <https://github.com/pytest-dev/pytest> | MIT | 单元测试 | 仅开发期 |

> 以上均为**通过 pip 安装的库**，本仓库不复制其源码。打出的 exe 会把这些库打包进去，
> 此时请把对应的许可文本一并放进发布包（`PySide6`、`pywin32`、`edge-tts` 三个是必须的）。

---

## 二、宠物形象与动画素材（**不随本仓库分发**）

项目的「宠物」是一只鲸鱼娘「大肥鱼」。形象与动画素材来自上游社区项目，
本项目**只在本地使用**这些素材，仓库里不含任何一帧。

| 模块 / 文件 | 项目 | 来源 | 许可 | 本项目怎么用 | 你需要遵守 |
|---|---|---|---|---|---|
| `anime/frames/`（动画帧包） | **PC2005-cloud/dsh-pet** | <https://github.com/PC2005-cloud/dsh-pet> | 代码 **MIT**；素材「允许开源使用」；**形象 CC BY-NC-SA 4.0** | 提供 640×360 @24fps 透明动画，导出成本地 webp 帧包 | ① **署名**：公开渠道（GitHub/官网等）附作者地址 <https://github.com/PC2005-cloud/dsh-pet>；② **非商业**；③ 二创按**相同方式共享** |
| `anime/rig.json`、动作链思路 | **MerZlin/dsh-pet-indesktop** | <https://github.com/MerZlin/dsh-pet-indesktop> | 代码 **MIT** | 桌面端移植实现的参考（分层、动作衔接） | 保留 MIT 声明与出处链接 |
| `assets/pet/pet.png`（自备形象） | 角色原型：**溟月**（B 站 @上善无形）；DeepSeek 版设计：**@ZipZipPipe** | <https://space.bilibili.com/4456176> · <https://space.bilibili.com/4168597> | **CC BY-NC-SA 4.0** | 静态立绘兜底 | 署名两位作者；不得商用；衍生作品同协议 |

**建议的署名文本（可直接粘到你的 README）**

> 宠物形象「大肥鱼 / 鲸鱼娘」角色设计出自 B 站 [@ZipZipPipe](https://space.bilibili.com/4168597)，
> 原型「溟月」出自 B 站 [@上善无形](https://space.bilibili.com/4456176)，
> 形象采用 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/deed.zh-hans)（署名 · 非商业 · 相同方式共享）。
> 动画素材来自 [PC2005-cloud/dsh-pet](https://github.com/PC2005-cloud/dsh-pet)，
> 桌面端实现参考 [MerZlin/dsh-pet-indesktop](https://github.com/MerZlin/dsh-pet-indesktop)。

> **想商用**：CC BY-NC-SA 的「非商业」会直接卡住，必须整体更换形象与素材，并重新确认上游授权。

---

## 三、外部服务与商业软件

| 用到的能力 | 提供方 | 性质 | 说明 |
|---|---|---|---|
| 每页幻灯片渲染 | **Microsoft PowerPoint**（COM 自动化） | 商业软件 | 需要你自己拥有合法的 Office 许可；本项目不附带、不破解 |
| 语音合成（默认后端） | **Microsoft Edge 在线 TTS**（经 edge-tts 调用） | 闭源在线服务 | 无官方 API 授权，属非正式调用；**仅建议个人自用**，不要用于对外产品 |
| 语音识别模型 | **Systran/faster-whisper-small** | MIT（模型权重） | 首次使用时下载到 `data/models/`，不进仓库、不进 exe |
| 大模型讲解词（可选） | 任意 OpenAI 兼容接口（如 DeepSeek、通义等） | 各自服务条款 | 需要你自己填 `api_key`，费用与合规由使用者承担 |

---

## 四、参考而未使用代码的项目

| 项目 | 来源 | 用途 |
|---|---|---|
| DeepSeek-Balance-Whale-Widget | <https://github.com/MeteorNOX/DeepSeek-Balance-Whale-Widget> | 仅思路参考（余额气泡），本项目未使用其代码与素材 |

---

## 五、本仓库的许可

源代码与文档：**MIT**（见 `LICENSE`）。
第三方素材（宠物形象、动画帧、模型权重）**不适用 MIT**，各自适用上表中的许可。
