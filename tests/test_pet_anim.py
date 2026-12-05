"""动画帧加载测试：用 PIL 现造合成帧，不依赖用户素材。

这样素材还没到位也能验：manifest 解析、并集裁剪、并集 mask、回退链。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PIL import Image, ImageDraw
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication


# ---------------------------------------------------------------- 工具
def _write_frame(directory, name, box, size=(80, 80)):
    im = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(im).rectangle(box, fill=(200, 60, 60, 255))
    im.save(directory / name)


def _write_manifest(directory, states, frame_size=(80, 80)):
    (directory / "manifest.json").write_text(
        json.dumps({"frame_size": list(frame_size), "baseline_y": 74, "states": states}),
        encoding="utf-8",
    )


def _make_anim(directory, boxes=None):
    """造一套最小素材：idle 2 帧 + talk 2 帧。boxes 控制每帧方块位置。"""
    boxes = boxes or [(10, 10, 30, 30), (50, 50, 70, 70)]
    names = []
    for i, box in enumerate(boxes):
        name = f"idle_{i:02d}.png"
        _write_frame(directory, name, box)
        names.append(name)
    talk = []
    for i, box in enumerate(boxes):
        name = f"talk_{i:02d}.png"
        _write_frame(directory, name, box, size=(80, 80))
        talk.append(name)
    _write_manifest(
        directory,
        {
            "idle": {"fps": 6, "loop": True, "frames": names},
            "talk": {"fps": 8, "loop": True, "frames": talk},
        },
    )


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# ---------------------------------------------------------------- 加载与回退
def test_no_manifest_returns_none(tmp_path):
    """没有 manifest 就是「只用静态立绘」，不能报错。"""
    from ui.pet_anim import PetAnim

    assert PetAnim.load(tmp_path) is None


def test_broken_json_returns_none(tmp_path):
    from ui.pet_anim import PetAnim

    (tmp_path / "manifest.json").write_text("{ 这不是 json", encoding="utf-8")
    assert PetAnim.load(tmp_path) is None


def test_manifest_without_states_returns_none(tmp_path):
    from ui.pet_anim import PetAnim

    (tmp_path / "manifest.json").write_text('{"frame_size": [80, 80]}', encoding="utf-8")
    assert PetAnim.load(tmp_path) is None


def test_all_frames_missing_returns_none(tmp_path):
    """manifest 写了但帧一张都没有 —— 宁可退回静态图，也不要空窗。"""
    from ui.pet_anim import PetAnim

    _write_manifest(tmp_path, {"idle": {"fps": 6, "frames": ["nope_00.png"]}})
    assert PetAnim.load(tmp_path) is None


# ---------------------------------------------------------------- 裁剪与 mask
def test_union_crop_uses_all_frames(tmp_path):
    """帧间方块位置不同：裁剪框必须是并集，否则角色会在帧间跳。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path, boxes=[(10, 10, 30, 30), (50, 50, 70, 70)])
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    # ImageDraw 的右下角是闭区间，所以并集是 10..70（含） -> 61px，再加四周各 3px 补边
    assert (anim.width, anim.height) == (67, 67), "并集 bbox 61px + EDGE_PAD*2"
    for clip in anim.clips.values():
        for qim in clip.frames:
            assert (qim.width(), qim.height()) == (67, 67), "所有帧必须同尺寸"


def test_frames_never_touch_canvas_edge(tmp_path):
    """每帧的不透明区域都不能贴画布边缘。

    并集裁剪本来就保证「至少有一帧贴边」（这批素材是 talk 帧贴左边），
    缩放时那条边会被画布切掉，用户看到的就是「耳朵边缘缺一块」。
    EDGE_PAD 就是为此存在的，删了会复发。
    """
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path, boxes=[(10, 10, 30, 30), (50, 50, 70, 70)])
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    for clip in anim.clips.values():
        for qim in clip.frames:
            w, h = qim.width(), qim.height()
            for x in range(w):
                assert qim.pixelColor(x, 0).alpha() == 0, f"{clip.name} 顶部贴边"
                assert qim.pixelColor(x, h - 1).alpha() == 0, f"{clip.name} 底部贴边"
            for y in range(h):
                assert qim.pixelColor(0, y).alpha() == 0, f"{clip.name} 左边贴边"
                assert qim.pixelColor(w - 1, y).alpha() == 0, f"{clip.name} 右边贴边"


def test_mask_covers_every_frame(tmp_path):
    """mask 取并集：两帧各自的位置都要能点到。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path, boxes=[(10, 10, 30, 30), (50, 50, 70, 70)])
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    # 裁剪后坐标整体左移/上移 10：第一帧在左上角，第二帧在右下角
    assert anim.mask.pixelColor(5, 5).alpha() == 255
    assert anim.mask.pixelColor(55, 55).alpha() == 255
    assert anim.mask.pixelColor(30, 5).alpha() == 0, "两帧之间的空隙不该被 mask 住"


def test_partial_frames_are_skipped(tmp_path):
    """一套 4 帧里缺 1 张：用剩下的 3 帧继续，不要整段废掉。"""
    from ui.pet_anim import PetAnim

    names = []
    for i in range(4):
        name = f"idle_{i:02d}.png"
        if i != 2:  # 故意少写第 3 张
            _write_frame(tmp_path, name, (10 + i * 5, 10, 30 + i * 5, 30))
        names.append(name)
    _write_manifest(tmp_path, {"idle": {"fps": 6, "frames": names}})

    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert len(anim.clip("idle")) == 3


def test_path_outside_asset_dir_is_rejected(tmp_path):
    """manifest 里写 ../ 想读素材目录外的文件，不认。"""
    from ui.pet_anim import PetAnim

    _write_frame(tmp_path, "outside.png", (0, 0, 10, 10))
    asset = tmp_path / "assets"
    asset.mkdir()
    _write_manifest(asset, {"idle": {"fps": 6, "frames": ["../outside.png"]}})

    assert PetAnim.load(asset) is None, "越界路径的帧应被丢弃"


# ---------------------------------------------------------------- 参数
def test_resolve_alias_and_fallback(tmp_path):
    """talking -> talk；素材没有 walk 时退到 idle，不能返回空。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path)
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    assert anim.resolve("talking") == "talk"
    assert anim.resolve("speaking") == "talk"
    assert anim.resolve("walk") == "idle"
    assert anim.resolve("idle") == "idle"


def test_fps_is_clamped(tmp_path):
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path)
    _write_manifest(
        tmp_path,
        {
            "idle": {"fps": 0, "frames": ["idle_00.png"]},
            "talk": {"fps": 999, "frames": ["talk_00.png"]},
        },
    )
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    assert anim.clip("idle").fps == 1.0
    assert anim.clip("talk").fps == 30.0
    assert anim.clip("idle").interval_ms == 1000


