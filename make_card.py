"""Draws a fake punch card (clean and messy) plus its answer key."""
import json, random
from PIL import Image, ImageDraw, ImageFont, ImageFilter

random.seed(7)

def font(size):
    for f in ("DejaVuSansMono.ttf", "consola.ttf", "cour.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            pass
    return ImageFont.load_default(size)

def t(h, m):
    return f"{h:02d}:{m + random.randint(0, 9):02d}"

img = Image.new("L", (900, 1000), 245)
d = ImageDraw.Draw(img)
d.text((60, 40), "TIME CARD (TEST SAMPLE)", font=font(36), fill=20)
d.text((60, 110), "NAME: JUAN SAMPLE    NO: 0042", font=font(28), fill=20)
d.text((60, 160), "DATE     IN     OUT    IN     OUT", font=font(30), fill=20)

key, y = {}, 220
for day in (1, 4, 5, 6, 7, 8, 11, 12, 13, 14):
    date = f"01/{day:02d}"
    times = [t(7, 50), t(12, 0), t(12, 50), t(17, 0)]
    if day == 8:
        times = times[:3]  # forgot to punch out
    key[date] = times
    d.text((60, y), date + "  " + "  ".join(times), font=font(30), fill=random.randint(20, 80))
    y += 65

img.save("card_clean.png")

messy = img.copy()
m = ImageDraw.Draw(messy)
m.ellipse((520, 400, 760, 520), outline=110, width=6)
m.text((560, 440), "CHECKED", font=font(30), fill=110)
for _ in range(3000):
    m.point((random.randrange(900), random.randrange(1000)), fill=random.randint(60, 180))
messy.rotate(1.5, fillcolor=245, resample=Image.BICUBIC).filter(ImageFilter.GaussianBlur(0.8)).save("card_messy.png")

with open("answer_key.json", "w") as f:
    json.dump(key, f, indent=2)
