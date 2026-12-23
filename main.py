import os
import re
import sys
import html
import json
import time
import shutil
import asyncio
import subprocess
import warnings
import requests
import numpy as np
import soundfile as sf
from datetime import datetime, timezone
import openpyxl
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
VOICE_RATE = "+0%"  # deadpan, unhurried delivery like the reference format
EXCEL_FILE = "posted_repos.xlsx"
REPOS_FILE = "repos.json"
SCRIPT_FILE = "script.txt"
STORYBOARD_FILE = "storyboard.json"
TIMINGS_FILE = "timings.json"
FULL_VOICE_FILE = "full_voice.mp3"
OUTPUT_ASS = "subtitles.ass"
HF_RAW_VIDEO = "hf_raw.mp4"
OUTPUT_VIDEO = "final_reel.mp4"


class Beat(BaseModel):
    voiceover: str = Field(
        description="Spoken lines for this beat only. Natural, conversational, punchy, no markdown, no emojis."
    )
    badge_text: str = Field(
        description="Short uppercase banner label (2-4 words), e.g. 'STOP DOING THIS', 'THE OLD WAY', 'WITH UV'."
    )
    visual_bullets: list[str] = Field(
        description="2 to 3 concise on-screen visual callouts (<38 chars each) for animated graphics."
    )
    code_or_commands: list[str] = Field(
        description="2 to 5 concise Python code lines or CLI commands (<52 chars each) for this beat."
    )


class Storyboard(BaseModel):
    repo_name: str = Field(description="Exact owner/repo name selected from the input list.")
    is_cli_tool: bool = Field(
        description="True ONLY if the repo is primarily used as a terminal CLI tool; False if it is a Python library, SDK, framework, UI, or AI agent."
    )
    hook: Beat = Field(description="0-4s reverse-psychology hook, ~10-14 words, e.g. 'I think I just found the most unfair GitHub repo ever made.'")
    before: Beat = Field(description="4-20s reveal + proof: what the repo does, shown like a demo, deadpan disbelief (~35-45 words).")
    after: Beat = Field(description="20-36s escalation: 'and somehow it gets worse' + 2 more capabilities, each one more unfair (~35-45 words).")
    outro: Beat = Field(
        description="36-45s ironic outro: warn viewers not to use it, name the repo, then comment-keyword + follow CTA."
    )
    hook_title: str = Field(
        description="Short thumbnail hook title, 3-6 words, curiosity-driven, e.g. 'THIS SHOULD BE ILLEGAL', 'FREE FOREVER?', 'YOUR PC CAN DO THIS'. No repo name."
    )
    instagram_caption: str = Field(
        description="Unique 1-to-2 line Instagram Reel caption tailored to this script and repo (no hashtags, max 2 lines)."
    )
    hashtags: list[str] = Field(
        description="4 to 7 relevant topic-specific hashtags starting with #, e.g. ['#python', '#devtools', '#opensource', '#coding']."
    )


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


def _ensure_excel_and_load_seen(excel_path=EXCEL_FILE):
    if not os.path.exists(excel_path):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Posted Repos"
        ws.append(["Repo Name", "URL", "Description", "Posted At (UTC)"])
        wb.save(excel_path)
        return set()

    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    ws = wb.active
    seen = set()
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row and row[0]:
            seen.add(str(row[0]).strip().lower())
    wb.close()
    return seen


def _append_repo_to_excel(repo_name, url="", description="", excel_path=EXCEL_FILE):
    seen = _ensure_excel_and_load_seen(excel_path)
    norm = repo_name.strip().lower()
    if norm in seen:
        print(f"    {repo_name} already exists in {excel_path}, skipping duplicate append.")
        return
    wb = openpyxl.load_workbook(excel_path)
    ws = wb.active
    ws.append([
        repo_name,
        url or f"https://github.com/{repo_name}",
        description,
        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    ])
    wb.save(excel_path)
    print(f"    Recorded {repo_name} in {excel_path}.")


def _scrape_trending_page(url):
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    items = []
    for article in soup.find_all("article", class_="Box-row"):
        repo_name = article.find("h2", class_="h3").text.strip().replace("\n", "").replace(" ", "")
        desc_p = article.find("p", class_="col-9")
        items.append({
            "name": repo_name,
            "url": f"https://github.com/{repo_name}",
            "description": desc_p.text.strip() if desc_p else "Trending Python repository.",
        })
    return items


def fetch_repos():
    print("[1] Fetching trending GitHub repos (filtering duplicates from Excel)...")
    seen = _ensure_excel_and_load_seen()
    print(f"    Loaded {len(seen)} previously posted repo(s) from {EXCEL_FILE}.")

    trending_urls = [
        "https://github.com/trending?since=daily",
        "https://github.com/trending?since=weekly",
        "https://github.com/trending/python?since=daily",
        "https://github.com/trending/typescript?since=daily",
        "https://github.com/trending/javascript?since=weekly",
    ]

    repos = []
    collected_names = set()
    first_page_fallback = []

    for url in trending_urls:
        candidates = _scrape_trending_page(url)
        if not first_page_fallback:
            first_page_fallback = candidates[:3]
        for item in candidates:
            key = item["name"].strip().lower()
            if key in seen or key in collected_names:
                continue
            repos.append(item)
            collected_names.add(key)
            if len(repos) >= 12:
                break
        if len(repos) >= 12:
            break

    if not repos:
        print("⚠️ All trending repos were already in Excel; falling back to top daily repos.")
        repos = first_page_fallback

    with open(REPOS_FILE, "w", encoding="utf-8") as f:
        json.dump(repos, f, indent=2)
    print(f"✅ Saved {len(repos)} fresh trending repo(s) to {REPOS_FILE}: {[r['name'] for r in repos]}")


