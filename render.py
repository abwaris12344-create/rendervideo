"""Render a short/long video from the script JSON sent by n8n.

Pipeline: Piper TTS -> Pexels clips -> FFmpeg scenes (+ on-screen text) ->
faster-whisper captions -> burn captions, mix optional music -> Pillow thumbnail.
Untested template: run it once via workflow_dispatch and fix anything your
environment needs.
"""
import glob
import json
import os
import random
import subprocess
import sys
import textwrap
import urllib.parse
import urllib.request

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
VOICE = "en_US-lessac-medium"
VOICE_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/" + VOICE

payload = json.load(open(sys.argv[1]))
cfg, video = payload["config"], payload["video"]
portrait = cfg.get("format", "short") == "short"
W, H = (1080, 1920) if portrait else (1920, 1080)
OUT, TMP = "out", "tmp"
os.makedirs(OUT, exist_ok=True)
os.makedirs(TMP, exist_ok=True)


def run(cmd, **kw):
    print("+", " ".join(cmd) if isinstance(cmd, list) else cmd)
    return subprocess.run(cmd, check=True, **kw)


def duration(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
        capture_output=True, text=True, check=True,
    )
    return float(r.stdout.strip())


# ---- scenes: scripted scenes plus a closing call to action
scenes = list(video["scenes"]) + [
    {"narration": video["cta"], "visual_query": video["scenes"][-1]["visual_query"], "on_screen_text": "Follow for more"}
]

# ---- voice model
for ext in (".onnx", ".onnx.json"):
    if not os.path.exists(VOICE + ext):
        urllib.request.urlretrieve(VOICE_URL + ext, VOICE + ext)

# ---- Pexels
PEXELS = os.environ.get("PEXELS_API_KEY", "")
credits = []


def pexels_clip(query, idx):
    if not PEXELS:
        return None
    qs = urllib.parse.urlencode({
        "query": query, "per_page": 8,
        "orientation": "portrait" if portrait else "landscape",
    })
    req = urllib.request.Request(
        "https://api.pexels.com/videos/search?" + qs, headers={"Authorization": PEXELS}
    )
    try:
        data = json.load(urllib.request.urlopen(req, timeout=30))
    except Exception as e:  # network or quota problem: fall back to a plain background
        print("pexels failed:", e)
        return None
    vids = data.get("videos", [])
    if not vids:
        return None
    v = random.choice(vids[:5])
    files = [f for f in v["video_files"] if f.get("file_type") == "video/mp4" and f.get("width", 0) >= 720]
    if not files:
        return None
    f = min(files, key=lambda x: x["width"])
    path = f"{TMP}/clip{idx}.mp4"
    urllib.request.urlretrieve(f["link"], path)
    credits.append(f"Clip {idx}: Pexels - {v.get('url')} (by {v.get('user', {}).get('name', 'unknown')})")
    return path


scene_files, wavs = [], []
for i, s in enumerate(scenes):
    wav = f"{TMP}/voice{i}.wav"
    run(["python", "-m", "piper", "--model", VOICE + ".onnx", "--output_file", wav], input=s["narration"].encode())
    dur = duration(wav) + 0.25
    wavs.append(wav)

    txt = f"{TMP}/text{i}.txt"
    width = 18 if portrait else 34
    open(txt, "w").write("\n".join(textwrap.wrap(s.get("on_screen_text", ""), width)))
    vf = (
        f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps=30,"
        f"drawtext=fontfile={FONT}:textfile={txt}:fontsize={72 if portrait else 64}:fontcolor=white:"
        f"borderw=5:bordercolor=black:x=(w-text_w)/2:y=h*0.12"
    )
    clip = pexels_clip(s["visual_query"], i)
    src = ["-stream_loop", "-1", "-i", clip] if clip else ["-f", "lavfi", "-i", f"color=c=0x16213e:s={W}x{H}:r=30"]
    out = f"{TMP}/scene{i}.mp4"
    run(["ffmpeg", "-y", *src, "-t", f"{dur:.2f}", "-vf", vf, "-an", "-c:v", "libx264",
         "-preset", "veryfast", "-pix_fmt", "yuv420p", out])
    scene_files.append(out)


