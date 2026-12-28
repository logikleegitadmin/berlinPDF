"""Review image: Front View (left) and Outline (right), both 1200 px high.
usage: compare.py front.jpg outline.jpg compare.jpg "title"
"""
import sys
from PIL import Image, ImageDraw, ImageFont

def font(size, bold=False):
    for f in (f"DejaVuSans{'-Bold' if bold else ''}.ttf",
              f"/usr/share/fonts/truetype/dejavu/DejaVuSans{'-Bold' if bold else ''}.ttf"):
        try: return ImageFont.truetype(f, size)
        except OSError: pass
    return ImageFont.load_default()

fp, op, cp, title = sys.argv[1:5]
a = Image.open(fp).convert("RGB"); b = Image.open(op).convert("RGB"); HH = 1200
a = a.resize((int(a.width * HH / a.height), HH)); b = b.resize((int(b.width * HH / b.height), HH))
pad, top = 60, 110
c = Image.new("RGB", (a.width + b.width + pad * 3, HH + top + pad), "white"); d = ImageDraw.Draw(c)
d.text((pad, 15), title, fill="black", font=font(24))
d.text((pad, 60), "Original (front view)", fill=(90, 90, 90), font=font(34, True))
d.text((pad * 2 + a.width, 60), "Outline", fill=(90, 90, 90), font=font(34, True))
c.paste(a, (pad, top)); c.paste(b, (pad * 2 + a.width, top))
if c.width > 8000:                                      # very wide caps: keep it viewable
    c = c.resize((8000, int(c.height * 8000 / c.width)))
c.save(cp, quality=88); print("ok")
