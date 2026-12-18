import os
import re
import sys
import json
import time
import asyncio
import subprocess
import warnings
import requests
import numpy as np
import soundfile as sf
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
import edge_tts
from faster_whisper import WhisperModel
from PIL import Image, ImageDraw, ImageFont

warnings.filterwarnings("ignore")

# --- SECRETS & CONFIG ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
IG_USER_ID = os.environ.get("IG_USER_ID")
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")

VOICE = "en-US-AndrewNeural"
VOICE_RATE = "+10%"
REPOS_FILE = "repos.json"
SCRIPT_FILE = "script.txt"
STORYBOARD_FILE = "storyboard.json"
TIMINGS_FILE = "timings.json"
FULL_VOICE_FILE = "full_voice.mp3"
OUTPUT_ASS = "subtitles.ass"
OUTPUT_VIDEO = "final_reel.mp4"


class Beat(BaseModel):
    voiceover: str = Field(
        description="Spoken lines for this beat only. Natural, conversational, punchy, no markdown, no emojis."
    )
    badge_text: str = Field(
        description="Short uppercase banner label (2-4 words), e.g. 'STOP DOING THIS', 'THE OLD WAY', 'WITH UV'."
    )
    terminal_commands: list[str] = Field(
        description="2 to 5 concise shell or code lines (<52 chars each) to type in the terminal for this beat."
    )


class Storyboard(BaseModel):
    repo_name: str = Field(description="Exact owner/repo name selected from the input list.")
    hook: Beat = Field(description="0-3s sharp pain-point opener (no 'Hey guys', ~6-10 words).")
    before: Beat = Field(description="3-12s messy, slow, or boilerplate way of doing things (~20-28 words).")
    after: Beat = Field(description="12-25s clean 1-to-2 line solution using the GitHub repo (~25-35 words).")


def _gemini_with_retry(client, contents, config=None):
    max_retries = 5
    for attempt in range(max_retries):
        try:
            return client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=contents,
                config=config,
            )
        except Exception as e:
            if "503" in str(e) or "UNAVAILABLE" in str(e):
                wait_time = 15 * (attempt + 1)
                print(f"Gemini API busy (503). Retrying in {wait_time}s...")
                time.sleep(wait_time)
                if attempt == max_retries - 1:
                    raise Exception("Gemini API failed after 5 attempts.")
            else:
                raise


