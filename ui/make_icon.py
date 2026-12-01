from PIL import Image, ImageDraw, ImageFilter

S = 1024
def lerp(a, b, t): return int(a + (b - a) * t)

# 底：竖向渐变
bg = Image.new("RGBA", (S, S), (0, 0, 0, 255))
d = ImageDraw.Draw(bg)
for y in range(S):
    t = y / (S - 1)
    d.line([(0, y), (S, y)], fill=(lerp(10, 24, t), lerp(12, 30, t), lerp(17, 44, t), 255))

# 左上柔光
g = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ImageDraw.Draw(g).ellipse([-300, -360, 640, 480], fill=(64, 116, 214, 40))
bg = Image.alpha_composite(bg, g.filter(ImageFilter.GaussianBlur(160)))

# 圆角遮罩
mask = Image.new("L", (S, S), 0)
ImageDraw.Draw(mask).rounded_rectangle([0, 0, S-1, S-1], radius=228, fill=255)
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
img.paste(bg, (0, 0), mask)
d = ImageDraw.Draw(img)

# ---------- 匣体外框 ----------
# 外描边（浅）
d.rounded_rectangle([152, 152, 872, 872], radius=176, fill=None, outline=(62, 78, 108, 255), width=10)
# 内壁
d.rounded_rectangle([162, 162, 862, 862], radius=168, fill=(20, 26, 40, 255))
# 凹陷的内腔
d.rounded_rectangle([252, 252, 772, 772], radius=104, fill=(10, 13, 20, 255))
d.rounded_rectangle([252, 252, 772, 772], radius=104, fill=None, outline=(40, 51, 72, 255), width=6)

# ---------- 腔内的光 ----------
cx = cy = 512
core = Image.new("RGBA", (S, S), (0, 0, 0, 0))
cd = ImageDraw.Draw(core)
cd.ellipse([cx-150, cy-150, cx+150, cy+150], fill=(64, 122, 230, 255))
halo = core.filter(ImageFilter.GaussianBlur(120))
img = Image.alpha_composite(img, halo)
img = Image.alpha_composite(img, halo)
img = Image.alpha_composite(img, core.filter(ImageFilter.GaussianBlur(46)))

# 亮核
bright = Image.new("RGBA", (S, S), (0, 0, 0, 0))
bd = ImageDraw.Draw(bright)
bd.ellipse([cx-78, cy-78, cx+78, cy+78], fill=(150, 200, 255, 210))
img = Image.alpha_composite(img, bright.filter(ImageFilter.GaussianBlur(28)))

d = ImageDraw.Draw(img)
d.ellipse([cx-44, cy-44, cx+44, cy+44], fill=(232, 244, 255, 255))
d.ellipse([cx-44, cy-44, cx+44, cy+44], fill=None, outline=(255, 255, 255, 180), width=3)

# ---------- 匣盖的缝：一条压在光上的细线 ----------
lid = Image.new("RGBA", (S, S), (0, 0, 0, 0))
ld = ImageDraw.Draw(lid)
ld.rounded_rectangle([252, 496, 772, 528], radius=16, fill=(12, 15, 24, 235))
img = Image.alpha_composite(img, lid.filter(ImageFilter.GaussianBlur(3)))
d = ImageDraw.Draw(img)
# 缝隙上沿的受光边
d.line([(300, 497), (724, 497)], fill=(120, 170, 245, 120), width=3)

# 圆角收边
img.putalpha(Image.composite(img.split()[3], Image.new("L", (S, S), 0), mask))
img.save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.png"))

sizes = [(256,256),(128,128),(64,64),(48,48),(32,32),(24,24),(16,16)]
img.save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "icon.ico"), format="ICO", sizes=sizes)
for s in (256, 64, 32, 16):
    img.resize((s, s), Image.LANCZOS).save(os.path.join(os.path.dirname(os.path.abspath(__file__)), "prev_%d.png" % s))
print("done")