def test_non_looping_clip_stops_on_last_frame(tmp_path):
    """finish 这种单次动作：播完停在最后一帧，不弹回首帧。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path)
    _write_manifest(
        tmp_path,
        {"finish": {"fps": 4, "loop": False, "frames": ["idle_00.png", "idle_01.png"]}},
    )
    anim = PetAnim.load(tmp_path)

    assert anim is not None
    clip = anim.clip("finish")
    assert clip.loop is False
    assert clip.interval_ms == 250


# ---------------------------------------------------------------- 窗口接线
def test_pet_window_plays_animation(data_root, qapp):
    """PetWindow 要优先用动画帧，并且 set_mode 能切动作、帧能往前走。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        assert pet.is_animated, "有 manifest 时必须走动画"
        assert pet._clip == "idle"
        assert not pet.mask().isEmpty(), "动画模式也要按 alpha 定型"
        assert abs(pet.width() / pet.height() - 1.0) < 0.05, "60x60 画布应得到正方形窗口"

        first = pet._pixmap.toImage()
        pet._tick(0.2)  # 6fps：0.2s 应走到第 1 帧
        assert pet._frame_index == 1
        assert pet._pixmap.toImage() != first, "第二帧应该和第一帧不一样"

        pet._tick(0.2)  # 累计 0.4s -> 第 2 帧 -> 2 % 2 回到 0
        assert pet._frame_index == 0, "loop=True 要回到首帧"

        pet.set_mode("talking")
        assert pet._clip == "talk"
        assert pet._frame_index == 0, "换动作必须从第一帧开始"

        # mask 必须是轮廓不是整块矩形，否则透明处会挡住桌面点击（踩过一次）
        assert pet.mask().contains(QPoint(5, 5)), "人物身上必须能点到"
        assert not pet.mask().contains(QPoint(59, 59)), "两帧之间的空隙不能挡桌面"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_squash_mask_covers_downward_shift(data_root, qapp):
    """Q 弹时 mask 必须跟着向下扫，否则耳朵尖/呆毛会被剪成白色（§13.7）。

    mask 是静态轮廓，同时又是**绘制裁剪区**。压扁会把画面整体下移，
    轮廓最外沿（耳尖、呆毛）移进轮廓外的空白就被 setMask 直接剪掉——
    待机看不出来，一点就「被白色盖住」。
    """
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        base = pet.mask()
        probes = [
            QPoint(x, y)
            for y in range(0, pet.height(), 4)
            for x in range(0, pet.width(), 4)
            if base.contains(QPoint(x, y))
        ]
        assert probes, "轮廓不该是空的"

        pet.play_squash()
        pad = pet._mask_pad_down()
        assert pad > 0, "压扁动作必须要求 mask 下扫"
        squashed = pet.mask()

        # 轮廓上的每个点，下移 0..pad 都必须仍然能画出来
        missing = [
            p + QPoint(0, d)
            for p in probes
            for d in (1, pad // 2, pad)
            if p.y() + d < pet.height() and not squashed.contains(p + QPoint(0, d))
        ]
        assert not missing, f"压扁后轮廓下移的部分没被 mask 盖住：{missing[:3]}"

        # 动作做完必须还原，否则界面下方的空白会一直挡桌面点击
        pet._action = ""
        pet._apply_mask()
        assert pet.mask() == base, "动作结束 mask 必须还原成静态轮廓"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_pet_window_falls_back_to_static(data_root, qapp):
    """素材目录里只有 pet.png 时，行为必须和以前完全一致。"""
    from infra import paths
    from ui.pet_window import PetWindow

    Image.new("RGBA", (60, 80), (180, 200, 230, 255)).save(paths.pet_asset_dir() / "pet.png")
    assert not paths.pet_manifest_path().exists(), "这个用例要的是「没有 manifest」"

    pet = PetWindow(120)
    try:
        assert not pet.is_animated
        assert pet._aspect == pytest.approx(60 / 80)
        assert pet.width() < pet.height()
        pet.set_mode("talking")  # 静态模式不该崩
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 作息（睡 / 醒 / 走）
def _make_sleepable_anim(directory):
    """idle 带 blink（闭眼帧）+ procedural：睡着时窗口要切到这一帧。"""
    _make_anim(directory)
    _write_manifest(
        directory,
        {
            "idle": {
                "fps": 6,
                "loop": True,
                "procedural": True,
                "blink": 1,
                "frames": ["idle_00.png", "idle_01.png"],
            },
            "talk": {"fps": 8, "loop": True, "frames": ["talk_00.png", "talk_01.png"]},
        },
    )


def test_pet_falls_asleep_then_stretches_awake(data_root, qapp):
    """静置到阈值就闭眼趴下，碰一下带着伸懒腰醒过来（§13.10）。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_sleepable_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        assert pet._life.state == pet_life.AWAKE
        # 这个用例只验「睡 / 醒」：把随机小动作排到很后面，
        # 否则中途溜达一趟会让睡眠时刻后移，断言变成看运气。
        # 首睡阈值是 10 分钟，真等不现实，直接把睡意拨到差 0.1 秒。
        pet._life.next_action_in = 1e9
        pet._life.idle_t = pet_life.SLEEP_FIRST - 0.1

        for _ in range(3):
            pet._tick(0.2)
        assert pet._life.state == pet_life.SLEEPING, f"静置满 {pet_life.SLEEP_FIRST}s 该睡着了"
        assert pet._frame_index == 1, "睡着必须切到闭眼帧，不能还睁着眼"
        assert pet._mask_pad_down() == 0, "睡眠呼吸只缩 1%，不该动 mask"

        pet._on_activity()
        assert pet._life.state == pet_life.AWAKE, "碰一下就该醒"
        assert pet._action == "stretch", "醒来要伸懒腰，不能直接站着"
        assert pet._mask_pad_down() > 0, "伸懒腰压到 0.94，轮廓必须向下扫"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_life_disabled_blocks_sleeping(data_root, qapp):
    """讲解期间关掉作息：不许睡着，也不许自己挪位置。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_sleepable_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        pet.set_life_enabled(False)
        pet._life.next_action_in = 1e9
        pet._life.idle_t = pet_life.SLEEP_FIRST - 1.0  # 差一步就该睡
        x0 = pet.x()
        for _ in range(400):  # 200 秒
            pet._tick(0.5)
        assert pet._life.state == pet_life.AWAKE, "关掉作息后不许睡着"
        assert pet.x() == x0, "关掉作息后不许自己移动窗口"

        pet.set_life_enabled(True)
        assert pet._life.idle_t == 0.0, "恢复时要重新计时，不能立刻睡着"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 趴睡 / 走路帧接线
def _make_full_anim(directory):
    """idle(带 blink) + talk + sleep(单帧) + walk(6 帧)：第二批素材的结构。"""
    _make_sleepable_anim(directory)
    _write_frame(directory, "sleep_00.png", (5, 45, 75, 75))
    walk = []
    for i in range(6):
        name = f"walk_{i:02d}.png"
        _write_frame(directory, name, (10 + i, 8, 70, 75))
        walk.append(name)
    _write_manifest(
        directory,
        {
            "idle": {
                "fps": 6,
                "loop": True,
                "procedural": True,
                "blink": 1,
                "frames": ["idle_00.png", "idle_01.png"],
            },
            "talk": {"fps": 8, "loop": True, "frames": ["talk_00.png", "talk_01.png"]},
            "sleep": {"fps": 2, "loop": True, "procedural": True, "frames": ["sleep_00.png"]},
            "walk": {"fps": 12, "loop": True, "frames": walk},
        },
    )


# ---------------------------------------------------------------- 趴睡 / 走路帧接线
def _make_full_anim(directory):
    """idle(带 blink) + talk + sleep(单帧) + walk(6 帧)：第二批素材的结构。"""
    _make_sleepable_anim(directory)
    _write_frame(directory, "sleep_00.png", (5, 45, 75, 75))
    walk = []
    for i in range(6):
        name = f"walk_{i:02d}.png"
        _write_frame(directory, name, (10 + i, 8, 70, 75))
        walk.append(name)
    _write_manifest(
        directory,
        {
            "idle": {
                "fps": 6,
                "loop": True,
                "procedural": True,
                "blink": 1,
                "frames": ["idle_00.png", "idle_01.png"],
            },
            "talk": {"fps": 8, "loop": True, "frames": ["talk_00.png", "talk_01.png"]},
            "sleep": {"fps": 2, "loop": True, "procedural": True, "frames": ["sleep_00.png"]},
            "walk": {"fps": 12, "loop": True, "frames": walk},
        },
    )


def test_sleeping_switches_to_sleep_clip(data_root, qapp):
    """有趴睡素材时，睡着必须切到 sleep 这套，而不是「站着闭眼」。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        assert pet._clip == "idle"
        pet._life.next_action_in = 1e9
        pet._life.idle_t = pet_life.SLEEP_AFTER - 0.1
        for _ in range(3):
            pet._tick(0.2)

        assert pet._life.state == pet_life.SLEEPING
        assert pet._clip == "sleep", "睡着要换成趴睡那套帧"
        assert pet._frame_index == 0, "单帧 clip 恒为第 0 帧"

        # 碰一下：立刻回站立
        pet._on_activity()
        assert pet._clip == "idle"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_walking_switches_to_walk_clip_and_advances(data_root, qapp):
    """走起来要换成 6 帧的 walk，并且按 12fps 往前走。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        pet._life.next_action_in = 1e9
        pet._life._start_walk(1, (400.0, 400.0))  # 走一段远路，别几帧就走完
        assert pet._life.state == pet_life.WALKING

        pet._tick(0.05)  # 这一帧切 clip，_clip_t 归零
        assert pet._clip == "walk"
        first = pet._frame_index

        pet._tick(0.1)  # 12fps -> 0.1s 之后应该换帧
        assert pet._clip == "walk"
        assert pet._frame_index != first, "走路必须真的在换帧，不能定在第一帧"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_sleep_mask_shrinks_so_desktop_stays_clickable(data_root, qapp):
    """趴睡时上半身是空的，那块地方必须回到「点不到桌面」之外。

    mask 原来用全体帧并集：站着时头肩那一大片在趴睡时是空白，
    但仍然算「人物身上」，点击会被桌宠吃掉。改成按 clip 出轮廓后要恢复穿透。
    """
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        standing = pet.mask()
        pet._life.next_action_in = 1e9
        pet._life.idle_t = pet_life.SLEEP_AFTER - 0.1
        for _ in range(3):
            pet._tick(0.2)
        assert pet._clip == "sleep"
        lying = pet.mask()

        # 站立时有、趴睡时没有的点：说明轮廓真的跟着动作收小了
        probe = None
        for y in range(0, pet.height(), 2):
            for x in range(0, pet.width(), 2):
                q = QPoint(x, y)
                if standing.contains(q) and not lying.contains(q):
                    probe = q
                    break
            if probe is not None:
                break
        assert probe is not None, "趴睡轮廓没比站立小，上半身那片空白又会吃掉桌面点击"

        # 反过来：趴着的身体本身必须还能点到（点它=叫醒）
        assert lying.contains(QPoint(pet.width() // 2, pet.height() - 5))

        # 醒来要恢复成站立轮廓（伸懒腰期间会下扫轮廓，先让它播完再比）
        pet._on_activity()
        assert pet.mask().contains(probe), "醒来后头顶那片必须回到可点范围"
        pet._action = ""
        pet._apply_mask()
        # 换动作不再交叉淡入 → 画面里只有当前这套素材，轮廓也立刻切过去，
        # 不需要等"旧姿势淡完"（以前要并集，是因为旧帧还在淡出）。
        assert pet.mask() == standing, "站起来后轮廓必须立刻收回站立那套"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 表情 / 自言自语
def _add_clip(directory, name, frame_names, fps=4):
    """往已写好的 manifest 里追加一套 clip（模拟第三批/第四批素材到位）。"""
    path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["states"][name] = {"fps": fps, "loop": False, "frames": frame_names}
    path.write_text(json.dumps(data), encoding="utf-8")


def test_expression_uses_its_own_clip_then_returns_to_idle(data_root, qapp):
    """表情帧到位后：点一下能切到 happy，播完自己回 idle。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _write_frame(paths.pet_anim_dir(), "happy_00.png", (12, 10, 72, 74))
    _add_clip(paths.pet_anim_dir(), "happy", ["happy_00.png"])

    pet = PetWindow(120)
    try:
        assert pet._clip == "idle"
        assert pet.play_expression("happy") is True
        assert pet._clip == "happy", "有表情帧就该真的换过去"

        pet._tick(0.5)
        assert pet._clip == "happy", "还没到时间，不能提前收"

        pet._tick(1.4)  # 0.5+1.4 已过 EXPRESSION_HOLD["happy"] = 1.8s
        assert pet._clip == "idle", "表情播完要回待机"
        assert pet._expression == ""
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_missing_expression_changes_nothing(data_root, qapp):
    """素材还没到时不假装换表情（否则会白重算 mask、还看不出变化）。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        before = pet.mask()
        assert pet.play_expression("shy") is False
        assert pet._expression == ""
        assert pet._clip == "idle"
        assert pet.mask() == before
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_mutter_plays_its_own_clip_without_talking_mode(data_root, qapp):
    """「自言自语」现在有独立素材段：播它，但不进说话模式、不冒气泡。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_pose(paths.pet_anim_dir(), "mutter")
    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "mutter")]))
        assert pet._clip == "mutter", "自言自语要有自己的素材段"
        assert pet._mode == "idle", "不能进 talking，否则气泡和讲解逻辑会打架"

        pet._tick(2.0)
        assert pet._clip == "idle"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_expression_is_blocked_while_sleeping(data_root, qapp):
    """睡着不做表情：先叫醒再说，否则会出现「趴着笑」。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _write_frame(paths.pet_anim_dir(), "happy_00.png", (12, 10, 72, 74))
    _add_clip(paths.pet_anim_dir(), "happy", ["happy_00.png"])

    pet = PetWindow(120)
    try:
        pet._life.idle_t = pet_life.SLEEP_FIRST - 0.1
        pet._life.next_action_in = 1e9
        for _ in range(3):
            pet._tick(0.2)
        assert pet._life.state == pet_life.SLEEPING

        assert pet.play_expression("happy") is False
        assert pet._clip == "sleep"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_lookup_is_strict_and_follows_aliases(data_root, qapp):
    """lookup 不能像 resolve 那样退回 idle，否则「没有素材」会被当成有。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _write_frame(paths.pet_anim_dir(), "surprise_00.png", (12, 10, 72, 74))
    _add_clip(paths.pet_anim_dir(), "surprise", ["surprise_00.png"])

    pet = PetWindow(120)
    try:
        anim = pet._anim
        assert anim.lookup("surprised") == "surprise", "界面说 surprised，素材叫 surprise"
        assert anim.lookup("walking") == "walk"
        assert anim.lookup("shy") is None, "缺素材必须返回 None"
        assert anim.resolve("shy") == "idle", "resolve 仍然兜底到 idle"

        assert pet.play_expression("surprised") is True
        assert pet._clip == "surprise"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_doze_clip_replaces_procedural_nod(data_root, qapp):
    """有 doze 素材就播它（闭眼低头），不要再叠程序化点头。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    for i in range(3):
        _write_frame(paths.pet_anim_dir(), f"doze_{i:02d}.png", (12, 10, 72, 74))
    _add_clip(paths.pet_anim_dir(), "doze", [f"doze_{i:02d}.png" for i in range(3)])

    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "nod", 1.7)]))
        assert pet._clip == "doze"
        assert pet._action == "", "有素材就别再点头了，两个叠在一起会抖"
        assert pet._mask_pad_down() == 0, "打盹是表情不是压扁，不该动 mask"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_nod_still_works_without_drowsy_clip(data_root, qapp):
    """老素材目录没有 drowsy 时，退回程序化点头，不能什么都不做。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "nod")]))
        assert pet._clip == "idle"
        assert pet._action == "nod"
        assert pet._mask_pad_down() > 0, "点头压 5%，轮廓要跟着下扫"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 姿势（sit）与四层调度的接线
def _add_pose(directory, name="swing"):
    """加一套姿势素材（2 帧 + blink=1），和真素材的 manifest 一致。"""
    for i in range(2):
        _write_frame(directory, f"{name}_{i:02d}.png", (6, 40, 74, 75))
    path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["states"][name] = {
        "fps": 4,
        "loop": True,
        "procedural": True,
        "blink": 1,
        "frames": [f"{name}_00.png", f"{name}_01.png"],
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    path.write_text(json.dumps(data), encoding="utf-8")


def test_pose_squashes_on_the_way_in_and_stretches_on_the_way_out(data_root, qapp):
    """换姿势不能硬切：坐下（现在是荡秋千）要压一下，站起来要拉一下。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_pose(paths.pet_anim_dir(), "swing")

    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "swing", 2.0)]))
        assert pet._clip == "swing"
        assert pet._action == "squash", "坐下那一瞬要压扁，否则像被瞬移"

        pet._tick(2.1)  # 坐满 2 秒（用事件给的时长，不读 EXPRESSION_HOLD）
        assert pet._clip == "idle"
        assert pet._action == "stretch", "站起来要拉一下"
        assert pet._expression == ""
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_walking_drops_a_pose_instead_of_sliding_sitting(data_root, qapp):
    """坐着被 shuffle 带走时，必须先结束坐姿——否则是「平移的坐姿」。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_pose(paths.pet_anim_dir(), "swing")

    pet = PetWindow(120)
    try:
        pet.play_expression("swing", 30.0)
        assert pet._clip == "swing"

        pet._life._start_walk(1, (40.0, 40.0))
        pet._sync_clip()
        assert pet._clip == "walk", "走路优先级高过姿势"
        assert pet._expression == "", "坐姿要被丢掉，不然走完又会坐回去"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_life_off_stands_up_before_presentation(data_root, qapp):
    """开讲前必须站起来：坐着滑到锚点上很难看（§10 第 6 条）。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_pose(paths.pet_anim_dir(), "swing")

    pet = PetWindow(120)
    try:
        pet.play_expression("swing", 30.0)
        assert pet._clip == "swing"
        pet.set_life_enabled(False)
        assert pet._clip == "idle", "关掉自主行为时要先把姿势收掉"
        assert pet._expression == ""
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_multi_frame_action_is_held_for_its_own_length(data_root, qapp):
    """抖耳朵 2 帧 @10fps：播完 0.4 秒就该回待机，不能按单帧表情的 2 秒算。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    for i in range(2):
        _write_frame(paths.pet_anim_dir(), f"ear_twitch_{i:02d}.png", (12, 10, 72, 74))
    _add_clip(
        paths.pet_anim_dir(),
        "ear_twitch",
        ["ear_twitch_00.png", "ear_twitch_01.png"],
        fps=10,
    )

    pet = PetWindow(120)
    try:
        assert pet.play_expression("ear_twitch") is True
        assert pet._clip == "ear_twitch"
        pet._tick(0.5)  # 2 帧 / 10fps + 0.2 = 0.4s
        assert pet._clip == "idle"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 第五批：转身 / 摇摆 / 蒲公英
def _add_loop_clip(directory, name, n, fps):
    """追加一套循环动作（groove / turn 这类）。"""
    frames = []
    for i in range(n):
        f = f"{name}_{i:02d}.png"
        _write_frame(directory, f, (10 + i % 3, 8, 70, 75))
        frames.append(f)
    path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["states"][name] = {"fps": fps, "loop": True, "frames": frames}
    path.write_text(json.dumps(data), encoding="utf-8")


def test_turn_plays_one_lap_then_returns_to_idle(data_root, qapp):
    """转身：播满一圈（事件给的时长）就回待机，不能一直转下去。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_loop_clip(paths.pet_anim_dir(), "turn", 6, 12)

    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "turn", 0.5)]))
        assert pet._clip == "turn"
        assert pet._action == "", "转身不能压扁：它首帧就是 idle 本体"
        pet._tick(0.6)
        assert pet._clip == "idle"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_loop_pose_squashes_in_and_stretches_out(data_root, qapp):
    """摇摆/蒲公英是「换姿势」：进出要有压扁/拉伸，和坐下同一套。"""
    from infra import paths
    from ui import pet_life
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_loop_clip(paths.pet_anim_dir(), "groove", 4, 10)

    pet = PetWindow(120)
    try:
        pet._advance_life(pet_life.Tick(events=[pet_life.Event("action", "groove", 0.8)]))
        assert pet._clip == "groove"
        assert pet._action == "squash", "进场要压一下，遮住「换了张画」"
        pet._tick(0.9)
        assert pet._clip == "idle"
        assert pet._action == "stretch", "出场拉一下再回待机"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_patting_stops_a_dance(data_root, qapp):
    """正在摇摆时被点一下要收掉，不能一边被摸头一边继续摇。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_full_anim(paths.pet_anim_dir())
    _add_loop_clip(paths.pet_anim_dir(), "groove", 4, 10)

    pet = PetWindow(120)
    try:
        pet.play_expression("groove", 5.0)
        assert pet._clip == "groove"
        pet._on_activity()
        assert pet._expression == ""
        assert pet._clip == "idle"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 叠化（去僵硬）
def _add_motion_clip(directory, name, boxes, fps=8, **extra):
    """按给定方框造一套多帧动作，用来控制「运动量」大小。"""
    frames = []
    for i, box in enumerate(boxes):
        f = f"{name}_{i:02d}.png"
        _write_frame(directory, f, box)
        frames.append(f)
    path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    spec = {"fps": fps, "loop": True, "frames": frames}
    spec.update(extra)
    data["states"][name] = spec
    path.write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------- 叠化（去僵硬）
def _add_motion_clip(directory, name, boxes, fps=8, **extra):
    """按给定方框造一套多帧动作，用来控制「运动量」大小。"""
    frames = []
    for i, box in enumerate(boxes):
        f = f"{name}_{i:02d}.png"
        _write_frame(directory, f, box)
        frames.append(f)
    path = directory / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    spec = {"fps": fps, "loop": True, "frames": frames}
    spec.update(extra)
    data["states"][name] = spec
    path.write_text(json.dumps(data), encoding="utf-8")


def test_blend_weight_drops_as_frame_motion_grows(data_root):
    """动得越少叠得越满：几乎不动的能整段叠化，换姿势的只叠一点点（免得双影）。"""
    from infra import paths
    from ui import pet_anim

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    _add_motion_clip(directory, "tiny", [(10, 10, 70, 75), (10, 10, 71, 75)])
    _add_motion_clip(directory, "huge", [(10, 10, 70, 75), (55, 55, 78, 78)])
    anim = pet_anim.PetAnim.load(directory)

    # 「1px 位移」在 48px 缩略图上也不算零运动，所以只断言落在高区间
    assert anim.clips["tiny"].blend > 0.7
    assert anim.clips["huge"].blend == pytest.approx(pet_anim.BLEND_MIN)
    assert anim.clips["tiny"].blend > anim.clips["huge"].blend


def test_procedural_clip_never_blends(data_root):
    """procedural 的 clip 只走首帧，叠化没有意义，还会和程序化呼吸打架。"""
    from infra import paths
    from ui import pet_anim

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    anim = pet_anim.PetAnim.load(directory)
    assert anim.clips["idle"].procedural
    assert anim.clips["idle"].blend == 0.0


def test_manifest_can_override_blend(data_root):
    """想把某套动作改成纯硬切 / 强制叠满，直接写 manifest 的 blend。"""
    from infra import paths
    from ui import pet_anim

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    _add_motion_clip(directory, "off", [(10, 10, 70, 75), (55, 55, 78, 78)], blend=0)
    _add_motion_clip(directory, "full", [(10, 10, 70, 75), (55, 55, 78, 78)], blend=1)
    anim = pet_anim.PetAnim.load(directory)
    assert anim.clips["off"].blend == 0.0
    assert anim.clips["full"].blend == 1.0


def test_mix_draws_new_frame_opaque_and_old_faded(data_root, qapp):
    """叠化的层次顺序：新帧满不透明先画，旧帧按 (1-mix) 压上去。

    反过来的话，只有旧帧覆盖的地方（比如站姿的肩膀）整段都是半透明的。
    """
    from infra import paths
    from ui.pet_window import PetWindow

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    pet = PetWindow(120)
    try:
        assert pet._render_layers() == ((pet._pixmap, 1.0),), "平时只画一层"

        old = pet._pixmap
        pet._mix_from = old
        pet._mix = 0.4
        layers = pet._render_layers()
        assert len(layers) == 2
        assert layers[0][0].cacheKey() == pet._pixmap.cacheKey(), "新帧在下层"
        assert layers[0][1] == 1.0, "新帧必须满不透明，否则整只发白"
        assert layers[1][0].cacheKey() == old.cacheKey(), "旧帧在上层"
        assert layers[1][1] == pytest.approx(0.6)
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_clip_switch_lands_with_offset_instead_of_crossfading(data_root, qapp):
    """换动作只做 2px 落位，**不交叉淡入**。

    交叉淡入看着更"顺"，但两套姿势的轮廓本来就不重合：按任何比例混合都会
    留下双轮廓，中间几帧就是「边缘发虚、有拉伸感」（用户实际报的问题）。
    现在只位移、不混合，所以任何时刻画面里都只有当前这一帧。
    """
    from infra import paths
    from ui.pet_window import ENTER_DY, ENTER_SEC, PetWindow

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    _add_pose(directory, "swing")

    pet = PetWindow(120)
    try:
        pet.play_expression("swing", 3.0)
        assert pet._clip == "swing"
        # 只有一层，而且画的就是当前帧本身（没有合成图 → 不可能有重影）
        layers = pet._render_layers()
        assert len(layers) == 1
        assert layers[0][0].cacheKey() == pet._pixmap.cacheKey()
        # 落位从下往上收：起始有位移，结束后归零
        pet._enter_t = 0.0
        pet._enter_on = True
        assert pet._enter_offset() < 0.0, "落位起点应偏上，再落回 0"
        pet._enter_t = ENTER_SEC / 2
        assert -ENTER_DY < pet._enter_offset() < 0.0
        for _ in range(10):
            pet._tick(0.03)  # 0.3s > ENTER_SEC
        assert not pet._enter_on
        assert pet._enter_offset() == 0.0
        assert len(pet._render_layers()) == 1
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_clip_switch_does_not_grow_the_silhouette(data_root, qapp):
    """切换过渡期的不透明面积不能超过两侧任一帧 —— 超了就是双轮廓（拖影）。

    这是「发虚」最直接的量化判据：混合两套姿势时，alpha 取并集，
    面积会比任何单帧都大；只位移不混合则恒等于其中一帧。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap

    from infra import paths
    from ui.pet_window import PetWindow

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    _add_pose(directory, "swing")

    def opaque(pet) -> int:
        canvas = QPixmap(pet.size())
        canvas.fill(Qt.transparent)
        pet.render(canvas)
        img = canvas.toImage()
        return sum(
            1
            for y in range(img.height())
            for x in range(img.width())
            if img.pixelColor(x, y).alpha() > 8
        )

    pet = PetWindow(120)
    try:
        pet._render_timer.stop()
        for _ in range(6):
            pet._tick(0.03)
        before = opaque(pet)
        pet.play_expression("swing", 3.0)
        after = opaque(pet)  # 新姿势的第一帧（落位刚开始）
        peak = 0
        for _ in range(6):
            pet._tick(0.03)
            peak = max(peak, opaque(pet))
        limit = max(before, after) * 1.02
        assert peak <= limit, f"过渡期轮廓外扩（{peak} > {limit:.0f}），说明两帧叠在一起了"
    finally:
        pet._render_timer.stop()
        pet.hide()


