"""把用户提供的形象图处理成透明底 PNG，供 PetWindow 使用。

    python scripts/prepare_pet_asset.py <输入图> [输出路径] [--height 600] [--thresh 30]

做法：从四边向内做**连通**的白色漫水填充再掏空。
为什么不用「所有白色像素都透明」：围裙、头饰、眼睛高光也是白的，
一刀切会把人物掏成筛子。只掏和画布边缘连通的那片背景。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter


def remove_white_background(img: Image.Image, thresh: int = 30, edge_pad: int = 2) -> Image.Image:
    img = img.convert("RGBA")
    w, h = img.size

    # 沿四条边每隔几像素取一个种子，避免单个角上有噪点就漏填
    seeds = []
    for x in range(0, w, 8):
        seeds.append((x, 0))
        seeds.append((x, h - 1))
    for y in range(0, h, 8):
        seeds.append((0, y))
        seeds.append((w - 1, y))

    px = img.load()
    filled = 0
    for seed in seeds:
        r, g, b, a = px[seed]
        if a == 0 or min(r, g, b) < 255 - thresh:
            continue  # 已经不是白的，跳过
        ImageDraw.floodfill(img, seed, (0, 0, 0, 0), thresh=thresh)
        filled += 1

    # 去掉 1px 白色描边（JPEG 压缩会在边缘留一圈半透明白），再轻微羽化
    alpha = img.getchannel("A")
    alpha = alpha.filter(ImageFilter.MinFilter(3))
    alpha = alpha.filter(ImageFilter.GaussianBlur(0.6))
    img.putalpha(alpha)

    bbox = alpha.getbbox()
    if bbox:
        # 留 2% 余量，避免裁到发梢
        pad_x = int((bbox[2] - bbox[0]) * 0.02)
        pad_y = int((bbox[3] - bbox[1]) * 0.02)
        bbox = (
            max(0, bbox[0] - pad_x),
            max(0, bbox[1] - pad_y),
            min(w, bbox[2] + pad_x),
            min(h, bbox[3] + pad_y),
        )
        img = img.crop(bbox)
    return img


def preview(img: Image.Image, out: Path) -> None:
    """棋盘底预览，用来肉眼确认边缘干净、内部没被掏空。"""
    tile = 16
    board = Image.new("RGBA", img.size, (255, 255, 255, 255))
    d = ImageDraw.Draw(board)
    for y in range(0, img.height, tile):
        for x in range(0, img.width, tile):
            if (x // tile + y // tile) % 2 == 0:
                d.rectangle([x, y, x + tile - 1, y + tile - 1], fill=(205, 210, 216, 255))
    board.alpha_composite(img)
    board.convert("RGB").save(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("source")
    ap.add_argument("output", nargs="?", default="assets/pet/pet.png")
    ap.add_argument("--height", type=int, default=600, help="输出图高度（像素），按比例缩放")
    ap.add_argument("--thresh", type=int, default=30, help="白色容差，越大掏得越狠")
    args = ap.parse_args()

    src = Path(args.source)
    if not src.exists():
        print(f"找不到文件：{src}")
        return 1

    img = remove_white_background(Image.open(src), thresh=args.thresh)
    scale = args.height / img.height
    img = img.resize((max(1, int(img.width * scale)), args.height), Image.LANCZOS)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "PNG", optimize=True)

    prev = out.with_name(out.stem + "_preview.png")
    preview(img, prev)

    # 透明像素占比：太低说明背景没掏干净，太高说明把人掏穿了
    alpha = img.getchannel("A")
    hist = alpha.histogram()
    transparent = hist[0]
    total = img.width * img.height
    print(f"{out}  {img.width}x{img.height}  透明像素 {transparent / total:.1%}")
    print(f"预览：{prev}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
