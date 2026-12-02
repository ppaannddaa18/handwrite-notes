# coding: utf-8
"""把一份交付文档的所有页拼成一张总览图（每页等比缩到 PW 宽，按列数平铺）。

用法：python contact_sheet.py <交付文件夹> <前缀> <输出png> [每行页数] [每页宽px]
"""
import re
import sys
from pathlib import Path

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

from PIL import Image

GAP = 24
BG = (235, 235, 235)


def main() -> int:
    args = sys.argv[1:]
    if args and args[0] == "--contact-sheet":
        args = args[1:]
    if len(args) < 3:
        print("用法：run.cmd --contact-sheet <交付文件夹> <前缀> <输出png> [每行页数] [每页宽px]")
        return 1
    folder, prefix, out = Path(args[0]), args[1], Path(args[2])
    try:
        cols = int(args[3]) if len(args) > 3 else 3
        pw = int(args[4]) if len(args) > 4 else 820
    except ValueError:
        print("!! 每行页数与每页宽px必须为正整数")
        return 1
    if cols <= 0 or pw <= 0:
        print("!! 每行页数与每页宽px必须大于 0")
        return 1

    pat = re.compile(re.escape(prefix) + r"_(\d{2,})\.png$")
    matched = []
    if folder.is_dir():
        for p in folder.iterdir():
            if p.is_file():
                m = pat.fullmatch(p.name)
                if m:
                    matched.append((int(m.group(1)), p))
    matched.sort(key=lambda item: item[0])
    pages = [p for _, p in matched]
    if not pages:
        print(f"!! 没找到 {prefix}_NN.png（{folder}）")
        return 1
    ims = []
    for p in pages:
        with Image.open(p) as raw:
            im = raw.convert("RGB")
            h = round(im.height * pw / im.width)
            ims.append(im.resize((pw, h), Image.LANCZOS))

    ph = max(i.height for i in ims)
    rows = (len(ims) + cols - 1) // cols
    W = cols * pw + (cols + 1) * GAP
    H = rows * ph + (rows + 1) * GAP
    sheet = Image.new("RGB", (W, H), BG)
    for k, im in enumerate(ims):
        r, c = divmod(k, cols)
        sheet.paste(im, (GAP + c * (pw + GAP), GAP + r * (ph + GAP)))
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out)
    print(f"{len(ims)} 页 → {out}  ({sheet.width}×{sheet.height})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