def test_switch_never_washes_the_character_out(data_root, qapp):
    """切换中途角色主体必须还是实心（alpha 255）。

    以前用「两层都调不透明度」做淡入时，整只在中途会变成 75% 透明，
    浅色桌面上看起来就是一闪发白。现在过渡只位移、不改不透明度。
    """
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap

    from infra import paths
    from ui.pet_window import PetWindow

    directory = paths.pet_anim_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _make_full_anim(directory)
    _add_pose(directory, "swing")

    pet = PetWindow(120)
    try:
        pet.play_expression("swing", 3.0)
        worst = 255
        for _ in range(4):
            pet._tick(0.04)
            canvas = QPixmap(pet.size())
            canvas.fill(Qt.transparent)
            pet.render(canvas)
            img = canvas.toImage()
            # 取人物密集的中间区域，看最大 alpha
            block = img.copy(
                img.width() // 3, img.height() // 3, img.width() // 3, img.height() // 3
            )
            top = 0
            for y in range(block.height()):
                for x in range(block.width()):
                    top = max(top, block.pixelColor(x, y).alpha())
            worst = min(worst, top)
        assert worst == 255, f"切换中途角色变透明了（最低 {worst}/255）"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 素材包（schema 2）
def _make_pack(directory, counts, size=(40, 36)):
    """造一个「已规范化」素材包：每段一个子目录 + mask.png。"""
    (directory / "clips").mkdir(parents=True, exist_ok=True)
    states = {}
    for name, n in counts.items():
        d = directory / "clips" / name
        d.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            im = Image.new("RGBA", size, (0, 0, 0, 0))
            ImageDraw.Draw(im).rectangle((4 + i, 4, 24 + i, 28), fill=(60, 120, 200, 255))
            im.save(d / f"{i:04d}.png")
        mask = Image.new("RGBA", size, (255, 255, 255, 0))
        mask.putalpha(Image.new("L", size, 255))
        mask.save(d / "mask.png")
        states[name] = {"dir": f"clips/{name}", "count": n, "fps": 24, "loop": True, "blend": 0.85}
    (directory / "manifest.json").write_text(
        json.dumps({"schema": 2, "prepared": True, "frame_size": list(size), "states": states},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return states


def test_pack_loads_metadata_only(tmp_path):
    """读清单不读图：启动时只拿到帧数，帧还没进内存。"""
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 5, "walk": 3})
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert len(anim.clips) == 2
    assert len(anim.clips["idle"]) == 5, "没加载也要知道有多少帧（作息要算时长）"
    assert anim.clips["walk"].frames == []
    assert anim.width == 40 and anim.height == 36


