"""桌宠动画帧序列（方案 §9.1）。

素材规格见 `docs/桌宠动画素材-生成提示词.md`。本模块只负责「读」，
不猜素材长什么样：没 manifest / JSON 坏了 / 帧文件缺了，一律返回 None，
由 PetWindow 退回静态立绘 —— 桌宠必须永远起得来。

三个刻意的设计：

1. **所有帧共用一个裁剪框**（全体 alpha 的并集）。逐帧各自裁剪会让角色
   在帧间「忽大忽小」，走路时最明显；并集框保证帧间绝对对齐。
2. **mask 也用并集轮廓**。切帧时不重算 setMask：既省 CPU，也不会出现
   「某帧脚尖点不到 / 拖着拖着掉手」。
3. 内部用 QImage 不用 QPixmap —— QImage 不依赖 QApplication，能脱离 GUI 单测。
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageStat
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage

# 帧解码线程池：PNG 解码是纯 CPU 活，4 路并行 120 帧从 570ms 降到 170ms。
# 只在 `ensure(size=...)` 时用到；线程名带前缀方便在调试器里认出来。
_DECODE_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="pet-frames")

# alpha 超过它才算「人物在身上」。素材边缘有羽化，取 8 能滤掉杂边又不会啃掉轮廓。
ALPHA_ON = 8
# 画布四周补的透明边（像素）。**必须保留**：并集裁剪会让至少一帧紧贴画布边缘
# （这批素材是 talk 帧贴着左边），一旦缩放，贴边那条线就会被画布切掉，
# 看起来是「耳朵边缘缺一块」。补 3px 在 240 高的窗口里约等于 1.3px，看不出来。
EDGE_PAD = 3
# 画布宽高比的安全区间：manifest 写错时别把窗口拉成一根棍
MIN_ASPECT, MAX_ASPECT = 0.30, 3.00
DEFAULT_FPS = 8.0

# ---- 帧间交叉混合 ----------------------------------------------------------
# 素材是离散帧（2–12fps），播放时硬切就是一格一格跳。渲染期把「当前帧」和
# 「下一帧」按时间叠化，看得见的帧率就被抬高了一截，而且不用重出素材。
#
# 但叠化不能一律拉满：两张姿势差得远的帧叠在一起会出现「双影」。
# 所以按**实测的帧间运动量**自动定强度 —— 动得小的（说话、走路、蒲公英）
# 几乎全叠；动得大的（转身、打盹、摇摆）只叠一点点，起个软化边缘的作用。
#
# manifest 里写 `"blend": 0.3` 可以覆盖自动值；写 0 就是纯硬切。
BLEND_MAX = 0.90
BLEND_MIN = 0.15
MOTION_SMOOTH = 2.0   # 运动量 ≤ 它：满强度叠化
MOTION_ROUGH = 22.0   # 运动量 ≥ 它：最低强度
MOTION_SIZE = 48      # 量运动量时先缩到多少像素（滤掉描边噪声）

# 界面用词 -> 素材里的动作名。app.py 传 "talking"，素材目录是 talk_xx.png
# sleeping/walking 由作息状态机（pet_life）驱动：素材没这两套时 resolve() 会退回 idle，
# 不会空窗 —— 趴睡图是后来才有的，老素材目录仍要能跑。
MODE_ALIASES = {
    "idle": "idle",
    "sleep": "sleep",
    "sleeping": "sleep",
    "talk": "talk_idle",
    "talking": "talk_idle",
    "speaking": "talk_idle",
    # 讲完一段、等你反应：站直微歪头看镜头，和「正在说」要能一眼分开
    "listening": "listen_wait",
    "waiting": "listen_wait",
    "walk": "walk",
    "walking": "walk",
    "moving": "walk",
    # 表情：命名以这里为准，出素材时照第三批提示词里的文件名写
    "surprised": "surprise",
    "sleepy": "drowsy",
    "drowsy": "drowsy",
}

# 别名改了名之后的老名字兜底：素材包里没有新名字时退回它，
# 而不是一路掉到 idle（老素材包只有 talk，没有 talk_idle）。
MODE_FALLBACK = {
    "talk_idle": "talk",
    "listen_wait": "idle",
}


@dataclass
class Clip:
    """一套循环动作。frames 已裁剪到统一画布。

    素材包（manifest 的 `schema: 2`）里 109 段视频素材共两万多帧，装不进内存，
    所以帧是**按需加载**的：Clip 出生时只有 `paths` 和 `count`，
    `PetAnim.ensure()` 才会真的读图。没加载时 `frames` 是空列表，
    `len()` 走 `count` —— 作息状态机要靠它算动作时长，不能触发加载。
    """

    name: str
    fps: float
    loop: bool
    frames: list[QImage]
    # 用程序化动作（pet_motion）替代帧序列：呼吸交给连续曲线，
    # 帧只在眨眼时切一下。素材是离散缩放时这个必须开，否则会「一跳一跳」。
    procedural: bool = False
    # 眨眼帧下标。闭眼帧和睁眼帧的构图不完全一样，只能靠 manifest 标，
    # 自动猜（比暗色像素）在不同画风上不可靠。
    blink: int | None = None
    # 帧间叠化强度（0 硬切 / 1 完整叠化）。窗口按它在相邻两帧之间做交叉混合，
    # 低帧率素材才不会像幻灯片。由 `blend_for()` 按运动量自动定，manifest 可覆盖。
    blend: float = 0.0
    # 懒加载：帧文件路径与总帧数。paths 为空表示帧已经在 `frames` 里了。
    paths: tuple[Path, ...] = ()
    count: int = 0

    @property
    def interval_ms(self) -> int:
        return max(20, int(round(1000.0 / max(1.0, self.fps))))

    @property
    def loaded(self) -> bool:
        return not self.paths or bool(self.frames)

    def __len__(self) -> int:
        return self.count or len(self.frames)


@dataclass
class _RawClip:
    """manifest 里的原始条目，帧还没裁剪 / 转 QImage。"""

    fps: float
    loop: bool
    images: list
    procedural: bool
    blink: int | None
    mouth_only: bool = True
    blend: float | None = None


@dataclass
class PetAnim:
    """整套动效：若干 clip + 统一画布尺寸 + 轮廓。

    `mask` 是**所有帧的并集**，只在拿不到具体 clip 时兜底；正常渲染请用
    `mask_for(clip)` —— 趴睡只有半个子高，用并集会让上半身那片空白挡住桌面点击。

    素材包里的帧**按需加载**：`ensure()` 读图、`drop()` 释放，最多同时驻留
    `keep` 段（默认 2 = 当前 + 刚切走那段，淡入期还要用）。
    """

    clips: dict[str, Clip]
    width: int
    height: int
    mask: QImage  # Format_Grayscale8：0=透明，255=人物（全体帧并集）
    clip_masks: dict[str, QImage] = field(default_factory=dict)
    # 最多同时驻留几段素材的帧。桌宠一次只播一段，2 段够淡入用；
    # 每段 241 帧 × 412×465 约 180MB（导满 + 画布加高后），调大要看着内存。
    keep: int = 2
    # 素材包里每段自带一张 mask.png（离线算好的并集轮廓），用到才读
    mask_paths: dict[str, Path] = field(default_factory=dict)
    # 正在后台加载的段：name -> 每帧一个 Future。防止同一段被重复提交
    _pending: dict[str, list] = field(default_factory=dict)

    @property
    def aspect(self) -> float:
        return self.width / self.height

    def clip(self, name: str) -> Clip | None:
        return self.clips.get(name)

    def request(self, name: str, size: tuple[int, int] | None = None) -> bool:
        """后台开始加载这段素材；返回**此刻就能播吗**。

        返回 False 时调用方应该继续播当前那套，下一帧再问 —— 绝不能在这里等。
        实测从 idle 切到 `look_around` 要 **111ms**（48 帧 PNG 解码 + 缩放），
        `tail_flick` / `perk` 也要 80–90ms。主线程卡住的这一下，观感就是
        「画面定住再跳」，也正是「切换动作时有拖影」最可能的来源。
        """
        clip = self.clips.get(name)
        if clip is None:
            return False
        if clip.loaded:
            return True

        futs = self._pending.get(name)
        if futs is None:
            fn = ((lambda p: _read_scaled(p, size)) if size else _read_qimage)
            self._pending[name] = [_DECODE_POOL.submit(fn, p) for p in clip.paths]
            return False
        if not all(f.done() for f in futs):
            return False

        frames: list[QImage] = []
        for f in futs:
            try:
                q = f.result()
            except Exception:
                q = None
            if q is not None and not q.isNull():
                frames.append(q)
        self._pending.pop(name, None)
        if not frames:
            return False
        clip.frames = frames
        if name not in self.clip_masks and name not in self.mask_paths:
            mask = _union_mask_from_paths(clip.paths)
            if mask is not None:
                self.clip_masks[name] = mask
        self._evict(protect=name)
        return True

    def is_loading(self, name: str) -> bool:
        return name in self._pending

    def ensure(self, name: str, size: tuple[int, int] | None = None) -> Clip | None:
        """确保这套素材的帧在内存里；没有 paths（旧素材）时什么都不做。

        `size` 给了就在**子线程里顺手缩放**：桌宠每换一个动作都要把整段缩到
        窗口物理尺寸，放在主线程做 120 帧要 240ms，正好是一次能感觉到的卡顿。
        子线程解码用线程池并行（4 路），实测 120 帧从 570ms 降到 170ms。
        """
        clip = self.clips.get(name)
        if clip is None:
            return clip
        if clip.loaded:
            return clip
        if size:
            frames = list(_DECODE_POOL.map(lambda p: _read_scaled(p, size), clip.paths))
        else:
            frames = list(_DECODE_POOL.map(_read_qimage, clip.paths))
        frames = [q for q in frames if q is not None]
        if not frames:
            return clip
        clip.frames = frames
        if name not in self.clip_masks and name not in self.mask_paths:
            mask = _union_mask_from_paths(clip.paths)
            if mask is not None:
                self.clip_masks[name] = mask
        self._evict(protect=name)
        return clip

    def drop(self, name: str) -> None:
        """释放某套素材的帧（轮廓留着 —— 才 640KB，重算反而慢）。"""
        clip = self.clips.get(name)
        if clip is not None and clip.paths:
            clip.frames = []

    def _evict(self, protect: str) -> None:
        """丢掉最久没用的几段。

        **idle 排最后**：桌宠每演完一个动作都要回到 idle，把它踢掉等于每次动作结束
        都重读 120 帧（实测多花 150–200ms 的可见卡顿）。
        """
        live = [n for n, c in self.clips.items() if c.loaded and c.paths and n != protect]
        live.sort(key=lambda n: n == "idle")  # False(非 idle) 在前，idle 最后被丢
        while len(live) + 1 > max(1, self.keep):
            self.drop(live.pop(0))

    def mask_for(self, name: str | None) -> QImage:
        """某套动作自己的轮廓；没有就退回并集（宁可不精准，也不能没有 mask）。"""
        if name and name in self.clip_masks:
            return self.clip_masks[name]
        path = self.mask_paths.get(name or "")
        if path is not None:
            q = _read_qimage(path)
            if q is not None and not q.isNull():
                self.clip_masks[name] = q
                return q
        return self.mask

    @staticmethod
    def _candidates(mode: str) -> tuple[str, ...]:
        """mode 想播的 clip 名，按优先级排。

        第二个是**老名字兜底**：素材包换了文件名（`talk` -> `talk_idle`）、
        而老素材包/测试里只有旧名时，别一路退到 idle。
        """
        name = MODE_ALIASES.get(mode, mode)
        old = MODE_FALLBACK.get(name)
        return (name, old) if old and old != name else (name,)

    def resolve(self, mode: str) -> str | None:
        """界面 mode -> 实际存在的 clip 名。

        素材只给了 idle 时，说 walk 也退到 idle —— 宁可不走，也不要空窗。
        """
        for name in self._candidates(mode):
            if name in self.clips:
                return name
        if "idle" in self.clips:
            return "idle"
        return next(iter(self.clips), None)

    def lookup(self, mode: str) -> str | None:
        """严格的查名：**没有就返回 None**，不像 `resolve()` 那样退回 idle。

        给「要不要播这个表情」这类判断用：退回 idle 会被当成「有这套素材」，
        结果白切一次帧、白算一次 mask，画面上什么都没变。
        """
        for name in self._candidates(mode):
            if name in self.clips:
                return name
        return None

    # ------------------------------------------------------------ 加载
    @classmethod
    def load(cls, directory: Path) -> "PetAnim | None":
        manifest = Path(directory) / "manifest.json"
        if not manifest.is_file():
            return None
        try:
            raw = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None

        states = raw.get("states")
        if not isinstance(states, dict) or not states:
            return None

        base = manifest.parent.resolve()
        if _is_prepared(raw, states):
            return _load_prepared(base, raw, states)

        raw_clips: dict[str, _RawClip] = {}
        for name, spec in states.items():
            if not isinstance(spec, dict):
                continue
            names = spec.get("frames")
            if not isinstance(names, list):
                continue
            images = [im for im in (_open_frame(base, rel) for rel in names) if im is not None]
            if not images:
                continue
            blink = spec.get("blink")
            raw_clips[str(name)] = _RawClip(
                fps=_safe_fps(spec.get("fps")),
                loop=bool(spec.get("loop", True)),
                images=images,
                procedural=bool(spec.get("procedural", False)),
                blink=blink if isinstance(blink, int) and 0 <= blink < len(images) else None,
                mouth_only=bool(spec.get("mouth_only", True)),
                blend=spec.get("blend"),
            )
        if not raw_clips:
            return None

        canvas = _canvas_size(raw, raw_clips)
        if canvas is None:
            return None
        fitted = {
            name: [_fit_to(im, canvas) for im in raw.images]
            for name, raw in raw_clips.items()
        }

        box = _union_bbox([im for images in fitted.values() for im in images])
        if box is None:
            return None

        cropped = {name: [im.crop(box) for im in images] for name, images in fitted.items()}
        width, height = box[2] - box[0], box[3] - box[1]
        if width <= 0 or height <= 0:
            return None
        aspect = width / height
        if not (MIN_ASPECT <= aspect <= MAX_ASPECT):
            return None

        # 四周补透明边再算 mask：并集框必然让某一帧贴边（这批是 talk 帧贴左边），
        # 不补的话缩放时那条边会被画布切掉。
        padded = {
            name: [_pad(im, EDGE_PAD) for im in images] for name, images in cropped.items()
        }
        width += 2 * EDGE_PAD
        height += 2 * EDGE_PAD

        # 说话只动嘴：这批 talk 帧是 AI 单独重绘的，描边从深色变成接近白色，
        # 白描边在白底桌面上直接看不见（用户：「耳朵末端被白色盖住」）。
        # 用 idle 首帧打底，只把嘴部贴回来。
        base_frame = padded.get("idle", [None])[0]
        if base_frame is not None and "talk" in padded and raw_clips["talk"].mouth_only:
            padded["talk"] = [_mouth_only(base_frame, im) for im in padded["talk"]]

        clips = {
            name: Clip(
                name=name,
                fps=raw_clips[name].fps,
                loop=raw_clips[name].loop,
                frames=[_to_qimage(im) for im in images],
                procedural=raw_clips[name].procedural,
                blink=raw_clips[name].blink,
                # procedural 的 clip 只走首帧，叠化没有意义（而且会和程序化呼吸打架）
                blend=0.0 if raw_clips[name].procedural
                else blend_for(images, raw_clips[name].blend),
            )
            for name, images in padded.items()
        }
        # 每套动作各算一张轮廓：趴睡时上半身是空的，用并集轮廓会平白挡住桌面点击。
        # 灰度图 600×600 约 360KB，四套也就 1.4MB，比每次切动作重算划算。
        per_clip = {
            name: _union_mask({name: images}, (width, height))
            for name, images in padded.items()
        }
        return cls(
            clips=clips,
            width=width,
            height=height,
            mask=_union_mask(padded, (width, height)),
            clip_masks=per_clip,
        )


def _is_prepared(raw: dict, states: dict) -> bool:
    """素材包（schema 2）：帧已经按统一规则摆好裁好，带 `dir` / `count`。"""
    if raw.get("prepared"):
        return True
    return any(isinstance(s, dict) and isinstance(s.get("dir"), str) for s in states.values())


def _load_prepared(base: Path, raw: dict, states: dict) -> "PetAnim | None":
    """素材包：只读清单，不读图。帧在 `ensure()` 里按需加载。"""
    size = raw.get("frame_size")
    if not (isinstance(size, (list, tuple)) and len(size) == 2):
        return None
    try:
        width, height = int(size[0]), int(size[1])
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    aspect = width / height
    if not (MIN_ASPECT <= aspect <= MAX_ASPECT):
        return None

    clips: dict[str, Clip] = {}
    mask_paths: dict[str, Path] = {}
    for name, spec in states.items():
        if not isinstance(spec, dict):
            continue
        rel = spec.get("dir")
        if not isinstance(rel, str) or not rel.strip():
            continue
        folder = (base / rel).resolve()
        try:
            folder.relative_to(base)  # 不许指到素材目录外面
        except ValueError:
            continue
        if not folder.is_dir():
            continue
        # 只认 0000.webp / 0000.png 这种帧文件，mask.png 不算帧。
        # 2026-11-04 起帧存 WebP（全导 21 段会到 918MB PNG / 约 200MB WebP），
        # 老素材包还是 PNG，所以两种都认；优先 WebP。
        paths = tuple(sorted(
            (p for p in folder.glob("*.webp") if p.stem.isdigit()),
            key=lambda p: p.stem,
        )) or tuple(sorted(
            (p for p in folder.glob("*.png") if p.stem.isdigit()),
            key=lambda p: p.stem,
        ))
        if not paths:
            continue
        blink = spec.get("blink")
        clips[str(name)] = Clip(
            name=str(name),
            fps=_safe_fps(spec.get("fps")),
            loop=bool(spec.get("loop", True)),
            frames=[],
            procedural=bool(spec.get("procedural", False)),
            blink=blink if isinstance(blink, int) and 0 <= blink < len(paths) else None,
            blend=_safe_blend(spec.get("blend")),
            paths=paths,
            count=len(paths),
        )
        mask = folder / "mask.png"
        if mask.is_file():
            mask_paths[str(name)] = mask

    if not clips:
        return None

    anim = PetAnim(
        clips=clips,
        width=width,
        height=height,
        mask=QImage(width, height, QImage.Format.Format_ARGB32),
        mask_paths=mask_paths,
    )
    # 兜底轮廓用 idle 的：它一定最先被用到，等于顺手把最常用的那段预热了
    base_name = "idle" if "idle" in clips else next(iter(clips))
    fallback = anim.mask_for(base_name)
    if fallback.isNull() or not mask_paths.get(base_name):
        clip = anim.ensure(base_name)
        if clip is not None and base_name in anim.clip_masks:
            fallback = anim.clip_masks[base_name]
    anim.mask = fallback
    return anim


def _safe_blend(value) -> float:
    try:
        return min(max(float(value), 0.0), 1.0)
    except (TypeError, ValueError):
        return 0.0


def _read_qimage(path: Path) -> QImage | None:
    q = QImage(str(path))
    return None if q.isNull() else q


def _read_scaled(path: Path, size: tuple[int, int]) -> QImage | None:
    """子线程里读图并缩放。QPixmap 只能在 GUI 线程建，QImage 可以随便建。"""
    q = QImage(str(path))
    if q.isNull():
        return None
    return q.scaled(size[0], size[1], Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def _union_mask_from_paths(paths: tuple[Path, ...]) -> QImage | None:
    """没有 mask.png 时的兜底：逐帧 alpha 取并集。约 3ms/帧，只在老素材包上走到。"""
    union = None
    for p in paths:
        try:
            with Image.open(p) as im:
                a = _alpha_mask(im.convert("RGBA"))
        except Exception:
            continue
        union = a if union is None else ImageChops.lighter(union, a)
    if union is None:
        return None
    union = union.point(lambda v: 255 if v >= ALPHA_ON else 0)
    mask = Image.new("RGBA", union.size, (255, 255, 255, 0))
    mask.putalpha(union)
    return _to_qimage(mask)


# ---------------------------------------------------------------- 内部工具
def _motion(images: list) -> float:
    """相邻帧的平均差异（0–255）。先缩到 48px 再比：只看「整体动了多少」，
    不被描边和羽化的像素级抖动带偏。"""
    if len(images) < 2:
        return 0.0
    small = [
        im.convert("RGBA").resize((MOTION_SIZE, MOTION_SIZE), Image.LANCZOS)
        for im in images
    ]
    total = 0.0
    for a, b in zip(small, small[1:]):
        # RGBA 四个通道一起比：轮廓变化（alpha）也算运动
        total += sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 4.0
    return total / (len(small) - 1)


def blend_for(images: list, override=None) -> float:
    """这套动作该用多强的帧间叠化。0 = 硬切，1 = 完整叠化。"""
    if override is not None:
        try:
            return min(max(float(override), 0.0), 1.0)
        except (TypeError, ValueError):
            pass
    m = _motion(images)
    if m <= MOTION_SMOOTH:
        return BLEND_MAX
    if m >= MOTION_ROUGH:
        return BLEND_MIN
    k = (m - MOTION_SMOOTH) / (MOTION_ROUGH - MOTION_SMOOTH)
    return BLEND_MAX - k * (BLEND_MAX - BLEND_MIN)


def _safe_fps(value) -> float:
    try:
        fps = float(value)
    except (TypeError, ValueError):
        return DEFAULT_FPS
    return min(max(fps, 1.0), 30.0)


def _open_frame(base: Path, rel) -> Image.Image | None:
    if not isinstance(rel, str) or not rel.strip():
        return None
    path = (base / rel).resolve()
    try:
        path.relative_to(base)  # manifest 想读素材目录外面的文件，不认
    except ValueError:
        return None
    if not path.is_file():
        return None
    try:
        with Image.open(path) as im:
            return im.convert("RGBA")
    except Exception:
        return None


def _canvas_size(raw: dict, raw_clips: dict) -> tuple[int, int] | None:
    size = raw.get("frame_size")
    if isinstance(size, (list, tuple)) and len(size) == 2:
        try:
            w, h = int(size[0]), int(size[1])
            if w > 0 and h > 0:
                return w, h
        except (TypeError, ValueError):
            pass
    # 没写 frame_size 就以第一帧为准（正常素材本来就尺寸统一）
    first = next(iter(raw_clips.values())).images[0]
    return first.width, first.height


def _fit_to(im: Image.Image, canvas: tuple[int, int]) -> Image.Image:
    """尺寸不一致的帧居中贴到统一画布，避免后面 crop 越界。"""
    if im.size == canvas:
        return im
    box = Image.new("RGBA", canvas, (0, 0, 0, 0))
    box.alpha_composite(im, ((canvas[0] - im.width) // 2, (canvas[1] - im.height) // 2))
    return box


def _pad(im: Image.Image, pad: int) -> Image.Image:
    """四周补透明边：并集裁剪让至少一帧贴边，不补的话缩放就会切掉那条边。"""
    if pad <= 0:
        return im
    out = Image.new("RGBA", (im.width + 2 * pad, im.height + 2 * pad), (0, 0, 0, 0))
    out.paste(im, (pad, pad))
    return out


def _mouth_only(base: Image.Image, frame: Image.Image) -> Image.Image:
    """只取 frame 的嘴部，其余用 base。

    为什么要这一步：这批 talk 帧是 AI 单独重绘的，连头发和鳍耳的**描边颜色都变了**
    ——idle 是深色描边，talk 变成接近白色，在白底桌面上那条边直接看不见，
    用户看到的就是「耳朵末端被白色盖住」。而说话本来只该动嘴。

    做法：在脸部中央的候选区里找变化最大的块（就是嘴），外扩后带羽化贴到 base 上。
    找不准就原样返回 frame，宁可不动也别把画面弄坏。
    """
    w, h = frame.size
    bx0, by0, bx1, by1 = int(w * 0.28), int(h * 0.42), int(w * 0.74), int(h * 0.75)
    diff = ImageChops.difference(base.convert("RGB"), frame.convert("RGB")).convert("L")
    window = diff.crop((bx0, by0, bx1, by1)).point(lambda v: 255 if v > 40 else 0)
    bb = window.getbbox()
    if bb is None:
        return frame  # 候选区里没变化，说明这帧本来就不用改

    pad = 12
    x0, y0 = max(0, bx0 + bb[0] - pad), max(0, by0 + bb[1] - pad)
    x1, y1 = min(w, bx0 + bb[2] + pad), min(h, by0 + bb[3] + pad)
    if x1 - x0 < 6 or y1 - y0 < 6:
        return frame

    # 羽化：边缘 6px 线性过渡，避免出现一块硬邦邦的补丁
    feather = 6
    mask = Image.new("L", (x1 - x0, y1 - y0), 0)
    mask.paste(255, (feather, feather, (x1 - x0) - feather, (y1 - y0) - feather))
    mask = mask.filter(ImageFilter.GaussianBlur(feather / 2))

    out = base.copy()
    out.paste(frame.crop((x0, y0, x1, y1)), (x0, y0), mask)
    return out


def _alpha_mask(im: Image.Image) -> Image.Image:
    """alpha -> 0/255 的二值轮廓。"""
    return im.getchannel("A").point(lambda v: 255 if v >= ALPHA_ON else 0)


def _union_bbox(images: list[Image.Image]) -> tuple[int, int, int, int] | None:
    """全体帧的不透明区域并集。帧间对齐全靠这一个框。"""
    box = None
    for im in images:
        bb = _alpha_mask(im).getbbox()
        if bb is None:
            continue
        if box is None:
            box = bb
        else:
            box = (min(box[0], bb[0]), min(box[1], bb[1]), max(box[2], bb[2]), max(box[3], bb[3]))
    return box


def _union_mask(cropped: dict[str, list[Image.Image]], canvas: tuple[int, int]) -> QImage:
    """所有帧轮廓取并集：整段动画期间 mask 都不用变。

    输出「白底 + alpha=轮廓」而不是灰度图：QPixmap.mask() 只认 alpha，
    喂灰度图再 QBitmap→QRegion 会退化成整个矩形（实测，别改回去）。
    """
    union = Image.new("L", canvas, 0)
    for images in cropped.values():
        for im in images:
            union = ImageChops.lighter(union, _alpha_mask(im))
    union = union.point(lambda v: 255 if v >= ALPHA_ON else 0)
    mask = Image.new("RGBA", canvas, (255, 255, 255, 0))
    mask.putalpha(union)
    return _to_qimage(mask)


def _to_qimage(im: Image.Image) -> QImage:
    if im.mode == "L":
        data = im.tobytes("raw", "L")
        qim = QImage(data, im.width, im.height, im.width, QImage.Format.Format_Grayscale8)
    else:
        data = im.tobytes("raw", "RGBA")
        qim = QImage(data, im.width, im.height, im.width * 4, QImage.Format.Format_RGBA8888)
    # QImage 不拥有 data，必须拷贝，否则 bytes 被回收后指针悬空
    return qim.copy()
