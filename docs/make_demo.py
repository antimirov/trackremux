#!/usr/bin/env python3
"""Regenerate demo.gif (and the editor/queue stills) for the README.

Generates a synthetic media library of fictional movies with ffmpeg, drives
the real TUI in a pty with scripted keystrokes, and renders the captured
terminal frames to a GIF. No personal paths or real filenames are involved,
so the demo can be re-recorded after UI changes instead of going stale.

Requirements: ffmpeg/ffprobe on PATH, plus `pip install pyte pillow`.
Run from the repository root:  python3 docs/make_demo.py
"""
import fcntl
import os
import pty
import select
import shutil
import struct
import subprocess
import termios
import time

import pyte
from PIL import Image, ImageDraw, ImageFont

BASE = "/tmp/trackremux-demo"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEDIA = "/tmp/movies"
HOME = os.path.join(BASE, "home")
REPO = REPO_ROOT
COLS, ROWS = 140, 30
DOWN, UP = b"\x1bOB", b"\x1bOA"


def srt(path, text):
    with open(path, "w") as f:
        for i in range(6):
            f.write(f"{i+1}\n00:00:{i*4:02d},000 --> 00:00:{i*4+3:02d},000\n{text} {i+1}\n\n")


def make_movie(path, title, dur=24, freqs=(440, 330, 262), langs=("eng", "rus", "ukr"),
               titles=("Original", "Dub", "Commentary"), size="1280x720"):
    tmp = os.path.join(BASE, "tmp_subs")
    os.makedirs(tmp, exist_ok=True)
    sub_files = []
    for lang in langs:
        p = os.path.join(tmp, f"{lang}.srt")
        srt(p, f"Subtitle line ({lang})")
        sub_files.append(p)
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={dur}"]
    for fr in freqs:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency={fr}:duration={dur}"]
    for p in sub_files:
        cmd += ["-i", p]
    cmd += ["-map", "0:v"]
    for i in range(len(freqs)):
        cmd += ["-map", f"{i+1}:a"]
    for i in range(len(sub_files)):
        cmd += ["-map", f"{1+len(freqs)+i}:s"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-c:a", "ac3", "-b:a", "448k", "-ac", "6", "-c:s", "srt"]
    for i, (lang, t) in enumerate(zip(langs, titles)):
        cmd += [f"-metadata:s:a:{i}", f"language={lang}",
                f"-metadata:s:a:{i}", f"title={t} ({lang.upper()})"]
    for i, lang in enumerate(langs):
        cmd += [f"-metadata:s:s:{i}", f"language={lang}"]
    cmd += ["-metadata", f"title={title}", path]
    subprocess.run(cmd, check=True)


def build_media():
    os.makedirs(BASE, exist_ok=True)
    if os.path.exists(MEDIA):
        shutil.rmtree(MEDIA)
    os.makedirs(os.path.join(MEDIA, "Harbor Lights", "Season 01"))
    make_movie(os.path.join(MEDIA, "The Clockwork Harbor (2024).mkv"),
               "The Clockwork Harbor")
    srt(os.path.join(MEDIA, "The Clockwork Harbor (2024).ukr.srt"),
        "External subtitle")
    make_movie(os.path.join(MEDIA, "Paper Moon Diner (2023).mkv"),
               "Paper Moon Diner", dur=16, freqs=(392, 294), langs=("eng", "nld"),
               titles=("Original", "Dub"))
    for name, year, langs in [
        ("A Field of Static", 2022, ("eng", "rus")),
        ("Beneath Paper Skies", 2021, ("eng", "ukr", "rus")),
        ("The Ninth Lighthouse", 2024, ("eng", "nld")),
        ("Cedar and Smoke", 2020, ("eng", "fra", "deu")),
    ]:
        make_movie(os.path.join(MEDIA, f"{name} ({year}).mkv"), name, dur=14,
                   freqs=tuple(300 + 60 * i for i in range(len(langs))),
                   langs=langs, titles=tuple(["Original"] + ["Dub"] * (len(langs) - 1)))
    make_movie(os.path.join(MEDIA, "Winter Signal (2025).mkv"),
               "Winter Signal", dur=16, freqs=(349, 466, 587),
               langs=("eng", "deu", "fra"), titles=("Original", "Dub", "Dub"))
    for ep in (1, 2, 3):
        make_movie(os.path.join(
            MEDIA, "Harbor Lights", "Season 01",
            f"Harbor Lights S01E{ep:02d}.mkv"),
            f"Harbor Lights E{ep}", dur=12, freqs=(440, 330),
            langs=("eng", "ukr"), titles=("Original", "Dub"), size="960x540")
    if os.path.exists(HOME):
        shutil.rmtree(HOME)
    os.makedirs(HOME)


COLORS = {
    "black": (16, 16, 20), "red": (220, 80, 80), "green": (90, 200, 110),
    "brown": (200, 170, 60), "yellow": (230, 210, 90), "blue": (90, 140, 230),
    "magenta": (210, 110, 210), "cyan": (60, 200, 210), "white": (225, 225, 225),
    "default": (210, 210, 210),
}


def color(name, is_bg=False):
    if name in COLORS:
        return COLORS[name]
    if isinstance(name, str) and len(name) == 6:
        try:
            return tuple(int(name[i:i+2], 16) for i in (0, 2, 4))
        except ValueError:
            pass
    return (12, 12, 16) if is_bg else COLORS["default"]


FONT = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", 15)
FONT_B = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf", 15)
CW, CH = 8, 19


def render(screen):
    img = Image.new("RGB", (COLS * CW + 16, ROWS * CH + 16), (12, 12, 16))
    d = ImageDraw.Draw(img)
    for y in range(ROWS):
        line = screen.buffer[y]
        for x in range(COLS):
            ch = line[x]
            bg = color(ch.bg, True) if ch.bg != "default" else (12, 12, 16)
            fg = color(ch.fg)
            if ch.reverse:
                fg, bg = bg, fg
            if bg != (12, 12, 16):
                d.rectangle([8 + x * CW, 8 + y * CH, 8 + (x + 1) * CW - 1,
                             8 + (y + 1) * CH - 1], fill=bg)
            if ch.data and ch.data != " ":
                d.text((8 + x * CW, 8 + y * CH + 1), ch.data,
                       font=FONT_B if ch.bold else FONT, fill=fg)
    return img


def record():
    screen = pyte.Screen(COLS, ROWS)
    stream = pyte.ByteStream(screen)
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(MEDIA)
        env = dict(os.environ, TERM="xterm-256color", HOME=HOME,
                   XDG_CONFIG_HOME=os.path.join(HOME, ".config"),
                   XDG_CACHE_HOME=os.path.join(HOME, ".cache"),
                   XDG_STATE_HOME=os.path.join(HOME, ".local/state"),
                   XDG_DATA_HOME=os.path.join(HOME, ".local/share"),
                   PYTHONPATH=REPO)
        os.execve("/usr/bin/python3",
                  ["python3", "-m", "trackremux", MEDIA], env)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    frames = []  # (image, duration_ms, text)

    def pump(seconds, capture_every=None):
        end = time.time() + seconds
        last_cap = 0
        while time.time() < end:
            r, _, _ = select.select([fd], [], [], 0.05)
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                stream.feed(data)
            if capture_every and time.time() - last_cap >= capture_every:
                snap()
                last_cap = time.time()

    def selected_row():
        for y in range(ROWS):
            if {screen.buffer[y][x].bg for x in range(20)} - {"default"}:
                return screen.display[y].strip()
        return ""

    def wait_for(needle, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if needle in "\n".join(screen.display):
                return True
            pump(0.25)
        return False

    def snap(hold_ms=900):
        text = "\n".join(screen.display) + "|" + selected_row()
        if frames and frames[-1][2] == text:
            frames[-1] = (frames[-1][0], frames[-1][1] + hold_ms, text)
        else:
            frames.append((render(screen), hold_ms, text))

    def key(data, wait=0.7, hold=900):
        os.write(fd, data)
        pump(wait)
        snap(hold)

    wait_for("Scan Complete")      # scan
    pump(1.0)
    snap(1800)                     # explorer
    for _ in range(10):
        if "Clockwork" in selected_row():
            break
        key(UP if "Winter" in selected_row() else DOWN, 0.6, 700)
    snap(900)
    assert "Clockwork" in selected_row(), selected_row()
    key(b"\r", 1.2, 2000)          # open editor
    assert wait_for("Editing:"), "\n".join(screen.display)
    key(DOWN, 0.4, 600)
    key(DOWN, 0.4, 600)
    key(b" ", 0.6, 1200)           # toggle a track off
    key(DOWN, 0.4, 600)
    key(b" ", 0.6, 1200)           # toggle another
    key(b"s", 1.0, 1800)           # save -> output dialog
    key(b"r", 1.0, 1500)           # remote output, queued
    pump(1.0)
    snap(1200)
    key(b"v", 0.4, 800)           # queue view
    # wait for completion, capturing progress
    for _ in range(40):
        pump(0.5)
        snap(500)
        if "COMP" in "\n".join(screen.display) and "RUNN" not in "\n".join(screen.display) \
                and "PEND" not in "\n".join(screen.display):
            break
    snap(2500)
    key(b"\x1b", 0.8, 1500)        # back to explorer
    key(b"q", 0.8, 1200)
    try:
        os.close(fd)
    except OSError:
        pass
    return frames


def main():
    build_media()
    frames = record()
    print(f"{len(frames)} frames, total {sum(f[1] for f in frames)/1000:.1f}s")
    for i, (_, dur, text) in enumerate(frames):
        first = next((l.strip() for l in text.splitlines() if l.strip()), "")
        print(i, dur, first[:90])
    imgs = [f[0] for f in frames]
    durs = [f[1] for f in frames]
    out = os.path.join(REPO_ROOT, "demo.gif")
    imgs[0].save(out, save_all=True, append_images=imgs[1:], duration=durs,
                 loop=0, optimize=True)
    print(out, os.path.getsize(out))
    # contact sheet for inspection
    thumbs = [im.resize((im.width // 3, im.height // 3)) for im in imgs]
    cols = 4
    rows = (len(thumbs) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * thumbs[0].width, rows * thumbs[0].height), "white")
    for i, t in enumerate(thumbs):
        sheet.paste(t, ((i % cols) * t.width, (i // cols) * t.height))
    sheet.save(os.path.join(BASE, "contact.png"))
    # Detail stills used in the README walkthrough: editor (frame 6) and
    # completed queue (second-to-last frame).
    shots = os.path.join(REPO_ROOT, "docs", "screenshots")
    os.makedirs(shots, exist_ok=True)
    imgs[6].save(os.path.join(shots, "editor.png"), optimize=True)
    imgs[-2].save(os.path.join(shots, "queue.png"), optimize=True)


if __name__ == "__main__":
    main()