def test_pack_ensure_loads_frames_and_mask(tmp_path):
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 5, "walk": 3})
    anim = PetAnim.load(tmp_path)
    clip = anim.ensure("walk")
    assert clip is not None and len(clip.frames) == 3
    mask = anim.mask_for("walk")
    assert not mask.isNull() and mask.size().width() == 40


def test_pack_keeps_only_n_clips(tmp_path):
    """最多驻留 keep 段：切到新的就放掉最旧的，否则 109 段素材会吃光内存。

    `idle` 例外 —— 每演完一个动作都要回到它，踢掉等于每次都重读 120 帧。
    """
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 2, "walk": 2, "groove": 2, "play": 2})
    anim = PetAnim.load(tmp_path)
    anim.keep = 2
    anim.ensure("idle")
    anim.ensure("walk")
    assert anim.clips["idle"].frames and anim.clips["walk"].frames
    anim.ensure("groove")
    assert anim.clips["groove"].frames
    assert not anim.clips["walk"].frames, "最久没用的那段要放掉"
    assert anim.clips["idle"].frames, "idle 不能被踢：回去一次就要重读 120 帧"
    anim.ensure("play")
    assert anim.clips["play"].frames
    assert anim.clips["idle"].frames and not anim.clips["groove"].frames


def test_pack_ignores_mask_file_when_counting(tmp_path):
    """mask.png 不是帧，不能被算进帧数（否则动作末尾会少一帧 / 多播一帧空白）。"""
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 4})
    anim = PetAnim.load(tmp_path)
    assert len(anim.clips["idle"]) == 4
    anim.ensure("idle")
    assert len(anim.clips["idle"].frames) == 4