def fetch_repos():
    print("[1] Fetching trending GitHub repos...")
    resp = requests.get("https://github.com/trending/python?since=daily", timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    repos = []

    for article in soup.find_all("article", class_="Box-row")[:3]:
        repo_name = article.find("h2", class_="h3").text.strip().replace("\n", "").replace(" ", "")
        desc_p = article.find("p", class_="col-9")
        repos.append({
            "name": repo_name,
            "url": f"https://github.com/{repo_name}",
            "description": desc_p.text.strip() if desc_p else "Trending Python repository.",
        })

    with open(REPOS_FILE, "w", encoding="utf-8") as f:
        json.dump(repos, f, indent=2)
    print("✅ Saved trending repos to", REPOS_FILE)


def generate_script():
    print("[2] Generating raw script & structured JSON storyboard...")
    with open(REPOS_FILE, "r", encoding="utf-8") as f:
        repos = json.load(f)

    client = genai.Client(api_key=GEMINI_API_KEY)

    raw_prompt = (
        "Pick the single best developer tool from these trending Python GitHub repos for a 25-second "
        "Before-vs-After terminal demo Reel. Write a raw fast-paced spoken script with NO visual directions, "
        "NO markdown, NO emojis, and NEVER start with 'Hey guys'.\n"
        "Structure:\n"
        "- Hook (0-3s): sharp pain-point opener.\n"
        "- Before (3-12s): the messy, slow, or boilerplate way devs currently do it.\n"
        "- After (12-25s): the clean 1-to-2 line solution using the GitHub repo.\n"
        f"Repos:\n{json.dumps(repos, indent=2)}"
    )
    raw_resp = _gemini_with_retry(client, raw_prompt)
    raw_script = raw_resp.text.replace("*", "").replace("#", "").strip()

    storyboard_prompt = (
        "Convert this raw script into a strict 3-beat JSON storyboard for a Before-vs-After coding Reel.\n"
        "Rules:\n"
        "- Hook (0-3s): sharp pain-point opener, no 'Hey guys'.\n"
        "- Before (3-12s): messy/slow/boilerplate workflow; terminal_commands must show long boilerplate or slow steps.\n"
        "- After (12-25s): clean 1-2 line solution using the repo; terminal_commands must show the clean command/code.\n"
        "- Keep each terminal command under 52 characters so it fits a 1080x1920 vertical terminal cleanly.\n"
        "- Pronounce repo names naturally in voiceover without slashes.\n\n"
        f"Available repos:\n{json.dumps(repos, indent=2)}\n\n"
        f"Raw script:\n{raw_script}"
    )
    sb_resp = _gemini_with_retry(
        client,
        storyboard_prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Storyboard,
            temperature=0.2,
        ),
    )

    storyboard = Storyboard.model_validate_json(sb_resp.text).model_dump()
    with open(STORYBOARD_FILE, "w", encoding="utf-8") as f:
        json.dump(storyboard, f, indent=2)

    combined_voiceover = " ".join([
        storyboard["hook"]["voiceover"].strip(),
        storyboard["before"]["voiceover"].strip(),
        storyboard["after"]["voiceover"].strip(),
    ])
    with open(SCRIPT_FILE, "w", encoding="utf-8") as f:
        f.write(combined_voiceover)

    print(f"✅ Storyboard saved for {storyboard['repo_name']}.")


def _get_media_duration(path):
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ],
        text=True,
    ).strip()
    return float(out)


async def _synthesize_beats(storyboard):
    beats = [
        ("hook.mp3", storyboard["hook"]["voiceover"]),
        ("before.mp3", storyboard["before"]["voiceover"]),
        ("after.mp3", storyboard["after"]["voiceover"]),
    ]
    for filename, text in beats:
        comm = edge_tts.Communicate(text.strip(), voice=VOICE, rate=VOICE_RATE)
        await comm.save(filename)


