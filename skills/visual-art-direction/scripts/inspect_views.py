#!/usr/bin/env python3
"""Create private inspection views of local stills. Never edit the sources."""
import argparse
import json
import math
from pathlib import Path
import shutil
import tempfile
import warnings

try:
    from PIL import Image, ImageDraw, ImageOps
except ImportError:
    raise SystemExit("需要 Pillow 9.1 或以上版本。也可直接用看图工具检查原图。")


def point(value):
    try:
        name, xy = value.upper().split(":")
        x, y = map(float, xy.split(","))
        if len(name) != 1 or name not in "ABCD" or not all(0 <= v <= 100 for v in (x, y)):
            raise ValueError()
    except ValueError:
        raise argparse.ArgumentTypeError("局部中心请用 A:50,75 这样的百分比坐标")
    return name, x, y


def region(image, x, y, side):
    def start(length, pc):
        return max(0, min(round(pc * length / 100 - side / 2), length - side))
    left, top = start(image.width, x), start(image.height, y)
    return left, top, min(left + side, image.width), min(top + side, image.height)


def inspect(paths, points, side, out):
    tile, label = 288, 24
    columns = min(2, len(paths))
    rows = math.ceil(len(paths) / columns)
    board = Image.new("RGB", (tile * columns, (tile + label) * rows), "#373737")
    draw = ImageDraw.Draw(board)
    index = {}
    for i, path in enumerate(paths):
        name = "ABCD"[i]
        with Image.open(path) as original:
            if getattr(original, "n_frames", 1) != 1:
                raise ValueError("请使用单帧静态图片")
            im = ImageOps.exif_transpose(original).convert("RGBA")
        im.info.clear()
        index[name] = {"size": im.size, "regions": {}}
        for j, (_, x, y) in enumerate(p for p in points if p[0] == name):
            box = region(im, x, y, side)
            file = f"{name}-{j + 1}.png"
            im.crop(box).save(out / file)
            index[name]["regions"][file] = box
        im.thumbnail((tile - 16, tile - 16), Image.Resampling.LANCZOS)
        u, v = (i % columns) * tile, (i // columns) * (tile + label)
        board.paste(im, (u + (tile - im.width) // 2, v + (tile - im.height) // 2), im)
        width, height = index[name]["size"]
        draw.text((u + 8, v + tile), f"{name}    {width} x {height}", fill="white")
    board.save(out / "overview.png")
    (out / "index.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")


def main():
    cli = argparse.ArgumentParser(description="只读生成缩略对照和原像素局部，输出到独立临时目录。")
    cli.add_argument("images", type=Path, nargs="+", help="1–4 张本地静态图，依次为 A–D")
    cli.add_argument("--detail", type=point, action="append", default=[], help="例如 A:60,40，可重复")
    cli.add_argument("--size", type=int, default=512, help="局部边长 64–2048 像素")
    args = cli.parse_args()
    if not 1 <= len(args.images) <= 4 or not 64 <= args.size <= 2048:
        cli.error("需 1–4 张图，局部边长须在 64–2048 之间")
    if any(name not in "ABCD"[:len(args.images)] for name, _, _ in args.detail):
        cli.error("局部编号超出图片数量")
    if any(not p.is_file() for p in args.images):
        cli.error("输入应为本地图片文件")
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    out = Path(tempfile.mkdtemp(prefix="visual-review-"))
    try:
        inspect(args.images, args.detail, args.size, out)
    except Exception as error:
        shutil.rmtree(out, ignore_errors=True)
        cli.error(str(error))
    print(out)


if __name__ == "__main__":
    main()