# ---------------------------------------------------------------- 素材包（schema 2）
def _make_pack(directory, counts, size=(40, 36)):
    """造一个「已规范化」素材包：每段一个子目录 + mask.png。"""
    (directory / "clips").mkdir(parents=True, exist_ok=True)
    states = {}
    for name, n in counts.items():
        d = directory / "clips" / name
        d.mkdir(parents=True, exist_ok=True)
        for i in range(n):
            im = Image.new("RGBA", size, (0, 0, 0, 0))
            ImageDraw.Draw(im).rectangle((4 + i, 4, 24 + i, 28), fill=(60, 120, 200, 255))
            im.save(d / f"{i:04d}.png")
        mask = Image.new("RGBA", size, (255, 255, 255, 0))
        mask.putalpha(Image.new("L", size, 255))
        mask.save(d / "mask.png")
        states[name] = {"dir": f"clips/{name}", "count": n, "fps": 24, "loop": True, "blend": 0.85}
    (directory / "manifest.json").write_text(
        json.dumps({"schema": 2, "prepared": True, "frame_size": list(size), "states": states},
                   ensure_ascii=False),
        encoding="utf-8",
    )
    return states


def test_pack_loads_metadata_only(tmp_path):
    """读清单不读图：启动时只拿到帧数，帧还没进内存。"""
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 5, "walk": 3})
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert len(anim.clips) == 2
    assert len(anim.clips["idle"]) == 5, "没加载也要知道有多少帧（作息要算时长）"
    assert anim.clips["walk"].frames == []
    assert anim.width == 40 and anim.height == 36


