"""Draw the application icon (installer/app.ico, app/icon.png): a board tile with a copper trace between two
pads, hot where the current crowds at the bend (the heat map), and a pulse riding on it (the waveform).
Run: python tools/make_icon.py"""
import math
import os

from PIL import Image, ImageDraw, ImageFilter

S = 1024
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def draw() -> Image.Image:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # board: dark green rounded tile
    tile = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(tile)
    d.rounded_rectangle((40, 40, S - 40, S - 40), radius=190, fill=(14, 58, 44, 255))
    d.rounded_rectangle((40, 40, S - 40, S - 40), radius=190, outline=(40, 110, 82, 255), width=14)
    im.alpha_composite(tile)
    # heat: radial glow centred on the trace's bend, where the current crowds
    bx, by = 690, 330
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    g = ImageDraw.Draw(glow)
    for r, a in ((300, 70), (220, 110), (150, 160), (90, 210)):
        g.ellipse((bx - r, by - r, bx + r, by + r), fill=(255, 80, 20, a))
    glow = glow.filter(ImageFilter.GaussianBlur(60))
    mask = Image.new("L", (S, S), 0)                       # the heat stays on the board
    ImageDraw.Draw(mask).rounded_rectangle((54, 54, S - 54, S - 54), radius=178, fill=255)
    glow.putalpha(Image.composite(glow.getchannel("A"), Image.new("L", (S, S), 0), mask))
    im.alpha_composite(glow)
    # copper trace: pad -> right -> down -> pad
    d = ImageDraw.Draw(im)
    w = 130
    d.line([(270, by), (bx, by), (bx, 760)], fill=(214, 140, 70, 255), width=w, joint="curve")
    for x, y in ((270, by), (bx, 760)):
        d.rounded_rectangle((x - 110, y - 110, x + 110, y + 110), radius=36, fill=(234, 178, 98, 255))
        d.ellipse((x - 44, y - 44, x + 44, y + 44), fill=(14, 58, 44, 255))
    core = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(core).ellipse((bx - 80, by - 80, bx + 80, by + 80), fill=(255, 236, 150, 230))
    im.alpha_composite(core.filter(ImageFilter.GaussianBlur(24)))
    # waveform: one clean period of a sine, lower left (the current that drives the board)
    d = ImageDraw.Draw(im)
    for k in range(0, 3601):                               # a thick, smooth stroke: discs along the curve
        x, y = 150 + k * 0.12, 700 - 110 * math.sin(math.radians(k / 10))
        d.ellipse((x - 22, y - 22, x + 22, y + 22), fill=(246, 246, 240, 255))
    return im


def main():
    big = draw()
    os.makedirs(os.path.join(HERE, "installer"), exist_ok=True)
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(HERE, "app", "icon.png"))
    big.save(os.path.join(HERE, "installer", "app.ico"),
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    sheet = Image.new("RGBA", (256 + 128 + 64 + 48 + 32 + 16 + 70, 270), (255, 255, 255, 255))
    x = 10
    for n in (256, 128, 64, 48, 32, 16):
        sheet.alpha_composite(big.resize((n, n), Image.LANCZOS), (x, 260 - n))
        x += n + 10
    sheet.save(os.path.join(HERE, "installer", "icon_preview.png"))
    print("written")


if __name__ == "__main__":
    main()