def generate_script():
    print("[2] Generating raw script & structured JSON storyboard...")
    with open(REPOS_FILE, "r", encoding="utf-8") as f:
        repos = json.load(f)

    client = genai.Client(api_key=GEMINI_API_KEY)

    raw_prompt = (
        "Pick the single most interesting repo FOR ORDINARY INSTAGRAM USERS (students, creators, office workers, curious beginners — NOT experienced AI professionals) from these trending GitHub repos for a ~45-second "
        "faceless Reel in this exact proven format: reverse-psychology expose. Score candidates: "
        "recognisable problem or famous product it replaces (+3), visible wow result a non-coder "
        "understands in 3 seconds (+3), free alternative to something people pay for (+2), useful for "
        "students/creators/jobs/phone/PC daily life (+2), shareable to a friend (+2). REJECT: ML research, "
        "model weights, training/inference infrastructure, obscure libraries/frameworks/SDKs, devops, "
        "anything needing a GPU cluster or PhD to appreciate. If every candidate is niche, pick the one "
        "with the most everyday use. The narrator pretends "
        "to warn viewers about a tool that is 'too powerful / unfair / should not be free', while "
        "demonstrating exactly why everyone will want it. Deadpan, dry, slightly conspiratorial tone. "
        "Short punchy sentences. NO visual directions, NO markdown, NO emojis, NEVER 'Hey guys'. "
        "Do not invent features: only claim what the repo description supports; if a capability is "
        "uncertain, phrase it as what it is built to do.\n"
        "Structure:\n"
        "- Hook (0-6s), TWO parts in this order: FIRST a desire hook naming the outcome viewers want, "
        "in their words: 'Imagine never paying for <thing> again.' / 'What if your <device> could "
        "<dream result> for free?' / 'Everyone wants <result>. Nobody wants the <price/effort>.' "
        "THEN immediately the reverse-psychology twist: '...which is exactly why this repo should not "
        "exist.' / '...and someone just made it free. Disgusting.' NEVER start with 'I think I just'.\n"
        "- Reveal + proof (4-20s): name what it does in plain words, as if showing a demo: 'Apparently, "
        "it can ...' then the concrete result. Add one deadpan judgement: 'which is obviously completely "
        "unacceptable.'\n"
        "- Escalation (20-36s): 'And somehow, it gets worse.' + two more real capabilities, each framed "
        "as more unfair than the last. End with a dry verdict: 'Absolutely disgusting.'\n"
        "- Outro (36-45s): ironic warning + CTA: 'So whatever you do, do not go download <repo> before "
        "your next project. That would be extremely irresponsible. Comment the keyword in the caption "
        "and I will send you the link, purely so you know what to avoid. Follow tech nuggetz for "
        "interesting updates.'\n"
        f"Repos:\n{json.dumps(repos, indent=2)}"
    )
    raw_resp = _gemini_with_retry(client, raw_prompt)
    raw_script = raw_resp.text.replace("*", "").replace("#", "").strip()

    storyboard_prompt = (
        "Convert this raw script into a strict 4-beat JSON storyboard for a reverse-psychology "
        "expose Reel (faceless, dark room, big centred word captions, demo panel as proof).\n"
        "Rules:\n"
        "- Set is_cli_tool=true ONLY if the repo is primarily invoked as a CLI command; set is_cli_tool=false for Python libraries, SDKs, frameworks, or AI agents.\n"
        "- Hook (0-6s): desire hook first (the outcome viewers want), then reverse-psychology twist, ~16-22 words total, never starting 'I think I just'. badge_text: 2-4 words. hook_title: 3-6 word thumbnail title based on the desire, different from the spoken hook.\n"
        "- Before beat = Reveal + proof (4-20s): what the repo does + concrete demo result, ~35-45 words. code_or_commands: real install/run commands from the repo. badge_text: 'HOW IT WORKS'.\n"
        "- After beat = Escalation (20-36s): starts 'And somehow, it gets worse.' + two more capabilities, ~35-45 words. code_or_commands: get-started steps/commands a viewer would actually run. badge_text: 'GET STARTED'.\n"
        "- Outro (36-45s): ironic warning naming the repo, comment-keyword line, end with 'Follow tech nuggetz for interesting updates.' badge_text: 'DO NOT DOWNLOAD'.\n"
        "- visual_bullets: before beat = 3 HOW IT WORKS steps (plain words, <38 chars); after beat = 2-3 result/benefit lines.\n"
        "- instagram_caption: lowercase, conversational, 2-3 short lines in the reference style: line 1 a desire hook (the outcome viewers want) in your own words, NEVER 'this might be the most unfair...' and never starting with 'i think i just' then one plain line on what it does, then 'obviously, i am only showing you this so you know exactly what to avoid.' No hashtags, no follow CTA, no link mentions (appended automatically).\n"
        "- hashtags: output between 4 and 7 relevant hashtags (each starting with #) tailored to this repo and script.\n"
        "- Keep each code_or_commands line under 52 characters and each visual_bullets item under 38 characters.\n"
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
    outro_vo = storyboard["outro"]["voiceover"].strip()
    if "tech nuggetz" not in outro_vo.lower():
        repo_short = storyboard["repo_name"].split("/")[-1].replace("-", " ").replace("_", " ")
        storyboard["outro"]["voiceover"] = f"Check out {repo_short} on GitHub. Follow tech nuggetz for interesting updates."

    with open(STORYBOARD_FILE, "w", encoding="utf-8") as f:
        json.dump(storyboard, f, indent=2)

    combined_voiceover = " ".join([
        storyboard["hook"]["voiceover"].strip(),
        storyboard["before"]["voiceover"].strip(),
        storyboard["after"]["voiceover"].strip(),
        storyboard["outro"]["voiceover"].strip(),
    ])
    with open(SCRIPT_FILE, "w", encoding="utf-8") as f:
        f.write(combined_voiceover)

    print(f"✅ Storyboard saved for {storyboard['repo_name']} (cli={storyboard['is_cli_tool']}).")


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


FALLBACK_VOICES = ["en-US-GuyNeural", "en-US-ChristopherNeural"]


async def _synthesize_one(text, filename):
    """edge-tts with retries + fallback voices, then gTTS as a last resort.

    Microsoft's service intermittently closes the connection before sending
    audio (close code 1006), especially from shared/cloud IPs, so a single
    attempt is not reliable enough for a scheduled pipeline.
    """
    voices = [VOICE] * 2 + [v for v in FALLBACK_VOICES if v != VOICE]  # exhaust primary voice first
    last_error = None
    for voice in voices:
        for attempt in range(3):
            try:
                comm = edge_tts.Communicate(text, voice=voice, rate=VOICE_RATE)
                await comm.save(filename)
                if os.path.exists(filename) and os.path.getsize(filename) > 0:
                    if voice != VOICE:
                        print(f"    ⚠️ {filename}: used fallback voice {voice}")
                    return
                raise RuntimeError(f"edge-tts produced an empty file for {filename}")
            except Exception as exc:  # network/service flakiness, not a code bug
                last_error = exc
                wait = 5 * (attempt + 1) ** 2
                print(f"    ⚠️ edge-tts {voice} attempt {attempt + 1}/3 failed for {filename}: {exc}")
                if attempt < 2:
                    await asyncio.sleep(wait)
    print(f"    ⚠️ edge-tts unavailable ({last_error}); falling back to gTTS for {filename}")
    try:
        from gtts import gTTS
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "gtts"], check=True)
        from gtts import gTTS

    gTTS(text=text, lang="en").save(filename)
    if not (os.path.exists(filename) and os.path.getsize(filename) > 0):
        raise RuntimeError(f"All TTS routes failed for {filename}: {last_error}")