def test_pack_ensure_loads_frames_and_mask(tmp_path):
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 5, "walk": 3})
    anim = PetAnim.load(tmp_path)
    clip = anim.ensure("walk")
    assert clip is not None and len(clip.frames) == 3
    mask = anim.mask_for("walk")
    assert not mask.isNull() and mask.size().width() == 40


def test_pack_keeps_only_n_clips(tmp_path):
    """最多驻留 keep 段：切到新的就放掉最旧的，否则 109 段素材会吃光内存。

    `idle` 例外 —— 每演完一个动作都要回到它，踢掉等于每次都重读 120 帧。
    """
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 2, "walk": 2, "groove": 2, "play": 2})
    anim = PetAnim.load(tmp_path)
    anim.keep = 2
    anim.ensure("idle")
    anim.ensure("walk")
    assert anim.clips["idle"].frames and anim.clips["walk"].frames
    anim.ensure("groove")
    assert anim.clips["groove"].frames
    assert not anim.clips["walk"].frames, "最久没用的那段要放掉"
    assert anim.clips["idle"].frames, "idle 不能被踢：回去一次就要重读 120 帧"
    anim.ensure("play")
    assert anim.clips["play"].frames
    assert anim.clips["idle"].frames and not anim.clips["groove"].frames


def test_pack_ignores_mask_file_when_counting(tmp_path):
    """mask.png 不是帧，不能被算进帧数（否则动作末尾会少一帧 / 多播一帧空白）。"""
    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 4})
    anim = PetAnim.load(tmp_path)
    assert len(anim.clips["idle"]) == 4
    anim.ensure("idle")
    assert len(anim.clips["idle"].frames) == 4


