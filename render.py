import asyncio
import json
import os
import subprocess
import sys

import edge_tts
from PIL import Image, ImageDraw, ImageFont

data = json.load(open(sys.argv[1]))
cfg = data.get("config") or {}
v = data["video"]

SHORT = cfg.get("format", "short") == "short"
W, H = (1080, 1920) if SHORT else (1920, 1080)
VOICE = os.environ.get("TTS_VOICE", "en-US-AndrewNeural")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"

PALETTE = [
    ((15, 32, 80), (45, 110, 220)),
    ((60, 20, 90), (170, 60, 190)),
    ((10, 70, 70), (30, 170, 140)),
    ((90, 35, 20), (230, 120, 50)),
    ((20, 20, 40), (80, 80, 160)),
    ((10, 60, 40), (60, 180, 90)),
    ((70, 15, 40), (210, 70, 110)),
]

os.makedirs("out", exist_ok=True)
os.makedirs("work", exist_ok=True)


def gradient(size, c1, c2):
    w, h = size
    img = Image.new("RGB", size)
    d = ImageDraw.Draw(img)
    for y in range(h):
        t = y / max(h - 1, 1)
        d.line([(0, y), (w, y)], fill=tuple(int(c1[i] + (c2[i] - c1[i]) * t) for i in range(3)))
    return img


def wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in str(text).split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def draw_block(draw, lines, font, y, width, fill, line_gap, shadow=True):
    for line in lines:
        w = draw.textlength(line, font=font)
        x = (width - w) / 2
        if shadow:
            draw.text((x + 4, y + 4), line, font=font, fill=(0, 0, 0))
        draw.text((x, y), line, font=font, fill=fill)
        y += font.size + line_gap
    return y


def scene_image(path, idx, headline, caption):
    c1, c2 = PALETTE[idx % len(PALETTE)]
    img = gradient((W, H), c1, c2)
    d = ImageDraw.Draw(img)
    margin = int(W * 0.09)
    big = ImageFont.truetype(FONT, 104 if SHORT else 92)
    small = ImageFont.truetype(FONT, 50 if SHORT else 42)

    if headline:
        lines = wrap(d, headline, big, W - 2 * margin)
        block_h = len(lines) * (big.size + 14)
        draw_block(d, lines, big, int(H * 0.30) - block_h // 2, W, (255, 255, 255), 14)

    cap_lines = wrap(d, caption, small, W - 2 * margin)
    cap_h = len(cap_lines) * (small.size + 10) + 60
    top = int(H * 0.88) - cap_h if SHORT else H - cap_h - 60
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(overlay).rounded_rectangle(
        [margin - 30, top, W - margin + 30, top + cap_h], radius=36, fill=(0, 0, 0, 150)
    )
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    d = ImageDraw.Draw(img)
    draw_block(d, cap_lines, small, top + 30, W, (255, 255, 255), 10, shadow=False)
    img.save(path)


def duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path]
    )
    return float(out.decode().strip())


async def tts(text, path):
    await edge_tts.Communicate(text, VOICE).save(path)


scenes = list(v.get("scenes") or [])
if v.get("cta"):
    scenes.append({"narration": v["cta"], "on_screen_text": "Follow for more"})

clips = []
for i, s in enumerate(scenes):
    narration = s.get("narration", "")
    audio = f"work/s{i}.mp3"
    image = f"work/s{i}.png"
    clip = f"work/s{i}.mp4"
    asyncio.run(tts(narration, audio))
    scene_image(image, i, s.get("on_screen_text", ""), narration)
    dur = duration(audio) + 0.4
    subprocess.run(
        [
            "ffmpeg", "-y", "-loop", "1", "-framerate", "30", "-i", image, "-i", audio,
            "-af", "apad", "-t", f"{dur:.2f}",
            "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p", "-r", "30",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2", clip,
        ],
        check=True,
    )
    clips.append(clip)

with open("work/list.txt", "w") as f:
    for c in clips:
        f.write(f"file '{os.path.basename(c)}'\n")

subprocess.run(
    ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", "work/list.txt",
     "-c", "copy", "-movflags", "+faststart", "out/video.mp4"],
    check=True,
)

# Thumbnail (16:9)
tw, th = 1280, 720
c1, c2 = PALETTE[0]
thumb = gradient((tw, th), c1, c2)
td = ImageDraw.Draw(thumb)
tf = ImageFont.truetype(FONT, 120)
lines = wrap(td, v.get("thumbnail_text") or v.get("title", ""), tf, tw - 160)
block_h = len(lines) * (tf.size + 16)
draw_block(td, lines, tf, (th - block_h) // 2, tw, (255, 255, 255), 16)
thumb.save("out/thumbnail.png")

tags = " ".join(v.get("hashtags") or [])
with open("out/metadata.txt", "w") as f:
    f.write(f"{v.get('title', '')}\n\n{v.get('description', '')}\n\n{tags}\n\n")
    f.write("Disclosure: voiceover is AI-generated (synthetic).\n")

total = duration("out/video.mp4")
print(f"Done: out/video.mp4 ({total:.1f}s, {W}x{H})")