async def _synthesize_beats(storyboard):
    # ONE synthesis for the entire script in the initial voice. Per-beat files
    # let a fallback voice sneak into later beats (voice changed after
    # "Apparently..."), which Priji flagged. Fallback now applies to the
    # whole reel or not at all, so the voice never changes mid-script.
    full_text = " ".join(
        storyboard[b]["voiceover"].strip() for b in ("hook", "before", "after", "outro")
    )
    await _synthesize_one(full_text, FULL_VOICE_FILE)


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
            if len(cur) >= 4 or cur_len + len(w["text"]) > 22 or gap > 0.25 or ends_punct:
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
Style: Pop,Liberation Sans,72,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,2,8,70,70,950,1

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
    total_dur = _get_media_duration(FULL_VOICE_FILE)

    print("    Running faster-whisper (base/CPU) for word-level timestamps...")
    model = WhisperModel("base", device="cpu", compute_type="int8")
    segments, _ = model.transcribe(FULL_VOICE_FILE, word_timestamps=True, initial_prompt="GitHub repo " + storyboard.get("repo_name", "") + " Tech Nuggetz comment keyword")

    words = []
    for segment in segments:
        if not segment.words:
            continue
        for w in segment.words:
            txt = w.word.strip()
            if txt:
                words.append({"text": txt, "start": w.start, "end": w.end})

    # Subtitles must show the script we actually voiced, not Whisper's guess
    # (e.g. "Do not delete" was subtitled "Did not delete"). When the word
    # counts are close, keep Whisper timings but use the script's words.
    script_words = []
    for beat in ("hook", "before", "after", "outro"):
        script_words.extend(storyboard[beat]["voiceover"].split())
    if words and abs(len(script_words) - len(words)) <= max(3, len(words) // 10):
        for word, script_word in zip(words, script_words):
            word["text"] = script_word

    # Beat boundaries from word timestamps + each beat's script word count
    counts = [len(storyboard[b]["voiceover"].split()) for b in ("hook", "before", "after", "outro")]
    bounds, acc = [], 0
    for c in counts[:-1]:
        acc += c
        bounds.append(words[min(acc, len(words) - 1)]["start"] if words else total_dur * acc / max(1, sum(counts)))
    hook_dur, before_dur, after_dur = bounds[0], bounds[1] - bounds[0], bounds[2] - bounds[1]
    timings = {
        "hook": round(hook_dur, 3), "before": round(before_dur, 3),
        "after": round(after_dur, 3), "outro": round(total_dur - bounds[2], 3),
        "switch_time": round(bounds[1], 3), "outro_start": round(bounds[2], 3),
        "total": round(total_dur, 3),
    }
    with open(TIMINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(timings, f, indent=2)

    _write_ass_subtitles(words, OUTPUT_ASS)
    print(f"✅ Voiceover ({total_dur:.2f}s) & {OUTPUT_ASS} generated.")


def _format_vhs_type(cmd):
    clean = cmd.replace("\r", " ").replace("\n", " ").strip()[:50]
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
        "Set Width 920",
        "Set Height 680",
        "Set FontSize 24",
        "Set Padding 32",
        "Set Margin 0",
        f"Set TypingSpeed {typing_ms}ms",
        f"Set Theme {json.dumps(theme_json)}",
        "",
        "Hide",
        f'Type `export PS1="{prompt_str}"`',
        "Enter",
        "Type `command_not_found_handle() { return 0; }`",
        "Enter",
        "Type `clear`",
        "Enter",
        "Sleep 250ms",
        "Show",
        "Sleep 200ms",
    ]
    for cmd in commands:
        if not cmd.strip():
            continue
        lines.append(_format_vhs_type(cmd))
        lines.append("Sleep 200ms")
        lines.append("Enter")
        lines.append("Sleep 420ms")

    lines.append("Sleep 900ms")
    with open(tape_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _capture_github_screen(repo_name, out_path="repo_screen.png"):
    url = f"https://github.com/{repo_name}"
    try:
        og = requests.get(f"https://opengraph.githubassets.com/1/{repo_name}", timeout=30)
        og.raise_for_status()
        with open(out_path, "wb") as f:
            f.write(og.content)
        if os.path.getsize(out_path) > 5000:
            print(f"    Downloaded GitHub repo card image for {repo_name}.")
            return
    except Exception as e:
        print(f"    OG image fallback triggered: {e}")
    chrome_bin = (
        shutil.which("google-chrome")
        or shutil.which("chromium")
        or shutil.which("chromium-browser")
    )
    if chrome_bin:
        try:
            subprocess.run(
                [
                    chrome_bin,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--force-dark-mode",
                    "--hide-scrollbars",
                    "--window-size=1080,1920",
                    "--virtual-time-budget=5000",
                    f"--screenshot={os.path.abspath(out_path)}",
                    url,
                ],
                check=True,
                timeout=45,
            )
            if os.path.exists(out_path) and os.path.getsize(out_path) > 1000:
                print(f"    Captured real GitHub screen for {repo_name}.")
                return
        except Exception as e:
            print(f"    Chrome screenshot fallback triggered: {e}")

    img = Image.new("RGB", (1080, 1920), (13, 17, 23))
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default()
    draw.text((120, 620), f"github.com/{repo_name}", font=font, fill=(125, 211, 252))
    draw.text((120, 680), "Follow tech nuggetz for interesting updates", font=font, fill=(226, 232, 240))
    img.save(out_path)


async def capture_visuals():
    print("[4] Capturing visuals (GitHub screen + Charm VHS when CLI)...")
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        storyboard = json.load(f)

    if storyboard.get("is_cli_tool", False):
        before_theme = {
            "name": "MutedBefore",
            "black": "#1c1917", "red": "#dc2626", "green": "#65a30d", "yellow": "#ca8a04",
            "blue": "#57534e", "magenta": "#a8a29e", "cyan": "#78716c", "white": "#d6d3d1",
            "brightBlack": "#44403c", "brightRed": "#ef4444", "brightGreen": "#84cc16", "brightYellow": "#eab308",
            "brightBlue": "#a8a29e", "brightMagenta": "#d6d3d1", "brightCyan": "#a8a29e", "brightWhite": "#f5f5f4",
            "background": "#181512", "foreground": "#d6d3d1", "selection": "#44403c", "cursor": "#ef4444",
        }
        after_theme = {
            "name": "CatppuccinMocha",
            "black": "#45475a", "red": "#f38ba8", "green": "#a6e3a1", "yellow": "#f9e2af",
            "blue": "#89b4fa", "magenta": "#cba6f7", "cyan": "#94e2d5", "white": "#bac2de",
            "brightBlack": "#585b70", "brightRed": "#f38ba8", "brightGreen": "#a6e3a1", "brightYellow": "#f9e2af",
            "brightBlue": "#89b4fa", "brightMagenta": "#cba6f7", "brightCyan": "#94e2d5", "brightWhite": "#a6adc8",
            "background": "#1e1e2e", "foreground": "#cdd6f4", "selection": "#585b70", "cursor": "#a6e3a1",
        }
        _write_vhs_tape("before.tape", "before.mp4", before_theme, 65, "legacy$ ", storyboard["before"]["code_or_commands"])
        _write_vhs_tape("after.tape", "after.mp4", after_theme, 28, "dev> ", storyboard["after"]["code_or_commands"])
        subprocess.run(["vhs", "before.tape"], check=True)
        subprocess.run(["vhs", "after.tape"], check=True)
    else:
        print("    Non-CLI repo detected: using HyperFrames motion-graphics & code cards instead of bash CLI.")

    _capture_github_screen(storyboard["repo_name"], "repo_screen.png")
    print("✅ Visual assets captured.")


def _fit_video_duration(src_mp4, dst_mp4, target_dur):
    actual = max(0.5, _get_media_duration(src_mp4))
    scale = target_dur / actual
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", src_mp4,
            "-vf", f"fps=30,setpts={scale:.6f}*PTS,tpad=stop_mode=clone:stop_duration=2,trim=duration={target_dur:.3f},setpts=PTS-STARTPTS",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", dst_mp4,
        ],
        check=True,
    )


def _clean_badge_label(text):
    cleaned = re.sub(r"[^\x20-\x7E]", "", text).strip()
    return cleaned or "SPOTLIGHT"