# ------------------------------------------------------------ 渲染节拍
def test_render_rate_must_match_asset_fps(data_root, qapp):
    """渲染拍必须和素材帧率一致，否则每 5 拍就会有一帧多显示一拍。

    30fps 渲染 + 24fps 素材 = 5:4 pulldown：`33 33 33 33 67ms` 循环。
    那一下 67ms 的停留，在转头、叹气这种大幅动作里会被读成「画面定住再跳」，
    也就是用户报的「拖影 / 多轮廓」。改成 24 之后每拍正好前进一帧。
    """
    from infra import paths
    from ui.pet_window import RENDER_FPS, PetWindow

    assert RENDER_FPS == 24, "要改这个值必须同时给素材补帧，不能单独调"

    _make_pack(paths.pet_anim_dir(), {"turn24": 60})  # _make_pack 写的是 24fps
    pet = PetWindow(120)
    try:
        pet._render_timer.stop()
        pet._clip = "turn24"
        pet._clip_t = 0.0
        pet._frame_index = 0
        pet._enter_on = False
        pet._refresh_frame()

        seq = []
        for _ in range(48):
            pet._tick(1 / RENDER_FPS)
            seq.append(pet._frame_index)
        steps = [seq[i + 1] - seq[i] for i in range(len(seq) - 1)]
        assert all(s == 1 for s in steps), f"帧号不是每拍 +1：{steps}"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ------------------------------------------------------------ 渲染节拍
def test_render_rate_must_match_asset_fps(data_root, qapp):
    """渲染拍必须和素材帧率一致，否则每 5 拍就会有一帧多显示一拍。

    30fps 渲染 + 24fps 素材 = 5:4 pulldown：`33 33 33 33 67ms` 循环。
    那一下 67ms 的停留，在转头、叹气这种大幅动作里会被读成「画面定住再跳」，
    也就是用户报的「拖影 / 多轮廓」。改成 24 之后每拍正好前进一帧。
    """
    from infra import paths
    from ui.pet_window import RENDER_FPS, PetWindow

    assert RENDER_FPS == 24, "要改这个值必须同时给素材补帧，不能单独调"

    _make_pack(paths.pet_anim_dir(), {"turn24": 60})  # _make_pack 写的是 24fps
    pet = PetWindow(120)
    try:
        pet._render_timer.stop()
        pet._clip = "turn24"
        pet._clip_t = 0.0
        pet._frame_index = 0
        pet._enter_on = False
        pet._refresh_frame()

        seq = []
        for _ in range(48):
            pet._tick(1 / RENDER_FPS)
            seq.append(pet._frame_index)
        steps = [seq[i + 1] - seq[i] for i in range(len(seq) - 1)]
        assert all(s == 1 for s in steps), f"帧号不是每拍 +1：{steps}"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ------------------------------------------------------------ 切换不阻塞
def test_request_returns_false_until_frames_are_ready(tmp_path):
    """`request()` 第一次只提交后台任务，不返回帧；就绪后才返回 True。

    这是「切动作不卡主线程」的基础契约：窗口每拍问一次，没就绪就继续播当前动作。
    同步解码实测最慢 111ms（idle -> look_around），卡的就是那一下。
    """
    import time

    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 4, "swing": 6})
    anim = PetAnim.load(tmp_path)
    assert anim.request("swing") is False, "第一次调用把任务丢进线程池就返回"
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if anim.request("swing"):
            break
        time.sleep(0.01)
    assert len(anim.clips["swing"].frames) == 6, "最终必须把 6 帧都读进来"


def test_window_keeps_current_clip_while_next_one_loads(data_root, qapp):
    """目标素材还在解码时，窗口必须继续播当前动作，而不是站着等。"""
    from infra import paths
    from ui.pet_window import PetWindow

    _make_pack(paths.pet_anim_dir(), {"idle": 4, "swing": 6})
    pet = PetWindow(120)
    try:
        pet._render_timer.stop()
        assert pet._clip == "idle"
        pet._anim.request = lambda name, size=None: False  # 永远"还在解码"
        pet._expression = "swing"
        pet._expression_until = 1e9
        pet._sync_clip()
        assert pet._clip == "idle", "没就绪就切过去，等于在切换那一帧卡住"
        assert pet._clip_wait == 1
        pet._sync_clip()
        assert pet._clip_wait == 2
    finally:
        pet._render_timer.stop()
        pet.hide()