def concat(files, out):
    lst = f"{TMP}/list_{os.path.basename(out)}.txt"
    open(lst, "w").write("".join(f"file '{os.path.abspath(f)}'\n" for f in files))
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", out])


# pad each wav to its scene length by re-encoding with apad, then concat
padded = []
for i, w in enumerate(wavs):
    p = f"{TMP}/pad{i}.wav"
    run(["ffmpeg", "-y", "-i", w, "-af", "apad=pad_dur=0.25", "-ar", "22050", "-ac", "1", p])
    padded.append(p)
concat(padded, f"{TMP}/voice.wav")
concat(scene_files, f"{TMP}/silent.mp4")

# ---- captions from the final narration
from faster_whisper import WhisperModel

model = WhisperModel("base", device="cpu", compute_type="int8")
segs, _ = model.transcribe(f"{TMP}/voice.wav", word_timestamps=True, language=cfg.get("language", "en"))
words = [w for s in segs for w in s.words]


def ts(t):
    h, m, sec = int(t // 3600), int(t % 3600 // 60), t % 60
    return f"{h:02d}:{m:02d}:{sec:06.3f}".replace(".", ",")


with open(f"{TMP}/captions.srt", "w") as f:
    for n, i in enumerate(range(0, len(words), 4), 1):
        chunk = words[i:i + 4]
        f.write(f"{n}\n{ts(chunk[0].start)} --> {ts(chunk[-1].end)}\n{' '.join(w.word.strip() for w in chunk)}\n\n")

# ---- final mux: captions + optional music (only files you placed in music/, with licence noted)
music = sorted(glob.glob("music/*.mp3"))
style = "Alignment=2,MarginV=%d,FontName=DejaVu Sans,FontSize=%d,Bold=1,Outline=3,PrimaryColour=&H00FFFFFF&" % (
    260 if portrait else 80, 18 if portrait else 22)
vf = f"subtitles={TMP}/captions.srt:force_style='{style}'"
if music:
    run(["ffmpeg", "-y", "-i", f"{TMP}/silent.mp4", "-i", f"{TMP}/voice.wav", "-stream_loop", "-1", "-i", random.choice(music),
         "-filter_complex", "[2:a]volume=0.08[m];[1:a][m]amix=inputs=2:duration=first[a]",
         "-vf", vf, "-map", "0:v", "-map", "[a]", "-shortest", "-c:v", "libx264", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", f"{OUT}/video.mp4"])
    credits.append("Music: see music/LICENSES.txt")
else:
    run(["ffmpeg", "-y", "-i", f"{TMP}/silent.mp4", "-i", f"{TMP}/voice.wav", "-vf", vf, "-shortest",
         "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac", f"{OUT}/video.mp4"])

# ---- thumbnail (1280x720) from the first scene
from PIL import Image, ImageDraw, ImageFont, ImageEnhance

run(["ffmpeg", "-y", "-ss", "1", "-i", scene_files[0], "-frames:v", "1", f"{TMP}/frame.png"])
im = Image.open(f"{TMP}/frame.png").convert("RGB")
im = im.resize((1280, int(im.height * 1280 / im.width)))
top = max(0, (im.height - 720) // 2)
im = im.crop((0, top, 1280, top + 720))
im = ImageEnhance.Brightness(im).enhance(0.55)
d = ImageDraw.Draw(im)
font = ImageFont.truetype(FONT, 110)
y = 140
for line in textwrap.wrap(video["thumbnail_text"].upper(), 14):
    w = d.textlength(line, font=font)
    d.text(((1280 - w) / 2, y), line, font=font, fill="white", stroke_width=8, stroke_fill="black")
    y += 130
im.save(f"{OUT}/thumbnail.png")

# ---- metadata for upload, with licence credits and AI disclosure flag
meta = {
    "title": video["title"][:100],
    "description": video["description"] + "\n\n" + " ".join(video["hashtags"][:5])
    + "\n\nNarration is AI-generated (Piper TTS). Stock footage: Pexels.",
    "hashtags": video["hashtags"],
    "privacy": cfg.get("privacy", "private"),
    "contains_synthetic_media": True,
}
json.dump(meta, open(f"{OUT}/metadata.json", "w"), indent=2)
open(f"{OUT}/credits.txt", "w").write("\n".join(credits))
print("done")
