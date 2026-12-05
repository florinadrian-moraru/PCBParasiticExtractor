"""Turn an image series saved by ParaView (File > Save Animation, type PNG) into a looping GIF.

    python tools/frames_to_gif.py <folder or first frame> [--fps 8] [--width 1200] [-o anim.gif]

ParaView names the series <name>.0000.png, <name>.0001.png, ...; all PNG files of that series in the
folder are used, in order. Needs Pillow (pip install pillow)."""
import argparse
import os
import re
import sys

from PIL import Image


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", help="folder with the PNG frames, or one of the frames")
    ap.add_argument("--fps", type=float, default=8.0, help="frames per second (default 8)")
    ap.add_argument("--width", type=int, default=0, help="scale to this width in pixels (default: as saved)")
    ap.add_argument("-o", "--out", default="", help="output .gif (default: next to the frames)")
    a = ap.parse_args()

    if os.path.isdir(a.src):
        folder, stem = a.src, None
    else:
        folder = os.path.dirname(os.path.abspath(a.src))
        m = re.match(r"(.*?)[._]?\d+\.png$", os.path.basename(a.src), re.I)
        stem = m.group(1) if m else None
    frames = []
    for f in os.listdir(folder):
        m = re.match(r"(.*?)[._]?(\d+)\.png$", f, re.I)
        if m and (stem is None or m.group(1) == stem):
            frames.append((m.group(1), int(m.group(2)), f))
    if not frames:
        sys.exit(f"no numbered PNG frames in {folder}")
    stems = sorted({s for s, _, _ in frames})
    if len(stems) > 1:
        sys.exit(f"several series in {folder} ({', '.join(stems)}): pass one frame of the series you want")
    frames.sort(key=lambda x: x[1])
    imgs = []
    for _, _, f in frames:
        im = Image.open(os.path.join(folder, f)).convert("RGB")
        if a.width and im.width != a.width:
            im = im.resize((a.width, round(im.height * a.width / im.width)), Image.LANCZOS)
        imgs.append(im.quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE))
    out = a.out or os.path.join(folder, f"{stems[0] or 'animation'}.gif")
    imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=round(1000 / a.fps), loop=0,
                 optimize=True)
    print(f"{out}: {len(imgs)} frames, {imgs[0].width} x {imgs[0].height}, {a.fps:g} fps, "
          f"{os.path.getsize(out) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