def _build_hyperframes_project(storyboard, timings, final_dur):
    hf_dir = os.path.abspath("hf_project")
    assets_dir = os.path.join(hf_dir, "assets")
    if os.path.exists(hf_dir):
        shutil.rmtree(hf_dir)
    os.makedirs(assets_dir, exist_ok=True)

    shutil.copy2("repo_screen.png", os.path.join(assets_dir, "repo_screen.png"))
    presenter_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "presenter.mp4")
    if os.path.exists(presenter_src):
        shutil.copy2(presenter_src, os.path.join(assets_dir, "presenter.mp4"))
    else:
        import base64 as _b64
        from presenter_data import PRESENTER_MP4_B64
        with open(os.path.join(assets_dir, "presenter.mp4"), "wb") as _f:
            _f.write(_b64.b64decode(PRESENTER_MP4_B64))

    hook_dur = timings["hook"]
    before_dur = timings["before"]
    after_dur = timings["after"]
    outro_dur = round(timings["outro"] + 0.7, 3)

    before_start = round(hook_dur, 3)
    after_start = round(hook_dur + before_dur, 3)
    outro_start = round(hook_dur + before_dur + after_dur, 3)

    is_cli = bool(storyboard.get("is_cli_tool", False) and os.path.exists("before.mp4") and os.path.exists("after.mp4"))
    if is_cli:
        _fit_video_duration("before.mp4", os.path.join(assets_dir, "before_fit.mp4"), before_dur)
        _fit_video_duration("after.mp4", os.path.join(assets_dir, "after_fit.mp4"), after_dur)

    repo_name = storyboard["repo_name"]
    short_repo = repo_name.split("/")[-1].upper()
    hook_badge = html.escape(_clean_badge_label(storyboard["hook"]["badge_text"]).upper())
    before_badge = "HOW IT WORKS"
    after_badge = "GET STARTED"

    def _bullets_html(items, cls):
        return "".join(f'<div class="bullet {cls}"><span></span>{html.escape(b)}</div>' for b in items[:3])

    def _code_lines_html(lines):
        return "".join(f'<div class="code-line">{html.escape(l)}</div>' for l in lines[:5])

    if is_cli:
        before_center_html = f'''
        <div class="media-card red-border" id="before-panel">
            <div class="win-bar"><span class="d r"></span><span class="d y"></span><span class="d g"></span><span class="win-title">how it works</span></div>
            <video id="before-vid" data-start="{before_start}" data-duration="{before_dur}" data-track-index="2" src="assets/before_fit.mp4" muted playsinline></video>
        </div>'''
        after_center_html = f'''
        <div class="media-card green-border" id="after-panel">
            <div class="win-bar"><span class="d r"></span><span class="d y"></span><span class="d g"></span><span class="win-title">{html.escape(short_repo.lower())}</span></div>
            <video id="after-vid" data-start="{after_start}" data-duration="{after_dur}" data-track-index="2" src="assets/after_fit.mp4" muted playsinline></video>
        </div>'''
    else:
        before_center_html = f'''
        <div class="graphic-panel red-border" id="before-panel">
            <div class="card-title">HOW IT WORKS</div>
            <div class="steps">{_bullets_html(storyboard["before"]["visual_bullets"], "red")}</div>
        </div>'''
        after_center_html = f'''
        <div class="graphic-panel red-border" id="after-panel">
            <div class="win-bar"><span class="d r"></span><span class="d y"></span><span class="d g"></span><span class="win-title">get started</span></div>
            <div class="code-card good-code">
                {_code_lines_html(storyboard["after"]["code_or_commands"])}
            </div>
            <div class="steps">{_bullets_html(storyboard["after"]["visual_bullets"], "green")}</div>
        </div>'''

    html_content = f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>Tech Nuggetz Reel</title>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.12.5/dist/gsap.min.js"></script>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #0a0505;
    color: #f8fafc;
    font-family: "Liberation Sans", system-ui, -apple-system, sans-serif;
    overflow: hidden;
  }}
  #root {{
    position: relative;
    width: 1080px;
    height: 1920px;
    background: radial-gradient(circle at 78% 12%, rgba(220, 38, 38, 0.28), transparent 46%),
                radial-gradient(circle at 12% 88%, rgba(127, 29, 29, 0.22), transparent 50%),
                linear-gradient(180deg, #120707 0%, #070404 55%, #0d0505 100%);
    overflow: hidden;
  }}
  .presenter {{ position: absolute; inset: 0; overflow: hidden; }}
  .presenter video {{ width: 100%; height: 100%; object-fit: cover; transform-origin: 50% 38%; }}
  .presenter-shade {{ position: absolute; inset: 0;
    background: linear-gradient(180deg, rgba(0,0,0,0.42) 0%, rgba(0,0,0,0.05) 30%, rgba(0,0,0,0.18) 62%, rgba(0,0,0,0.72) 100%); }}
  .grid-bg {{
    position: absolute; inset: 0;
    background-image: linear-gradient(rgba(255,255,255,0.035) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(255,255,255,0.035) 1px, transparent 1px);
    background-size: 64px 64px; opacity: 0.35;
  }}
  .scene {{
    position: absolute; inset: 0;
    display: flex; flex-direction: column;
    align-items: center; justify-content: flex-end; padding: 90px 64px 340px;
  }}
  .banner {{
    display: inline-flex; align-items: center; gap: 16px;
    padding: 22px 46px; border-radius: 999px;
    font-size: 40px; font-weight: 800; letter-spacing: 2px;
    border: 3px solid rgba(255,255,255,0.22);
    box-shadow: 0 18px 40px rgba(0,0,0,0.45);
    margin-bottom: 48px;
  }}
  .banner-blue {{ background: #7f1d1d; color: #fff; }}
  .banner-red {{ background: #dc2626; color: #fff; }}
  .banner-green {{ background: #991b1b; color: #fff; }}
  .banner-dark {{ background: rgba(15,23,42,0.92); color: #7dd3fc; border-color: #38bdf8; }}
  .hook-wrap {{
    flex: 1; display: flex; flex-direction: column;
    align-items: center; justify-content: center; text-align: center;
  }}
  .hook-title {{
    font-size: 74px; font-weight: 800; line-height: 1.12;
    letter-spacing: -1.5px; margin-bottom: 42px; max-width: 920px;
  }}
  .repo-chip {{
    background: rgba(30, 41, 59, 0.9);
    border: 2px solid #ef4444;
    color: #fca5a5; font-size: 34px; font-weight: 700;
    padding: 16px 36px; border-radius: 999px; margin-bottom: 36px;
  }}
  .spark-svg {{ width: 110px; height: 110px; margin-bottom: 28px; }}
  .graphic-panel, .media-card {{
    width: 940px; backdrop-filter: blur(2px); border-radius: 30px;
    background: rgba(10, 6, 6, 0.82);
    padding: 34px; margin-bottom: 36px;
    box-shadow: 0 28px 70px rgba(0,0,0,0.6);
  }}
  .media-card {{ padding: 0; overflow: hidden; }}
  .media-card video {{ width: 100%; display: block; }}
  .win-bar {{
    height: 54px; background: #111827; padding: 0 22px;
    display: flex; align-items: center; gap: 10px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }}
  .d {{ width: 14px; height: 14px; border-radius: 50%; }}
  .r {{ background: #ff5f56; }} .y {{ background: #ffbd2e; }} .g {{ background: #27c93f; }}
  .win-title {{ margin-left: 12px; font-size: 24px; color: #94a3b8; font-family: monospace; }}
  .red-border {{ border: 3px solid rgba(239, 68, 68, 0.55); }}
  .green-border {{ border: 3px solid rgba(34, 197, 94, 0.6); }}
  .flow-diagram {{
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 28px;
  }}
  .flow-node {{
    flex: 1; text-align: center; padding: 20px 12px;
    border-radius: 18px; font-size: 26px; font-weight: 700;
  }}
  .flow-node.warn {{ background: rgba(239,68,68,0.14); border: 2px solid rgba(239,68,68,0.5); color: #fca5a5; }}
  .flow-node.fail {{ background: rgba(220,38,38,0.28); border: 2px solid #ef4444; color: #fecaca; }}
  .flow-node.clean {{ background: rgba(56,189,248,0.14); border: 2px solid rgba(56,189,248,0.5); color: #bae6fd; }}
  .flow-node.core {{ background: rgba(34,197,94,0.22); border: 2px solid #4ade80; color: #bbf7d0; }}
  .flow-node.done {{ background: rgba(250,204,21,0.18); border: 2px solid #facc15; color: #fef08a; }}
  .flow-arrow {{ font-size: 34px; font-weight: 800; color: #f87171; }}
  .flow-arrow.ok {{ color: #4ade80; }}
  .code-card {{
    background: #090d16; border-radius: 20px; padding: 28px;
    border: 1px solid rgba(255,255,255,0.1);
    font-family: "DejaVu Sans Mono", monospace;
  }}
  .code-head {{
    font-size: 22px; color: #94a3b8; margin-bottom: 18px;
    padding-bottom: 12px; border-bottom: 1px solid rgba(255,255,255,0.08);
  }}
  .code-line {{ font-size: 27px; line-height: 1.55; color: #e2e8f0; white-space: pre-wrap; }}
  .bad-code .code-line {{ color: #fca5a5; }}
  .good-code .code-line {{ color: #86efac; }}
  .bullets {{ width: 940px; display: flex; flex-direction: column; gap: 18px; }}
  .bullet {{
    display: flex; align-items: center; gap: 18px;
    background: rgba(15, 23, 42, 0.85);
    border: 1px solid rgba(255,255,255,0.12);
    padding: 20px 28px; border-radius: 20px;
    font-size: 32px; font-weight: 600; color: #e2e8f0;
  }}
  .bullet span {{ width: 14px; height: 14px; border-radius: 50%; flex-shrink: 0; }}
  .bullet.red span {{ background: #ef4444; box-shadow: 0 0 12px #ef4444; }}
  .bullet.green span {{ background: #22c55e; box-shadow: 0 0 12px #22c55e; }}
  .bullet.blue span {{ background: #38bdf8; box-shadow: 0 0 12px #38bdf8; }}
  .repo-frame {{
    width: 940px; height: 430px; border-radius: 30px;
    border: 3px solid rgba(56, 189, 248, 0.55);
    overflow: hidden; background: #0d1117;
    box-shadow: 0 30px 90px rgba(0,0,0,0.75);
    margin-bottom: 24px;
  }}
  .repo-shot {{ width: 100%; height: 100%; object-fit: contain; background:#fff; object-position: top; transform-origin: center top; }}
  .hook-title-top {{ position: absolute; top: 88px; left: 48px; right: 48px; text-align: center;
    font-size: 80px; font-weight: 900; line-height: 1.05; letter-spacing: -1px; color: #fff;
    text-transform: uppercase; text-shadow: 0 6px 0 rgba(0,0,0,0.85), 0 14px 44px rgba(0,0,0,0.8); z-index: 5; }}
  .hook-title-top .hl {{ color: #facc15; }}
  .card-title {{ font-size: 38px; font-weight: 800; letter-spacing: 2px; color: #fff; margin-bottom: 24px; }}
  .steps {{ display: flex; flex-direction: column; gap: 16px; margin-top: 8px; }}
  .repo-card {{ width: 940px; border-radius: 30px; overflow: hidden; border: 3px solid rgba(220,38,38,0.7);
    background: rgba(8,6,6,0.9); box-shadow: 0 28px 70px rgba(0,0,0,0.6); }}
  .repo-card img {{ width: 100%; height: 470px; object-fit: cover; object-position: top; display: block; }}
  .repo-card .repo-url {{ padding: 20px 28px; font-family: monospace; font-size: 32px; font-weight: 700; color: #fca5a5; }}
  .cta-pill {{
    background: #dc2626; color: #fff;
    font-size: 38px; font-weight: 800; letter-spacing: 1px;
    padding: 20px 48px; border-radius: 999px;
    box-shadow: 0 14px 36px rgba(220, 38, 38, 0.45);
  }}
</style>
</head>
<body>
  <div id="root" data-composition-id="tech-nuggetz-reel" data-width="1080" data-height="1920" data-fps="30" data-duration="{final_dur}">
    <div class="presenter"><video id="presenter-vid" data-start="0" data-duration="{final_dur}" data-track-index="0" src="assets/presenter.mp4" muted playsinline loop></video><div class="presenter-shade"></div></div>

    <div id="hook" class="scene" data-start="0" data-duration="{hook_dur}" data-track-index="1">
      <div class="hook-title-top" id="hook-title">{html.escape(storyboard.get("hook_title") or hook_badge)}</div>
      <div class="repo-card" id="hook-repo-card">
        <img src="assets/repo_screen.png" alt="{html.escape(repo_name)}" />
        <div class="repo-url">github.com/{html.escape(repo_name)}</div>
      </div>
    </div>

    <div id="before" class="scene" data-start="{before_start}" data-duration="{before_dur}" data-track-index="1">
      <div class="banner banner-red" style="position:absolute; top:96px;">&#10005; {before_badge}</div>
      {before_center_html}
    </div>

    <div id="after" class="scene" data-start="{after_start}" data-duration="{after_dur}" data-track-index="1">
      <div class="banner banner-green" style="position:absolute; top:96px;">&#10003; {after_badge}</div>
      {after_center_html}
    </div>

    <div id="outro" class="scene" data-start="{outro_start}" data-duration="{outro_dur}" data-track-index="1">
      <div class="banner banner-dark" style="position:absolute; top:96px;">GITHUB.COM/{html.escape(repo_name.upper())}</div>
      <div class="repo-frame">
        <img id="repo-shot-img" class="repo-shot" src="assets/repo_screen.png" alt="{html.escape(repo_name)}" />
      </div>
      <div class="cta-pill" id="cta-pill">FOLLOW TECH NUGGETZ</div>
    </div>
  </div>

  <script>
    window.__timelines = window.__timelines || {{}};
    if (window.gsap) {{
      const master = gsap.timeline({{ paused: true }});
      master.fromTo("#presenter-vid", {{ scale: 1.04, x: 0, y: 0 }},
        {{ scale: 1.13, x: -14, y: -22, duration: {final_dur}, ease: "none" }}, 0);
      master.fromTo("#hook-title", {{ y: -40, opacity: 0, scale: 0.94 }}, {{ y: 0, opacity: 1, scale: 1, duration: 0.45, ease: "back.out(1.7)" }}, 0.1);
      master.fromTo("#hook-repo-card", {{ y: 60, opacity: 0 }}, {{ y: 0, opacity: 1, duration: 0.5, ease: "power3.out" }}, 0.4);

      master.fromTo("#before-panel", {{ y: 36, scale: 0.96 }}, {{ y: 0, scale: 1, duration: 0.45, ease: "power3.out", immediateRender: false }}, {before_start});
      master.fromTo("#before .bullet", {{ x: -24 }}, {{ x: 0, stagger: 0.18, duration: 0.35, immediateRender: false }}, {before_start} + 0.2);

      master.fromTo("#after-panel", {{ y: 36, scale: 0.96 }}, {{ y: 0, scale: 1, duration: 0.45, ease: "power3.out", immediateRender: false }}, {after_start});
      master.fromTo("#after .bullet", {{ x: -24 }}, {{ x: 0, stagger: 0.18, duration: 0.35, immediateRender: false }}, {after_start} + 0.2);

      master.fromTo("#repo-shot-img", {{ scale: 1.0 }}, {{ scale: 1.0, duration: {outro_dur}, ease: "none", immediateRender: false }}, {outro_start});
      master.fromTo("#cta-pill", {{ y: 24, scale: 0.94 }}, {{ y: 0, scale: 1, duration: 0.4, ease: "back.out(1.6)", immediateRender: false }}, {outro_start} + 0.2);

      window.__timelines["tech-nuggetz-reel"] = master;
    }}
  </script>
</body>
</html>'''

    with open(os.path.join(hf_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html_content)
    return hf_dir



def _ass_word_starts():
    """Subtitle phrase start times (seconds) from the ASS file, for
    syncing presenter head movement to speech."""
    starts = []
    try:
        with open(OUTPUT_ASS, encoding="utf-8") as f:
            for line in f:
                if line.startswith("Dialogue:"):
                    t = line.split(",")[1].strip()
                    h, m, sec = t.split(":")
                    starts.append(round(int(h) * 3600 + int(m) * 60 + float(sec), 3))
    except Exception:
        pass
    return starts


def _build_remotion_project(storyboard, timings, final_dur):
    """Remotion project for all slides/bullets/cards (Priji request 2026-12-22).

    Presenter loop + hook title + repo card + HOW IT WORKS bullets +
    GET STARTED terminal/bullets + outro, animated with Remotion springs.
    Rendered headless in Actions; HyperFrames remains only as fallback.
    """
    import json as _json
    rdir = os.path.abspath("remotion_project")
    if os.path.exists(rdir):
        shutil.rmtree(rdir)
    os.makedirs(os.path.join(rdir, "src"))
    os.makedirs(os.path.join(rdir, "public"))
    shutil.copy2("repo_screen.png", os.path.join(rdir, "public", "repo_screen.png"))
    presenter_src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "presenter.mp4")
    if os.path.exists(presenter_src):
        shutil.copy2(presenter_src, os.path.join(rdir, "public", "presenter.mp4"))
    else:
        import base64 as _b64
        from presenter_data import PRESENTER_MP4_B64
        with open(os.path.join(rdir, "public", "presenter.mp4"), "wb") as _f:
            _f.write(_b64.b64decode(PRESENTER_MP4_B64))
    for name in ("before.mp4", "after.mp4"):
        if os.path.exists(name):
            shutil.copy2(name, os.path.join(rdir, "public", name))

    props = {
        "hookTitle": (storyboard.get("hook_title") or storyboard["hook"]["badge_text"]).upper(),
        "repoName": storyboard["repo_name"],
        "beforeBullets": storyboard["before"]["visual_bullets"][:3],
        "afterBullets": storyboard["after"]["visual_bullets"][:3],
        "codeLines": storyboard["after"]["code_or_commands"][:5],
        "isCli": bool(storyboard.get("is_cli_tool") and os.path.exists("before.mp4")),
        "hookDur": timings["hook"], "beforeDur": timings["before"],
        "afterDur": timings["after"], "outroDur": round(timings["outro"] + 0.7, 3),
        "finalDur": final_dur,
        "wordStarts": _ass_word_starts(),
    }
    with open(os.path.join(rdir, "props.json"), "w") as f:
        _json.dump(props, f)

    pkg = {"name": "tech-nuggetz-remotion", "private": True, "version": "1.0.0",
           "dependencies": {"@remotion/cli": "4.0.290", "remotion": "4.0.290",
                            "react": "18.3.1", "react-dom": "18.3.1"}}
    with open(os.path.join(rdir, "package.json"), "w") as f:
        _json.dump(pkg, f, indent=2)

    with open(os.path.join(rdir, "src", "index.jsx"), "w") as f:
        f.write("import {registerRoot} from 'remotion';\nimport {Root} from './Root';\nregisterRoot(Root);\n")

    root_jsx = r"""
import React from 'react';
import {Composition, AbsoluteFill, Sequence, Loop, Img, OffthreadVideo, staticFile,
        useCurrentFrame, useVideoConfig, spring, interpolate} from 'remotion';

const FPS = 30;
const sec = (s) => Math.round(s * FPS);

const SlideUp = ({delay = 0, children, style}) => {
  const frame = useCurrentFrame(); const {fps} = useVideoConfig();
  const p = spring({frame: frame - delay, fps, config: {damping: 16, stiffness: 140}});
  return <div style={{transform: `translateY(${interpolate(p, [0, 1], [70, 0])}px) scale(${interpolate(p, [0, 1], [0.95, 1])})`,
    opacity: p, ...style}}>{children}</div>;
};

const Card = ({children, accent = '#dc2626'}) => (
  <div style={{width: 940, borderRadius: 30, border: `3px solid ${accent}`,
    background: 'rgba(8,6,6,0.92)', boxShadow: '0 28px 70px rgba(0,0,0,0.6)',
    padding: '34px 40px', color: '#f8fafc', fontFamily: 'Liberation Sans, sans-serif'}}>
    {children}
  </div>
);

const Bullets = ({items, color}) => (
  <div style={{display: 'flex', flexDirection: 'column', gap: 18, marginTop: 10}}>
    {items.map((b, i) => (
      <SlideUp key={i} delay={8 + i * 9}>
        <div style={{display: 'flex', alignItems: 'center', gap: 18, fontSize: 40, fontWeight: 700}}>
          <span style={{width: 18, height: 18, borderRadius: 9, background: color, flexShrink: 0}} />
          <span>{b}</span>
        </div>
      </SlideUp>
    ))}
  </div>
);

const Scene = ({children}) => (
  <AbsoluteFill style={{justifyContent: 'flex-end', alignItems: 'center', paddingBottom: 340}}>
    {children}
  </AbsoluteFill>
);

const Reel = (props) => {
  const frame = useCurrentFrame();
  const zoom = interpolate(frame, [0, sec(props.finalDur)], [1.04, 1.13]);
  // Talking sync: small head nod on each spoken phrase + gentle sway,
  // so it reads as the character delivering the script.
  const t = frame / FPS;
  const starts = props.wordStarts || [];
  let pulse = 0;
  for (const ws of starts) {
    const dt = t - ws;
    if (dt >= 0 && dt < 0.28) pulse = Math.max(pulse, Math.sin((dt / 0.28) * Math.PI));
  }
  const bob = Math.sin(t * 2.1) * 3 + pulse * 7;
  const tilt = Math.sin(t * 0.9) * 0.5 + pulse * 0.4;
  const hookF = sec(props.hookDur), beforeF = sec(props.beforeDur),
        afterF = sec(props.afterDur), outroF = sec(props.outroDur);
  return (
    <AbsoluteFill style={{background: '#0a0505', overflow: 'hidden'}}>
      <AbsoluteFill>
        <Loop durationInFrames={sec(10)}>
          <OffthreadVideo src={staticFile('presenter.mp4')} muted
            style={{width: '100%', height: '100%', objectFit: 'cover',
                    transform: `scale(${zoom}) translateY(${bob}px) rotate(${tilt}deg)`,
                    transformOrigin: '50% 38%'}} />
        </Loop>
      </AbsoluteFill>
      <AbsoluteFill style={{background: 'linear-gradient(180deg, rgba(0,0,0,0.42) 0%, rgba(0,0,0,0.05) 30%, rgba(0,0,0,0.18) 62%, rgba(0,0,0,0.72) 100%)'}} />

      <Sequence from={0} durationInFrames={hookF}>
        <AbsoluteFill style={{alignItems: 'center'}}>
          <SlideUp delay={3} style={{marginTop: 88, width: 980}}>
            <div style={{textAlign: 'center', fontSize: 80, fontWeight: 900, lineHeight: 1.05,
              color: '#fff', textTransform: 'uppercase',
              textShadow: '0 6px 0 rgba(0,0,0,0.85), 0 14px 44px rgba(0,0,0,0.8)'}}>
              {props.hookTitle}
            </div>
          </SlideUp>
        </AbsoluteFill>
        <Scene>
          <SlideUp delay={12}>
            <div style={{width: 940, borderRadius: 30, overflow: 'hidden',
              border: '3px solid rgba(220,38,38,0.7)', background: 'rgba(8,6,6,0.9)'}}>
              <Img src={staticFile('repo_screen.png')}
                style={{width: '100%', height: 470, objectFit: 'cover', objectPosition: 'top'}} />
              <div style={{padding: '20px 28px', fontFamily: 'monospace', fontSize: 32,
                fontWeight: 700, color: '#fca5a5'}}>github.com/{props.repoName}</div>
            </div>
          </SlideUp>
        </Scene>
      </Sequence>

      <Sequence from={hookF} durationInFrames={beforeF}>
        <Scene>
          <SlideUp>
            <Card>
              <div style={{fontSize: 38, fontWeight: 800, letterSpacing: 2, marginBottom: 18}}>HOW IT WORKS</div>
              {props.isCli
                ? <OffthreadVideo src={staticFile('before.mp4')} muted
                    style={{width: '100%', height: 480, objectFit: 'cover', borderRadius: 18}} />
                : <Bullets items={props.beforeBullets} color="#ef4444" />}
            </Card>
          </SlideUp>
        </Scene>
      </Sequence>

      <Sequence from={hookF + beforeF} durationInFrames={afterF}>
        <Scene>
          <SlideUp>
            <Card accent="#16a34a">
              <div style={{fontSize: 38, fontWeight: 800, letterSpacing: 2, marginBottom: 18}}>GET STARTED</div>
              {props.isCli
                ? <OffthreadVideo src={staticFile('after.mp4')} muted
                    style={{width: '100%', height: 480, objectFit: 'cover', borderRadius: 18}} />
                : <React.Fragment>
                    <div style={{background: '#0f172a', borderRadius: 18, padding: '24px 28px',
                      fontFamily: 'monospace', fontSize: 32, color: '#86efac', lineHeight: 1.5}}>
                      {props.codeLines.map((l, i) => <div key={i}>$ {l}</div>)}
                    </div>
                    <Bullets items={props.afterBullets} color="#22c55e" />
                  </React.Fragment>}
            </Card>
          </SlideUp>
        </Scene>
      </Sequence>

      <Sequence from={hookF + beforeF + afterF} durationInFrames={outroF}>
        <Scene>
          <SlideUp>
            <div style={{display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 24}}>
              <div style={{width: 940, height: 430, borderRadius: 30, overflow: 'hidden',
                border: '3px solid rgba(220,38,38,0.7)', background: '#fff'}}>
                <Img src={staticFile('repo_screen.png')}
                  style={{width: '100%', height: '100%', objectFit: 'contain'}} />
              </div>
              <div style={{background: '#dc2626', color: '#fff', fontSize: 38, fontWeight: 800,
                letterSpacing: 1, padding: '20px 48px', borderRadius: 999}}>
                FOLLOW TECH NUGGETZ
              </div>
            </div>
          </SlideUp>
        </Scene>
      </Sequence>
    </AbsoluteFill>
  );
};

export const Root = () => (
  <Composition id="Reel" component={Reel} width={1080} height={1920} fps={FPS}
    durationInFrames={sec(45)}
    calculateMetadata={({props}) => ({durationInFrames: sec(props.finalDur)})}
    defaultProps={{hookTitle: 'HOOK', repoName: 'owner/repo', beforeBullets: [],
      afterBullets: [], codeLines: [], isCli: false, hookDur: 5, beforeDur: 14,
      afterDur: 14, outroDur: 9, finalDur: 42, wordStarts: []}} />
);
"""
    with open(os.path.join(rdir, "src", "Root.jsx"), "w") as f:
        f.write(root_jsx)
    return rdir


def _synthesize_sfx_and_lofi(total_dur):
    sr = 44100
    if not os.path.exists("whoosh.wav"):
        rng = np.random.default_rng(42)
        n_w = int(0.45 * sr)
        t = np.linspace(0, 0.45, n_w, endpoint=False)
        env = np.sin(np.pi * t / 0.45) ** 1.6
        noise = rng.standard_normal(n_w)
        win = 18
        smooth = np.convolve(noise, np.ones(win) / win, mode="same")
        carrier = np.sin(2 * np.pi * (160 + 620 * np.sin(np.pi * t / 0.45)) * t) * 0.15
        mono_w = (smooth * 0.85 + carrier) * env * 0.55
        stereo_w = np.stack([mono_w, np.roll(mono_w, 120)], axis=1).astype(np.float32)
        sf.write("whoosh.wav", stereo_w, sr)

    if not os.path.exists("lofi_bg.wav"):
        dur = total_dur + 1.0
        n_l = int(dur * sr)
        t = np.linspace(0, dur, n_l, endpoint=False)
        chords = [
            [261.63, 329.63, 392.00, 493.88],
            [220.00, 261.63, 329.63, 392.00],
            [174.61, 220.00, 261.63, 329.63],
            [196.00, 246.94, 293.66, 349.23],
        ]
        bar_len = 2.4
        signal = np.zeros(n_l, dtype=np.float64)
        for idx, freqs in enumerate(chords):
            mask = ((t // bar_len) % len(chords)) == idx
            local_t = np.mod(t, bar_len)
            env = np.minimum(local_t / 0.08, 1.0) * np.exp(-0.55 * local_t)
            chord_wave = sum(0.22 * np.sin(2 * np.pi * f * t) + 0.05 * np.sin(4 * np.pi * f * t) for f in freqs)
            signal += np.where(mask, chord_wave * env, 0.0)

        rng = np.random.default_rng(7)
        crackle = rng.standard_normal(n_l) * 0.004
        left = (signal + crackle) * 0.55
        right = (np.roll(signal, 180) + crackle) * 0.55
        stereo_lofi = np.stack([left, right], axis=1).astype(np.float32)
        sf.write("lofi_bg.wav", stereo_lofi, sr)


def assemble_video():
    print("[5] Rendering Remotion slides/bullets & polishing with FFmpeg...")
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        storyboard = json.load(f)
    with open(TIMINGS_FILE, "r", encoding="utf-8") as f:
        timings = json.load(f)

    total_voice_dur = timings["total"]
    tail_pad = 0.7
    fade_dur = 0.5
    final_dur = round(total_voice_dur + tail_pad, 3)
    fade_start = round(max(0.1, final_dur - fade_dur), 3)
    switch_t = round(timings["hook"] + timings["before"], 3)

    hf_raw_abs = os.path.abspath(HF_RAW_VIDEO)
    try:
        rdir = _build_remotion_project(storyboard, timings, final_dur)
        subprocess.run(["npm", "install", "--no-audit", "--no-fund"], cwd=rdir, check=True)
        subprocess.run(
            ["npx", "remotion", "render", "src/index.jsx", "Reel", hf_raw_abs,
             "--props=props.json", "--codec=h264", "--crf=18"],
            cwd=rdir, check=True,
        )
        print("    Slides/bullets rendered with Remotion.")
    except Exception as exc:
        print(f"    ⚠️ Remotion render failed ({exc}); falling back to HyperFrames.")
        hf_dir = _build_hyperframes_project(storyboard, timings, final_dur)
        subprocess.run(
            ["npx", "--yes", "hyperframes", "render", "--output", hf_raw_abs, "--fps", "30"],
            cwd=hf_dir, check=True,
        )

    _synthesize_sfx_and_lofi(final_dur)
    switch_ms = max(0, int((switch_t - 0.15) * 1000))
    ass_escaped = OUTPUT_ASS.replace("\\", "/").replace(":", "\\:")

    filter_complex = (
        f"[0:v]fps=30,scale=1080:1920,setsar=1,subtitles={ass_escaped},"
        f"fade=t=out:st={fade_start:.3f}:d={fade_dur:.2f}[vout];"
        f"[1:a]aresample=44100,apad=pad_dur={tail_pad + 0.2:.2f}[avoice];"
        f"[2:a]aresample=44100,adelay={switch_ms}|{switch_ms},volume=-4dB[awhoosh];"
        f"[3:a]aresample=44100,volume=-20dB,atrim=duration={final_dur:.3f}[alofi];"
        f"[avoice][awhoosh][alofi]amix=inputs=3:duration=first:normalize=0,"
        f"atrim=duration={final_dur:.3f},afade=t=out:st={fade_start:.3f}:d={fade_dur:.2f}[aout]"
    )

    subprocess.run(
        [
            "ffmpeg", "-y",
            "-i", HF_RAW_VIDEO,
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
            "-t", f"{final_dur:.3f}",
            OUTPUT_VIDEO,
        ],
        check=True,
    )
    print(f"✅ Final polished Reel rendered: {OUTPUT_VIDEO}")

    repo_name = storyboard["repo_name"]
    repo_url = f"https://github.com/{repo_name}"
    repo_desc = ""
    if os.path.exists(REPOS_FILE):
        with open(REPOS_FILE, "r", encoding="utf-8") as f:
            for item in json.load(f):
                if item.get("name", "").lower() == repo_name.lower():
                    repo_url = item.get("url", repo_url)
                    repo_desc = item.get("description", "")
                    break
    _append_repo_to_excel(repo_name, repo_url, repo_desc)


def _repo_keyword(repo_name):
    """Unique comment keyword for a repo, e.g. 'FlashML-org/FreeToken' -> 'FREETOKEN'."""
    short_name = str(repo_name or "").split("/")[-1]
    parts = [part.upper() for part in re.split(r"[^A-Za-z0-9]+", short_name) if part]
    keyword = ""
    for part in parts:
        if keyword and len(keyword) + len(part) > 16:
            break
        keyword += part
    return keyword[:16] or "REPO"


def _format_instagram_caption(storyboard):
    raw_caption = (storyboard.get("instagram_caption") or "").strip()
    # Remove any inline hashtags the model may have slipped into the prose
    prose_lines = []
    for line in raw_caption.splitlines():
        cleaned = re.sub(r"(?<!\w)#\w+", "", line).strip()
        if cleaned:
            prose_lines.append(cleaned)

    # Drop any CTA/link lines the model added; the funnel lines below are canonical
    prose_lines = [
        line for line in prose_lines
        if "follow tech nuggetz" not in line.lower()
        and "link in bio" not in line.lower()
        and "@tech_nuggetz" not in line.lower()
    ]

    repo_name = storyboard.get("repo_name", "this repo")
    if not prose_lines:
        prose_lines = [f"Stop doing this the slow way — meet {repo_name}."]

    prose_lines = prose_lines[:2]
    keyword = _repo_keyword(repo_name)
    cta_lines = [
        f'💬 Comment "{keyword}" for this tool • 🔗 Repo link in bio',
        "🚀 Follow @tech_nuggetz — 4 free GitHub tools a day",
    ]
    if "/" in repo_name:
        cta_lines.insert(0, f"⭐ {repo_name} on GitHub")

    raw_tags = storyboard.get("hashtags") or []
    tags = []
    seen = set()
    for t in raw_tags:
        clean_t = re.sub(r"[^a-zA-Z0-9_]", "", str(t).lstrip("#").strip()).lower()
        if clean_t and clean_t not in seen:
            seen.add(clean_t)
            tags.append(f"#{clean_t}")
        if len(tags) >= 7:
            break

    fallbacks = ["#python", "#github", "#opensource", "#coding", "#devtools", "#programming"]
    for fb in fallbacks:
        if len(tags) >= 4:
            break
        key = fb.lstrip("#")
        if key not in seen:
            seen.add(key)
            tags.append(fb)

    return "\n".join(prose_lines + cta_lines + [" ".join(tags[:7])])


def _upload_video_urls(path):
    """Yield public URLs from temporary hosts Meta can fetch from.

    catbox/litterbox first (direct MP4 links Meta accepts), then pixeldrain,
    then uguu. tmpfiles/0x0 removed: Meta processing fails on their URLs.
    """
    hosts = [
        ("catbox", "https://catbox.moe/user/api.php",
         {"reqtype": "fileupload"}, "fileToUpload", lambda r: r.text.strip()),
        ("litterbox", "https://litterbox.catbox.moe/resources/internals/api.php",
         {"reqtype": "fileupload", "time": "72h"}, "fileToUpload", lambda r: r.text.strip()),
        ("pixeldrain", "https://pixeldrain.com/api/file",
         {}, "file", lambda r: "https://pixeldrain.com/api/file/" + r.json()["id"]),
        ("uguu", "https://uguu.se/upload?output=json",
         {}, "files[]", lambda r: r.json()["files"][0]["url"]),
    ]
    for name, url, data, field, parse in hosts:
        for attempt in range(3):
            try:
                with open(path, "rb") as f:
                    resp = requests.post(url, data=data, files={field: f}, timeout=(20, 240))
                video_url = parse(resp).strip()
                if video_url.startswith("http"):
                    print(f"    Uploaded via {name}: {video_url}")
                    yield video_url
                    break
                raise RuntimeError(f"{name} returned no URL: {resp.text[:200]}")
            except Exception as exc:
                print(f"    ⚠️ {name} upload attempt {attempt + 1}/3 failed: {exc}")
                if attempt < 2:
                    time.sleep(15 * (attempt + 1))


def publish_video():
    print("[6] Publishing to Instagram...")
    api_version = "v19.0"
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        raise RuntimeError("Missing Instagram secrets (IG_USER_ID / IG_ACCESS_TOKEN).")

    caption = (
        "Fresh Python dev drop — repo link in bio!\n"
        "🚀 Follow @tech_nuggetz — 4 free GitHub tools a day\n"
        "#python #github #opensource #coding #devtools"
    )
    if os.path.exists(STORYBOARD_FILE):
        with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
            sb = json.load(f)
        caption = _format_instagram_caption(sb)
    print(f"    Instagram Caption:\n{caption}")

    container_id = None
    for video_url in _upload_video_urls(OUTPUT_VIDEO):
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
            timeout=60,
        ).json()
        if "id" not in res:
            print(f"    Container failed for {video_url}: {res}; trying next host...")
            continue
        cid = res["id"]
        print("    Waiting for Meta to process the video...")
        for _ in range(20):
            status_res = requests.get(
                f"https://graph.facebook.com/{api_version}/{cid}",
                params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN},
                timeout=60,
            ).json()
            status = status_res.get("status_code")
            if status == "FINISHED":
                container_id = cid
                break
            if status == "ERROR":
                print("    Meta processing ERROR for this host; trying next host...")
                break
            print(f"    Status: {status} - Waiting 15s...")
            time.sleep(15)
        if container_id:
            print("    Processing complete. Waiting 60s for Meta's backend to sync...")
            time.sleep(60)
            break
    if not container_id:
        raise Exception("IG processing failed on every upload host.")

    print("    Executing final publish...")
    for attempt in range(3):
        pub_res = requests.post(
            f"https://graph.facebook.com/{api_version}/{IG_USER_ID}/media_publish",
            data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
            timeout=60,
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