def _fmt_ass_time(sec):
    sec = max(0.0, sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    cs = int(round((sec % 1) * 100))
    if cs >= 100:
        s += 1
        cs -= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _write_ass_subtitles(words, ass_path):
    phrases = []
    cur = []
    for w in words:
        if cur:
            gap = w["start"] - cur[-1]["end"]
            cur_len = sum(len(x["text"]) for x in cur)
            ends_punct = cur[-1]["text"][-1] in ".!?,:;"
            if len(cur) >= 3 or cur_len + len(w["text"]) > 18 or gap > 0.25 or ends_punct:
                phrases.append(cur)
                cur = []
        cur.append(w)
    if cur:
        phrases.append(cur)

    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Pop,Liberation Sans,76,&H004DE8FF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,390,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for phrase in phrases:
        start_t = _fmt_ass_time(phrase[0]["start"])
        end_t = _fmt_ass_time(max(phrase[0]["start"] + 0.08, phrase[-1]["end"]))
        text = " ".join(x["text"] for x in phrase).replace("{", "(").replace("}", ")")
        anim = r"{\fscx85\fscy85\t(0,75,\fscx106\fscy106)\t(75,140,\fscx100\fscy100)}"
        lines.append(f"Dialogue: 0,{start_t},{end_t},Pop,,0,0,0,,{anim}{text}\n")

    with open(ass_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def generate_audio():
    print("[3] Synthesizing beat voiceovers (edge-tts) & ASS captions (faster-whisper)...")
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        storyboard = json.load(f)

    asyncio.run(_synthesize_beats(storyboard))

    hook_dur = _get_media_duration("hook.mp3")
    before_dur = _get_media_duration("before.mp3")
    after_dur = _get_media_duration("after.mp3")

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", "hook.mp3",
            "-i", "before.mp3",
            "-i", "after.mp3",
            "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[a]",
            "-map", "[a]",
            "-c:a", "libmp3lame",
            "-q:a", "2",
            FULL_VOICE_FILE,
        ],
        check=True,
    )

    total_dur = _get_media_duration(FULL_VOICE_FILE)
    timings = {
        "hook": round(hook_dur, 3),
        "before": round(before_dur, 3),
        "after": round(after_dur, 3),
        "switch_time": round(hook_dur + before_dur, 3),
        "total": round(total_dur, 3),
    }
    with open(TIMINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(timings, f, indent=2)

    print("    Running faster-whisper (base/CPU) for word-level timestamps...")
    model = WhisperModel("base", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(FULL_VOICE_FILE, word_timestamps=True)

    words = []
    for segment in segments:
        if not segment.words:
            continue
        for w in segment.words:
            txt = w.word.strip()
            if txt:
                words.append({"text": txt, "start": w.start, "end": w.end})

    _write_ass_subtitles(words, OUTPUT_ASS)
    print(f"✅ Voiceover ({total_dur:.2f}s) & {OUTPUT_ASS} generated.")


def _format_vhs_type(cmd):
    clean = cmd.replace("\r", " ").replace("\n", " ").strip()[:54]
    if "`" not in clean:
        return f"Type `{clean}`"
    if '"' not in clean:
        return f'Type "{clean}"'
    safe = clean.replace("'", "")
    return f"Type '{safe}'"


def _write_vhs_tape(tape_path, output_mp4, theme_json, typing_ms, prompt_str, commands):
    lines = [
        f"Output {output_mp4}",
        'Set Shell "bash"',
        "Set Width 1080",
        "Set Height 1920",
        "Set FontSize 26",
        "Set Padding 64",
        "Set Margin 0",
        f"Set TypingSpeed {typing_ms}ms",
        f"Set Theme {json.dumps(theme_json)}",
        "",
        "Hide",
        f'Type `export PS1="{prompt_str}"`',
        "Enter",
        "Type `command_not_found_handle() { return 0; }`",
        "Enter",
        "Type `clear && printf '\\n\\n\\n\\n\\n\\n'`",
        "Enter",
        "Sleep 300ms",
        "Show",
        "Sleep 250ms",
    ]
    for cmd in commands:
        if not cmd.strip():
            continue
        lines.append(_format_vhs_type(cmd))
        lines.append("Sleep 250ms")
        lines.append("Enter")
        lines.append("Sleep 500ms")

    lines.append("Sleep 1200ms")
    with open(tape_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


async def capture_visuals():
    print("[4] Auto-rendering Before & After terminal clips with Charm VHS...")
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        storyboard = json.load(f)

    # Harsh/muted dark theme for Before
    before_theme = {
        "name": "MutedBefore",
        "black": "#1c1917",
        "red": "#dc2626",
        "green": "#65a30d",
        "yellow": "#ca8a04",
        "blue": "#57534e",
        "magenta": "#a8a29e",
        "cyan": "#78716c",
        "white": "#d6d3d1",
        "brightBlack": "#44403c",
        "brightRed": "#ef4444",
        "brightGreen": "#84cc16",
        "brightYellow": "#eab308",
        "brightBlue": "#a8a29e",
        "brightMagenta": "#d6d3d1",
        "brightCyan": "#a8a29e",
        "brightWhite": "#f5f5f4",
        "background": "#181512",
        "foreground": "#d6d3d1",
        "selection": "#44403c",
        "cursor": "#ef4444",
    }

    # Crisp Catppuccin Mocha theme for After
    after_theme = {
        "name": "CatppuccinMocha",
        "black": "#45475a",
        "red": "#f38ba8",
        "green": "#a6e3a1",
        "yellow": "#f9e2af",
        "blue": "#89b4fa",
        "magenta": "#cba6f7",
        "cyan": "#94e2d5",
        "white": "#bac2de",
        "brightBlack": "#585b70",
        "brightRed": "#f38ba8",
        "brightGreen": "#a6e3a1",
        "brightYellow": "#f9e2af",
        "brightBlue": "#89b4fa",
        "brightMagenta": "#cba6f7",
        "brightCyan": "#94e2d5",
        "brightWhite": "#a6adc8",
        "background": "#1e1e2e",
        "foreground": "#cdd6f4",
        "selection": "#585b70",
        "cursor": "#a6e3a1",
    }

    _write_vhs_tape(
        "before.tape",
        "before.mp4",
        before_theme,
        typing_ms=65,
        prompt_str="legacy$ ",
        commands=storyboard["before"]["terminal_commands"],
    )
    _write_vhs_tape(
        "after.tape",
        "after.mp4",
        after_theme,
        typing_ms=28,
        prompt_str="dev> ",
        commands=storyboard["after"]["terminal_commands"],
    )

    subprocess.run(["vhs", "before.tape"], check=True)
    subprocess.run(["vhs", "after.tape"], check=True)
    print("✅ Rendered before.mp4 and after.mp4 via Charm VHS.")


def _load_font(size, mono=False):
    candidates = (
        [
            "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
            "C:/Windows/Fonts/consolab.ttf",
        ]
        if mono
        else [
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ]
    )
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


def _clean_badge_label(text):
    # Strip emoji codepoints so Pillow/Liberation fonts never draw missing-glyph boxes;
    # vector icons are drawn directly in Pillow.
    cleaned = re.sub(r"[^\x20-\x7E]", "", text).strip()
    return cleaned or "SPOTLIGHT"


def _create_banner_overlay(path, text, bg_rgb, icon_kind):
    img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_font(44)
    label = _clean_badge_label(text).upper()

    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    icon_space = 54 if icon_kind in ("cross", "check") else 0
    pill_w = min(960, text_w + icon_space + 96)
    pill_h = 104
    x0 = (1080 - pill_w) // 2
    y0 = 120
    x1 = x0 + pill_w
    y1 = y0 + pill_h

    draw.rounded_rectangle([x0, y0, x1, y1], radius=52, fill=(*bg_rgb, 240), outline=(255, 255, 255, 70), width=3)

    cx = x0 + 54
    cy = y0 + pill_h // 2
    if icon_kind == "cross":
        r = 16
        draw.line([(cx - r, cy - r), (cx + r, cy + r)], fill=(255, 255, 255, 255), width=8)
        draw.line([(cx + r, cy - r), (cx - r, cy + r)], fill=(255, 255, 255, 255), width=8)
    elif icon_kind == "check":
        draw.line([(cx - 18, cy + 2), (cx - 4, cy + 16), (cx + 20, cy - 14)], fill=(255, 255, 255, 255), width=8)

    text_x = x0 + 48 + icon_space + (pill_w - 96 - icon_space - text_w) // 2
    text_y = y0 + (pill_h - text_h) // 2 - 4
    draw.text((text_x, text_y), label, font=font, fill=(255, 255, 255, 255))
    img.save(path)


def _create_hook_card(path, storyboard):
    img = Image.new("RGB", (1080, 1920), (13, 17, 23))
    draw = ImageDraw.Draw(img)

    # Subtle grid lines
    for gx in range(0, 1080, 72):
        draw.line([(gx, 0), (gx, 1920)], fill=(24, 30, 42), width=1)
    for gy in range(0, 1920, 72):
        draw.line([(0, gy), (1080, gy)], fill=(24, 30, 42), width=1)

    title_font = _load_font(68)
    sub_font = _load_font(36)
    mono_font = _load_font(28, mono=True)

    repo_name = storyboard["repo_name"]
    hook_text = storyboard["hook"]["voiceover"]

    # Word-wrap hook headline
    words = hook_text.split()
    wrapped, cur = [], ""
    for w in words:
        test = (cur + " " + w).strip()
        if draw.textbbox((0, 0), test, font=title_font)[2] <= 920:
            cur = test
        else:
            wrapped.append(cur)
            cur = w
    if cur:
        wrapped.append(cur)

    y = 460
    for line in wrapped[:5]:
        lw = draw.textbbox((0, 0), line, font=title_font)[2]
        draw.text(((1080 - lw) // 2, y), line, font=title_font, fill=(248, 250, 252))
        y += 88

    # Repo badge below headline
    repo_label = f"github.com/{repo_name}"
    rw = draw.textbbox((0, 0), repo_label, font=sub_font)[2]
    rx0 = (1080 - rw - 64) // 2
    ry0 = y + 40
    draw.rounded_rectangle([rx0, ry0, rx0 + rw + 64, ry0 + 74], radius=37, fill=(30, 41, 59), outline=(56, 189, 248), width=3)
    draw.text((rx0 + 32, ry0 + 16), repo_label, font=sub_font, fill=(125, 211, 252))

    # Mini terminal preview box
    box_y0 = ry0 + 130
    draw.rounded_rectangle([90, box_y0, 990, box_y0 + 260], radius=24, fill=(17, 24, 39), outline=(55, 65, 81), width=2)
    ty = box_y0 + 40
    for cmd in storyboard["hook"]["terminal_commands"][:3]:
        draw.text((130, ty), f"$ {cmd[:46]}", font=mono_font, fill=(166, 227, 161))
        ty += 60

    img.save(path)


def _synthesize_sfx_and_lofi(total_dur):
    sr = 44100

    # 1. Subtle stereo whoosh SFX (0.45s) for Before -> After cut
    if not os.path.exists("whoosh.wav"):
        rng = np.random.default_rng(42)
        n_w = int(0.45 * sr)
        t = np.linspace(0, 0.45, n_w, endpoint=False)
        env = np.sin(np.pi * t / 0.45) ** 1.6
        noise = rng.standard_normal(n_w)
        # Simple moving-average smoothing to shape warm whoosh air
        win = 18
        smooth = np.convolve(noise, np.ones(win) / win, mode="same")
        carrier = np.sin(2 * np.pi * (160 + 620 * np.sin(np.pi * t / 0.45)) * t) * 0.15
        mono_w = (smooth * 0.85 + carrier) * env * 0.55
        stereo_w = np.stack([mono_w, np.roll(mono_w, 120)], axis=1).astype(np.float32)
        sf.write("whoosh.wav", stereo_w, sr)

    # 2. Warm lo-fi background chord loop matching total_dur + 1s
    if not os.path.exists("lofi_bg.wav"):
        dur = total_dur + 1.0
        n_l = int(dur * sr)
        t = np.linspace(0, dur, n_l, endpoint=False)
        chords = [
            [261.63, 329.63, 392.00, 493.88],  # Cmaj7
            [220.00, 261.63, 329.63, 392.00],  # Am7
            [174.61, 220.00, 261.63, 329.63],  # Fmaj7
            [196.00, 246.94, 293.66, 349.23],  # G7
        ]
        bar_len = 2.4
        signal = np.zeros(n_l, dtype=np.float64)
        for idx, freqs in enumerate(chords):
            mask = ((t // bar_len) % len(chords)) == idx
            local_t = np.mod(t, bar_len)
            env = np.minimum(local_t / 0.08, 1.0) * np.exp(-0.55 * local_t)
            chord_wave = sum(0.22 * np.sin(2 * np.pi * f * t) + 0.05 * np.sin(4 * np.pi * f * t) for f in freqs)
            signal += np.where(mask, chord_wave * env, 0.0)

        # Gentle lo-fi tape warmth + subtle pulse
        rng = np.random.default_rng(7)
        crackle = rng.standard_normal(n_l) * 0.004
        left = (signal + crackle) * 0.55
        right = (np.roll(signal, 180) + crackle) * 0.55
        stereo_lofi = np.stack([left, right], axis=1).astype(np.float32)
        sf.write("lofi_bg.wav", stereo_lofi, sr)


def assemble_video():
    print("[5] Assembling, syncing & polishing final Reel with FFmpeg...")
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        storyboard = json.load(f)
    with open(TIMINGS_FILE, "r", encoding="utf-8") as f:
        timings = json.load(f)

    hook_dur = timings["hook"]
    before_dur = timings["before"]
    after_dur = timings["after"]
    total_dur = timings["total"]
    switch_t = round(hook_dur + before_dur, 3)

    actual_before = max(0.5, _get_media_duration("before.mp4"))
    actual_after = max(0.5, _get_media_duration("after.mp4"))
    before_scale = before_dur / actual_before
    after_scale = after_dur / actual_after

    short_repo = storyboard["repo_name"].split("/")[-1].upper()
    _create_hook_card("hook_card.png", storyboard)
    _create_banner_overlay("banner_hook.png", storyboard["hook"]["badge_text"], (30, 64, 175), "none")
    _create_banner_overlay("banner_before.png", storyboard["before"]["badge_text"] or "THE OLD WAY", (220, 38, 38), "cross")
    _create_banner_overlay("banner_after.png", f"WITH {short_repo}", (22, 163, 74), "check")
    _synthesize_sfx_and_lofi(total_dur)

    switch_ms = max(0, int((switch_t - 0.15) * 1000))
    ass_escaped = OUTPUT_ASS.replace("\\", "/").replace(":", "\\:")

    filter_complex = (
        f"[0:v]fps=30,scale=1080:1920,setsar=1,trim=duration={hook_dur:.3f},setpts=PTS-STARTPTS[vhook];"
        f"[1:v]fps=30,scale=1080:1920:force_original_aspect_ratio=decrease,"
        f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"setpts={before_scale:.6f}*PTS,tpad=stop_mode=clone:stop_duration=2,"
        f"trim=duration={before_dur:.3f},setpts=PTS-STARTPTS[vbefore];"
        f"[2:v]fps=30,scale=1080:1920:force_original_aspect_ratio=decrease,"
        f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2,setsar=1,"
        f"setpts={after_scale:.6f}*PTS,tpad=stop_mode=clone:stop_duration=2,"
        f"trim=duration={after_dur:.3f},setpts=PTS-STARTPTS[vafter];"
        f"[vhook][vbefore][vafter]concat=n=3:v=1:a=0[vbase];"
        f"[vbase][3:v]overlay=0:0:enable='between(t,0,{hook_dur:.3f})'[vb1];"
        f"[vb1][4:v]overlay=0:0:enable='between(t,{hook_dur:.3f},{switch_t:.3f})'[vb2];"
        f"[vb2][5:v]overlay=0:0:enable='gte(t,{switch_t:.3f})'[vb3];"
        f"[vb3]subtitles={ass_escaped}[vout];"
        f"[6:a]aresample=44100[avoice];"
        f"[7:a]aresample=44100,adelay={switch_ms}|{switch_ms},volume=-4dB[awhoosh];"
        f"[8:a]aresample=44100,volume=-20dB,atrim=duration={total_dur:.3f}[alofi];"
        f"[avoice][awhoosh][alofi]amix=inputs=3:duration=first:normalize=0[aout]"
    )

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-loop", "1", "-t", f"{hook_dur:.3f}", "-i", "hook_card.png",
            "-i", "before.mp4",
            "-i", "after.mp4",
            "-i", "banner_hook.png",
            "-i", "banner_before.png",
            "-i", "banner_after.png",
            "-i", FULL_VOICE_FILE,
            "-i", "whoosh.wav",
            "-i", "lofi_bg.wav",
            "-filter_complex", filter_complex,
            "-map", "[vout]",
            "-map", "[aout]",
            "-c:v", "libx264",
            "-pix_fmt", "yuv420p",
            "-profile:v", "main",
            "-r", "30",
            "-c:a", "aac",
            "-b:a", "192k",
            "-ar", "44100",
            "-t", f"{total_dur:.3f}",
            OUTPUT_VIDEO,
        ],
        check=True,
    )
    print(f"✅ Final polished Reel rendered: {OUTPUT_VIDEO}")


def publish_video():
    print("[6] Publishing to Instagram...")
    api_version = "v19.0"
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        print("Skipping publish: Missing Instagram secrets.")
        return

    caption = "Trending Repos! 🚀 #github #coding"
    if os.path.exists(STORYBOARD_FILE):
        with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
            sb = json.load(f)
        caption = f"Stop doing this the hard way! Check out {sb.get('repo_name', 'this Python repo')} 🚀 #github #python #coding"

    # 1. Upload to a temporary public host to bypass Meta IP blocks
    print("    Uploading to temporary host to get public URL...")
    with open(OUTPUT_VIDEO, "rb") as f:
        upload_req = requests.post(
            "https://catbox.moe/user/api.php",
            data={"reqtype": "fileupload"},
            files={"fileToUpload": f},
        )
    video_url = upload_req.text.strip()

    if not video_url.startswith("http"):
        raise Exception(f"Failed to upload to temp host: {video_url}")
    print(f"    Public Video URL: {video_url}")

    # 2. Tell Instagram to fetch the video from the public URL
    print("    Creating Instagram Container...")
    res = requests.post(
        f"https://graph.facebook.com/{api_version}/{IG_USER_ID}/media",
        data={
            "media_type": "REELS",
            "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true",
            "access_token": IG_ACCESS_TOKEN,
        },
    ).json()

    if "id" not in res:
        raise Exception(f"Failed to create IG container: {res}")

    container_id = res["id"]

    # 3. Wait for Meta's servers to download and process the video
    print("    Waiting for Meta to process the video...")
    for _ in range(30):
        status_res = requests.get(
            f"https://graph.facebook.com/{api_version}/{container_id}",
            params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN},
        ).json()
        status = status_res.get("status_code")

        if status == "FINISHED":
            print("    Processing complete. Waiting 60s for Meta's backend to sync...")
            time.sleep(60)
            break
        elif status == "ERROR":
            raise Exception("IG processing failed on Meta's end.")

        print(f"    Status: {status} - Waiting 15s...")
        time.sleep(15)

    # 4. Final Publish (With Retry Logic)
    print("    Executing final publish...")
    for attempt in range(3):
        pub_res = requests.post(
            f"https://graph.facebook.com/{api_version}/{IG_USER_ID}/media_publish",
            data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
        ).json()

        if "id" in pub_res:
            print(f"✅ Published! Reel ID: {pub_res.get('id')}")
            return

        print(f"    Publish attempt {attempt + 1} failed: {pub_res}")
        if attempt < 2:
            print("    Retrying in 30 seconds...")
            time.sleep(30)

    raise Exception(f"Publish failed after 3 attempts: {pub_res}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Please provide a step to execute (e.g., python main.py fetch)")
        sys.exit(1)

    step = sys.argv[1]

    if step == "fetch":
        fetch_repos()
    elif step == "script":
        generate_script()
    elif step == "audio":
        generate_audio()
    elif step == "visuals":
        asyncio.run(capture_visuals())
    elif step == "video":
        assemble_video()
    elif step == "publish":
        publish_video()
    else:
        print(f"Unknown step: {step}")