# ------------------------------------------------------------ 切换不阻塞
def test_request_returns_false_until_frames_are_ready(tmp_path):
    """`request()` 第一次只提交后台任务，不返回帧；就绪后才返回 True。

    这是「切动作不卡主线程」的基础契约：窗口每拍问一次，没就绪就继续播当前动作。
    同步解码实测最慢 111ms（idle -> look_around），卡的就是那一下。
    """
    import time

    from ui.pet_anim import PetAnim

    _make_pack(tmp_path, {"idle": 4, "swing": 6})
    anim = PetAnim.load(tmp_path)
    assert anim.request("swing") is False, "第一次调用把任务丢进线程池就返回"
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if anim.request("swing"):
            break
        time.sleep(0.01)
    assert len(anim.clips["swing"].frames) == 6, "最终必须把 6 帧都读进来"


def test_window_keeps_current_clip_while_next_one_loads(data_root, qapp):
    """目标素材还在解码时，窗口必须继续播当前动作，而不是站着等。"""
    from infra import paths
    from ui.pet_window import PetWindow

    _make_pack(paths.pet_anim_dir(), {"idle": 4, "swing": 6})
    pet = PetWindow(120)
    try:
        pet._render_timer.stop()
        assert pet._clip == "idle"
        pet._anim.request = lambda name, size=None: False  # 永远"还在解码"
        pet._expression = "swing"
        pet._expression_until = 1e9
        pet._sync_clip()
        assert pet._clip == "idle", "没就绪就切过去，等于在切换那一帧卡住"
        assert pet._clip_wait == 1
        pet._sync_clip()
        assert pet._clip_wait == 2
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 讲解动作接线
def _make_speech_anim(directory):
    """idle / talk_idle / point_side 各一帧：验讲解模式的优先级。"""
    for name in ("idle", "tidle", "point"):
        _write_frame(directory, f"{name}_00.png", (12, 12, 68, 68))
    _write_manifest(
        directory,
        {
            "idle": {"fps": 6, "loop": True, "frames": ["idle_00.png"]},
            "talk_idle": {"fps": 8, "loop": True, "frames": ["tidle_00.png"]},
            "point_side": {"fps": 8, "loop": False, "frames": ["point_00.png"]},
        },
    )


def test_talk_idle_wins_over_legacy_talk(tmp_path):
    """讲解用 talk_idle；老素材包只有 talk 时仍要能兜底（别一路掉到 idle）。"""
    from ui.pet_anim import PetAnim

    _write_frame(tmp_path, "idle_00.png", (10, 10, 30, 30))
    _write_frame(tmp_path, "talk_00.png", (10, 10, 30, 30))
    _write_frame(tmp_path, "tidle_00.png", (10, 10, 30, 30))
    _write_manifest(
        tmp_path,
        {
            "idle": {"fps": 6, "loop": True, "frames": ["idle_00.png"]},
            "talk": {"fps": 8, "loop": True, "frames": ["talk_00.png"]},
            "talk_idle": {"fps": 8, "loop": True, "frames": ["tidle_00.png"]},
        },
    )
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert anim.resolve("talking") == "talk_idle"
    assert anim.resolve("speaking") == "talk_idle"


def test_legacy_talk_still_resolves(tmp_path):
    """没有 talk_idle 的老包：talking 必须还是 talk。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path)
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert anim.resolve("talking") == "talk"


def test_gesture_beats_talking(data_root, qapp):
    """手势要压过「正在说话」：一边 talk_idle 一边抬手去指，到点自动落回 talk_idle。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_speech_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        pet.set_mode("talking")
        assert pet._clip == "talk_idle", "说话模式要播 talk_idle"

        assert pet.play_gesture("point_side", hold=0.4) is True
        assert pet._clip == "point_side", "手势必须压过说话"

        for _ in range(8):  # 0.8s > hold
            pet._tick(0.1)
        assert pet._gesture == "", "到点要清掉手势"
        assert pet._clip == "talk_idle", "手势结束要落回说话，而不是待机"

        pet.set_mode("listening")
        assert pet._clip == "idle", "没有 listen_wait 时退回 idle，不能空窗"
    finally:
        pet._render_timer.stop()
        pet.hide()


# ---------------------------------------------------------------- 讲解动作接线
def _make_speech_anim(directory):
    """idle / talk_idle / point_side 各一帧：验讲解模式的优先级。"""
    for name in ("idle", "tidle", "point"):
        _write_frame(directory, f"{name}_00.png", (12, 12, 68, 68))
    _write_manifest(
        directory,
        {
            "idle": {"fps": 6, "loop": True, "frames": ["idle_00.png"]},
            "talk_idle": {"fps": 8, "loop": True, "frames": ["tidle_00.png"]},
            "point_side": {"fps": 8, "loop": False, "frames": ["point_00.png"]},
        },
    )


def test_talk_idle_wins_over_legacy_talk(tmp_path):
    """讲解用 talk_idle；老素材包只有 talk 时仍要能兜底（别一路掉到 idle）。"""
    from ui.pet_anim import PetAnim

    _write_frame(tmp_path, "idle_00.png", (10, 10, 30, 30))
    _write_frame(tmp_path, "talk_00.png", (10, 10, 30, 30))
    _write_frame(tmp_path, "tidle_00.png", (10, 10, 30, 30))
    _write_manifest(
        tmp_path,
        {
            "idle": {"fps": 6, "loop": True, "frames": ["idle_00.png"]},
            "talk": {"fps": 8, "loop": True, "frames": ["talk_00.png"]},
            "talk_idle": {"fps": 8, "loop": True, "frames": ["tidle_00.png"]},
        },
    )
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert anim.resolve("talking") == "talk_idle"
    assert anim.resolve("speaking") == "talk_idle"


def test_legacy_talk_still_resolves(tmp_path):
    """没有 talk_idle 的老包：talking 必须还是 talk。"""
    from ui.pet_anim import PetAnim

    _make_anim(tmp_path)
    anim = PetAnim.load(tmp_path)
    assert anim is not None
    assert anim.resolve("talking") == "talk"


def test_gesture_beats_talking(data_root, qapp):
    """手势要压过「正在说话」：一边 talk_idle 一边抬手去指，到点自动落回 talk_idle。"""
    from infra import paths
    from ui.pet_window import PetWindow

    paths.pet_anim_dir().mkdir(parents=True, exist_ok=True)
    _make_speech_anim(paths.pet_anim_dir())
    pet = PetWindow(120)
    try:
        pet.set_mode("talking")
        assert pet._clip == "talk_idle", "说话模式要播 talk_idle"

        assert pet.play_gesture("point_side", hold=0.4) is True
        assert pet._clip == "point_side", "手势必须压过说话"

        for _ in range(8):  # 0.8s > hold
            pet._tick(0.1)
        assert pet._gesture == "", "到点要清掉手势"
        assert pet._clip == "talk_idle", "手势结束要落回说话，而不是待机"

        pet.set_mode("listening")
        assert pet._clip == "idle", "没有 listen_wait 时退回 idle，不能空窗"
    finally:
        pet._render_timer.stop()
        pet.hide()
