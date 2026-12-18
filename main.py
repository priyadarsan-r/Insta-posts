import os
import sys
import time
import json
import asyncio
import requests
from bs4 import BeautifulSoup
from google import genai
import numpy as np
import soundfile as sf
from kokoro_onnx import Kokoro
import whisper
import warnings
warnings.filterwarnings("ignore")
import html
import shutil
import subprocess
from playwright.async_api import async_playwright

# --- SECRETS & CONFIG ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
IG_USER_ID = os.environ.get("IG_USER_ID")
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")

VOICE = "af_heart"  # Natural Kokoro-82M voice (e.g., af_heart, am_michael, am_fenrir)
OUTPUT_AUDIO = "voiceover.wav"
OUTPUT_SRT = "subtitles.srt"
OUTPUT_VIDEO = "final_reel.mp4"
REPOS_FILE = "repos.json"
SCRIPT_FILE = "script.txt"

def fetch_repos():
    print("[1] Fetching trending GitHub repos...")
    resp = requests.get("https://github.com/trending/python?since=daily")
    soup = BeautifulSoup(resp.text, "html.parser")
    repos = []
    
    for article in soup.find_all('article', class_='Box-row')[:3]:
        repo_name = article.find('h2', class_='h3').text.strip().replace('\n', '').replace(' ', '')
        desc_p = article.find('p', class_='col-9')
        repos.append({
            "name": repo_name, 
            "url": f"https://github.com/{repo_name}", 
            "description": desc_p.text.strip() if desc_p else "Trending repository."
        })
    
    # Save for the next workflow step
    with open(REPOS_FILE, "w") as f:
        json.dump(repos, f)
    print("✅ Saved trending repos to", REPOS_FILE)

def generate_script():
    print("[2] Generating script...")
    with open(REPOS_FILE, "r") as f:
        repos = json.load(f)

    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = (
        "Write a natural, conversational 40-to-45-second spoken voiceover script for an Instagram Reel "
        "highlighting these 3 trending GitHub repos. Sound like an enthusiastic human developer talking "
        "to a friend—use natural phrasing, contractions, and smooth transitions. "
        "Rules: output ONLY the spoken words (no stage directions, no markdown, no asterisks, no emojis, "
        "no hashtags). Pronounce repo names naturally in plain words without slashes or hyphens "
        "(for example, say 'my cool tool' instead of 'user/my-cool-tool'). "
        "Start with a punchy hook, explain what makes each repo useful in 1-2 sentences, and end with a quick CTA:\n"
        + str(repos)
    )
    
    max_retries = 5
    for attempt in range(max_retries):
        try:
            response = client.models.generate_content(model='gemini-3.5-flash-lite', contents=prompt)
            script_text = response.text.replace('*', '').replace('#', '').strip()
            # Save for the next workflow step
            with open(SCRIPT_FILE, "w") as f:
                f.write(script_text)
            print("✅ Script generated and saved.")
            break
        except Exception as e:
            if "503" in str(e) or "UNAVAILABLE" in str(e):
                wait_time = 15 * (attempt + 1)
                print(f"Gemini API busy (503). Retrying in {wait_time}s...")
                time.sleep(wait_time)
                if attempt == max_retries - 1:
                    raise Exception("Gemini API failed after 5 attempts.")
            else:
                raise e

def _ensure_kokoro_models():
    cache_dir = os.path.expanduser("~/.cache/kokoro")
    os.makedirs(cache_dir, exist_ok=True)
    model_path = os.path.join(cache_dir, "kokoro-v1.0.onnx")
    voices_path = os.path.join(cache_dir, "voices-v1.0.bin")
    base_url = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
    for filename, dest in [("kokoro-v1.0.onnx", model_path), ("voices-v1.0.bin", voices_path)]:
        if not os.path.exists(dest):
            print(f"    Downloading {filename}...")
            with requests.get(f"{base_url}/{filename}", stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        f.write(chunk)
    return model_path, voices_path

def generate_audio():
    print("[3] Synthesizing Human-like Voice (Kokoro-82M ONNX) & Subtitles...")
    with open(SCRIPT_FILE, "r") as f:
        script_text = f.read()

    model_path, voices_path = _ensure_kokoro_models()
    kokoro = Kokoro(model_path, voices_path)
    samples, sample_rate = kokoro.create(script_text, voice=VOICE, speed=1.06, lang="en-us")
    sf.write(OUTPUT_AUDIO, samples, sample_rate)

    print("    Transcribing audio to generate exact subtitle timings...")
    model = whisper.load_model("base")
    result = model.transcribe(OUTPUT_AUDIO, word_timestamps=True)

    # Group words into punchy 2-3 word phrases for natural Reel captions
    words = []
    for segment in result["segments"]:
        for w in segment.get("words", []):
            txt = w["word"].strip()
            if txt:
                words.append({"text": txt, "start": w["start"], "end": w["end"]})

    phrases = []
    cur = []
    for w in words:
        if cur:
            gap = w["start"] - cur[-1]["end"]
            cur_len = sum(len(x["text"]) for x in cur)
            ends_sentence = cur[-1]["text"][-1] in ".!?,:;"
            if len(cur) >= 3 or cur_len + len(w["text"]) > 18 or gap > 0.25 or ends_sentence:
                phrases.append(cur)
                cur = []
        cur.append(w)
    if cur:
        phrases.append(cur)

    def fmt_time(s):
        h, m, sec, ms = int(s // 3600), int((s % 3600) // 60), int(s % 60), int((s % 1) * 1000)
        return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"

    with open(OUTPUT_SRT, "w", encoding="utf-8") as srt_file:
        for idx, phrase in enumerate(phrases, start=1):
            text = " ".join(x["text"] for x in phrase)
            srt_file.write(f"{idx}\n{fmt_time(phrase[0]['start'])} --> {fmt_time(phrase[-1]['end'])}\n{text}\n\n")
    print("✅ Voice and Subtitles generated.")

async def capture_visuals():
    print("[4] Capturing Dark-Mode Screenshots...")
    with open(REPOS_FILE, "r") as f:
        repos = json.load(f)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            viewport={'width': 1080, 'height': 2400},
            color_scheme='dark'
        )
        page = await context.new_page()
        for i, repo in enumerate(repos):
            await page.goto(repo["url"], wait_until="load", timeout=60000)
            await page.wait_for_timeout(2000)
            path = f"repo_{i}.png"
            await page.screenshot(path=path)
        await browser.close()
    print("✅ Screenshots captured.")

def _parse_srt(srt_path):
    with open(srt_path, "r", encoding="utf-8") as f:
        blocks = [b for b in f.read().strip().split("\n\n") if b.strip()]

    def to_sec(t_str):
        h, m, s_ms = t_str.split(":")
        return int(h) * 3600 + int(m) * 60 + int(s_ms.split(",")[0]) + int(s_ms.split(",")[1]) / 1000.0

    cues = []
    for block in blocks:
        lines = block.split("\n")
        if len(lines) >= 3:
            start_str, end_str = lines[1].split(" --> ")
            start = to_sec(start_str)
            end = max(start + 0.05, to_sec(end_str))
            cues.append({
                "start": round(start, 3),
                "duration": round(end - start, 3),
                "text": " ".join(lines[2:]).strip(),
            })
    return cues

def _build_hyperframes_project(repos, cues, total_dur):
    hf_dir = os.path.abspath("hf_project")
    assets_dir = os.path.join(hf_dir, "assets")
    if os.path.exists(hf_dir):
        shutil.rmtree(hf_dir)
    os.makedirs(assets_dir, exist_ok=True)

    shutil.copy2(OUTPUT_AUDIO, os.path.join(assets_dir, "voiceover.wav"))
    for i in range(len(repos)):
        shutil.copy2(f"repo_{i}.png", os.path.join(assets_dir, f"repo_{i}.png"))

    n_repos = max(1, len(repos))
    intro_dur = round(min(3.5, total_dur * 0.12), 2)
    outro_dur = round(min(3.0, total_dur * 0.10), 2)
    scroll_total = round(min(5.0, max(1.0, total_dur - intro_dur - outro_dur)), 2)
    scroll_start = intro_dur
    cards_start = round(scroll_start + scroll_total, 2)
    cards_total = round(max(1.0, total_dur - cards_start - outro_dur), 2)
    card_dur = round(cards_total / n_repos, 2)
    scroll_each = round(scroll_total / n_repos, 2)

    repo_chips_html = "".join(
        f'<span class="chip">{html.escape(r["name"])}</span>' for r in repos
    )

    scroll_scenes_html = []
    scroll_js_lines = []
    for i, r in enumerate(repos):
        s_start = round(scroll_start + i * scroll_each, 2)
        s_dur = scroll_each if i < n_repos - 1 else round(scroll_total - i * scroll_each, 2)
        scroll_scenes_html.append(f'''
        <div id="scroll-{i}" class="scene scroll-scene" data-start="{s_start}" data-duration="{s_dur}" data-track-index="1">
            <div class="live-pill"><span class="dot"></span> LIVE REPO PREVIEW &middot; {i+1}/{n_repos}</div>
            <div class="browser-frame">
                <div class="browser-bar">
                    <span class="traffic r"></span><span class="traffic y"></span><span class="traffic g"></span>
                    <span class="url-bar">github.com/{html.escape(r["name"])}</span>
                </div>
                <div class="browser-viewport">
                    <img id="scroll-img-{i}" class="scroll-img" src="assets/repo_{i}.png" alt="{html.escape(r['name'])}" />
                </div>
            </div>
        </div>''')
        scroll_js_lines.append(f'''
        (() => {{
            const tl = gsap.timeline({{ paused: true }});
            tl.fromTo("#scroll-img-{i}", {{ y: 0 }}, {{ y: -420, duration: {s_dur}, ease: "power1.inOut" }});
            window.__timelines["scroll-{i}"] = tl;
        }})();''')

    card_scenes_html = []
    card_js_lines = []
    for i, r in enumerate(repos):
        c_start = round(cards_start + i * card_dur, 2)
        c_dur = card_dur if i < n_repos - 1 else round(max(0.5, total_dur - outro_dur - c_start), 2)
        parts = r["name"].split("/", 1)
        owner = parts[0] if len(parts) == 2 else "github"
        repo_title = parts[1] if len(parts) == 2 else r["name"]
        desc = html.escape(r.get("description", "Trending Python repository."))
        card_scenes_html.append(f'''
        <div id="card-{i}" class="scene card-scene" data-start="{c_start}" data-duration="{c_dur}" data-track-index="1">
            <div class="card-glow"></div>
            <div class="repo-card" id="repo-card-{i}">
                <div class="card-top">
                    <span class="index-badge">0{i+1} / 0{n_repos}</span>
                    <span class="lang-badge">Python &bull; Trending</span>
                </div>
                <div class="owner-name">{html.escape(owner)} /</div>
                <h2 class="repo-title">{html.escape(repo_title)}</h2>
                <p class="repo-desc">{desc}</p>
                <div class="terminal-box">
                    <div class="term-line"><span class="prompt">$</span> git clone https://github.com/{html.escape(r["name"])}.git</div>
                    <div class="term-line dim">Cloning into '{html.escape(repo_title)}'... done.</div>
                </div>
                <div class="progress-track"><div class="progress-fill" id="prog-{i}"></div></div>
            </div>
        </div>''')
        card_js_lines.append(f'''
        (() => {{
            const tl = gsap.timeline({{ paused: true }});
            tl.fromTo("#repo-card-{i}", {{ y: 50, opacity: 0, scale: 0.96 }}, {{ y: 0, opacity: 1, scale: 1, duration: 0.45, ease: "power3.out" }});
            tl.fromTo("#prog-{i}", {{ scaleX: 0 }}, {{ scaleX: 1, duration: {c_dur}, ease: "none" }}, 0);
            window.__timelines["card-{i}"] = tl;
        }})();''')

    subs_html = "\n".join(
        f'<div class="subtitle" data-start="{c["start"]}" data-duration="{c["duration"]}" data-track-index="3"><span>{html.escape(c["text"])}</span></div>'
        for c in cues
    )

    outro_start = round(max(0, total_dur - outro_dur), 2)
    html_content = f'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>Trending GitHub Repos</title>
<script src="https://cdn.jsdelivr.net/npm/gsap@3.12.5/dist/gsap.min.js"></script>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    background: #07090f;
    color: #f8fafc;
    font-family: "Liberation Sans", system-ui, -apple-system, sans-serif;
    overflow: hidden;
  }}
  #root {{
    position: relative;
    width: 1080px;
    height: 1920px;
    background: radial-gradient(circle at 20% 15%, rgba(56, 189, 248, 0.16), transparent 45%),
                radial-gradient(circle at 80% 80%, rgba(168, 85, 247, 0.16), transparent 45%),
                #07090f;
    overflow: hidden;
  }}
  .grid-bg {{
    position: absolute; inset: 0;
    background-image: linear-gradient(rgba(255,255,255,0.03) 1px, transparent 1px),
                      linear-gradient(90deg, rgba(255,255,255,0.03) 1px, transparent 1px);
    background-size: 64px 64px;
    pointer-events: none;
  }}
  .scene {{
    position: absolute; inset: 0;
    display: flex; flex-direction: column;
    align-items: center; justify-content: center;
    padding: 80px 64px;
  }}
  .hook-pill {{
    background: rgba(56, 189, 248, 0.15);
    border: 2px solid rgba(56, 189, 248, 0.5);
    color: #7dd3fc;
    font-size: 30px; font-weight: 700; letter-spacing: 3px;
    padding: 14px 32px; border-radius: 999px;
    margin-bottom: 42px; text-transform: uppercase;
  }}
  .hook-title {{
    font-size: 86px; font-weight: 800; line-height: 1.08;
    text-align: center; letter-spacing: -2px;
    margin-bottom: 48px;
  }}
  .hook-title span {{ color: #FFE84D; }}
  .chips {{ display: flex; flex-wrap: wrap; gap: 16px; justify-content: center; }}
  .chip {{
    background: rgba(255,255,255,0.07);
    border: 1px solid rgba(255,255,255,0.14);
    padding: 14px 26px; border-radius: 16px;
    font-size: 28px; color: #cbd5e1; font-weight: 600;
  }}
  .live-pill {{
    display: flex; align-items: center; gap: 14px;
    background: rgba(15, 23, 42, 0.9);
    border: 2px solid rgba(239, 68, 68, 0.6);
    padding: 14px 30px; border-radius: 999px;
    font-size: 28px; font-weight: 700; letter-spacing: 2px;
    margin-bottom: 28px;
  }}
  .dot {{
    width: 16px; height: 16px; border-radius: 50%;
    background: #ef4444; box-shadow: 0 0 14px #ef4444;
  }}
  .browser-frame {{
    width: 940px; height: 1180px;
    border-radius: 28px;
    border: 2px solid rgba(255,255,255,0.15);
    background: #0d1117;
    overflow: hidden;
    box-shadow: 0 30px 90px rgba(0,0,0,0.65);
    margin-bottom: 200px;
  }}
  .browser-bar {{
    height: 64px; background: #161b22;
    display: flex; align-items: center; gap: 12px; padding: 0 24px;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }}
  .traffic {{ width: 16px; height: 16px; border-radius: 50%; }}
  .r {{ background: #ff5f56; }} .y {{ background: #ffbd2e; }} .g {{ background: #27c93f; }}
  .url-bar {{
    margin-left: 16px; color: #8b949e; font-size: 24px;
    background: #0d1117; padding: 8px 20px; border-radius: 10px; flex: 1;
  }}
  .browser-viewport {{ width: 100%; height: 1116px; overflow: hidden; position: relative; }}
  .scroll-img {{ width: 100%; display: block; }}
  .repo-card {{
    width: 940px;
    background: rgba(17, 24, 39, 0.88);
    border: 2px solid rgba(255,255,255,0.12);
    border-radius: 36px;
    padding: 58px;
    box-shadow: 0 30px 90px rgba(0,0,0,0.55);
    margin-bottom: 220px;
  }}
  .card-top {{
    display: flex; justify-content: space-between; align-items: center;
    margin-bottom: 40px;
  }}
  .index-badge {{
    font-size: 32px; font-weight: 800; color: #07090f;
    background: #FFE84D; padding: 10px 26px; border-radius: 999px;
  }}
  .lang-badge {{
    font-size: 28px; color: #94a3b8; font-weight: 600;
  }}
  .owner-name {{ font-size: 38px; color: #7dd3fc; font-weight: 600; margin-bottom: 10px; }}
  .repo-title {{ font-size: 74px; font-weight: 800; line-height: 1.08; margin-bottom: 28px; word-break: break-word; }}
  .repo-desc {{ font-size: 38px; line-height: 1.45; color: #cbd5e1; margin-bottom: 42px; }}
  .terminal-box {{
    background: #05070c; border: 1px solid rgba(255,255,255,0.1);
    border-radius: 20px; padding: 28px 32px;
    font-family: monospace; font-size: 25px; line-height: 1.6;
    margin-bottom: 38px; overflow: hidden;
  }}
  .prompt {{ color: #4ade80; margin-right: 10px; }}
  .dim {{ color: #64748b; }}
  .progress-track {{
    width: 100%; height: 10px; border-radius: 999px;
    background: rgba(255,255,255,0.1); overflow: hidden;
  }}
  .progress-fill {{
    width: 100%; height: 100%; background: linear-gradient(90deg, #38bdf8, #FFE84D);
    transform-origin: left center;
  }}
  .subtitle {{
    position: absolute;
    left: 70px; right: 70px; bottom: 380px;
    text-align: center;
    pointer-events: none;
  }}
  .subtitle span {{
    display: inline-block;
    font-size: 72px; font-weight: 800; line-height: 1.18;
    color: #FFE84D;
    text-shadow: -4px -4px 0 #000, 4px -4px 0 #000, -4px 4px 0 #000, 4px 4px 0 #000, 0 8px 24px rgba(0,0,0,0.85);
  }}
</style>
</head>
<body>
  <div id="root" data-composition-id="insta-reel" data-width="1080" data-height="1920" data-fps="30" data-duration="{total_dur}">
    <div class="grid-bg"></div>

    <div id="intro" class="scene" data-start="0" data-duration="{intro_dur}" data-track-index="1">
      <div class="hook-pill">GitHub Trending &bull; Today</div>
      <h1 class="hook-title">3 Python Repos<br/><span>Blowing Up</span> Right Now</h1>
      <div class="chips">{repo_chips_html}</div>
    </div>

    {"".join(scroll_scenes_html)}
    {"".join(card_scenes_html)}

    <div id="outro" class="scene" data-start="{outro_start}" data-duration="{outro_dur}" data-track-index="1">
      <div class="hook-pill">Daily Open-Source Drops</div>
      <h1 class="hook-title">Follow For<br/><span>More Repos</span></h1>
    </div>

    {subs_html}

    <audio id="voiceover" data-start="0" data-duration="{total_dur}" data-track-index="0" src="assets/voiceover.wav"></audio>
  </div>

  <script>
    window.__timelines = window.__timelines || {{}};
    if (window.gsap) {{
      (() => {{
        const tl = gsap.timeline({{ paused: true }});
        tl.fromTo("#intro .hook-title", {{ y: 40, opacity: 0 }}, {{ y: 0, opacity: 1, duration: 0.5, ease: "power3.out" }});
        tl.fromTo("#intro .chip", {{ y: 24, opacity: 0 }}, {{ y: 0, opacity: 1, duration: 0.4, stagger: 0.12, ease: "power2.out" }}, 0.25);
        window.__timelines["intro"] = tl;
      }})();
      {"".join(scroll_js_lines)}
      {"".join(card_js_lines)}
    }}
  </script>
</body>
</html>'''

    with open(os.path.join(hf_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html_content)
    return hf_dir

def assemble_video():
    print("[5] Rendering Video with HyperFrames...")
    with open(REPOS_FILE, "r") as f:
        repos = json.load(f)

    audio_info = sf.info(OUTPUT_AUDIO)
    total_dur = round(audio_info.duration, 2)
    cues = _parse_srt(OUTPUT_SRT)
    hf_dir = _build_hyperframes_project(repos, cues, total_dur)

    out_path = os.path.abspath(OUTPUT_VIDEO)
    subprocess.run(
        ["npx", "--yes", "hyperframes", "render", "--output", out_path, "--fps", "30"],
        cwd=hf_dir,
        check=True,
    )
    print("✅ Video rendered with HyperFrames.")

def publish_video():
    print("[6] Publishing to Instagram...")
    api_version = "v19.0"
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        print("Skipping publish: Missing Instagram secrets.")
        return

    # 1. Upload to a temporary public host to bypass Meta IP blocks
    print("    Uploading to temporary host to get public URL...")
    with open(OUTPUT_VIDEO, "rb") as f:
        upload_req = requests.post(
            "https://catbox.moe/user/api.php",
            data={"reqtype": "fileupload"},
            files={"fileToUpload": f}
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
            "caption": "Trending Repos! 🚀 #github #coding",
            "share_to_feed": "true", # <-- Forces Meta to route it to the feed properly
            "access_token": IG_ACCESS_TOKEN
        }
    ).json()

    if "id" not in res:
        raise Exception(f"Failed to create IG container: {res}")
        
    container_id = res["id"]
    
    # 3. Wait for Meta's servers to download and process the video
    print("    Waiting for Meta to process the video...")
    for _ in range(30): # Give it up to 7.5 minutes
        status_res = requests.get(
            f"https://graph.facebook.com/{api_version}/{container_id}", 
            params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN}
        ).json()
        status = status_res.get("status_code")
        
        if status == "FINISHED": 
            print("    Processing complete. Waiting 60s for Meta's backend to sync...")
            time.sleep(60) # <--- The magic fix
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
            data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN}
        ).json()
        
        if "id" in pub_res: 
            print(f"✅ Published! Reel ID: {pub_res.get('id')}")
            return # Exit the function completely on success
            
        print(f"    Publish attempt {attempt + 1} failed: {pub_res}")
        if attempt < 2:
            print("    Retrying in 30 seconds...")
            time.sleep(30)
            
    # If it fails 3 times, throw the error
    raise Exception(f"Publish failed after 3 attempts: {pub_res}")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Please provide a step to execute (e.g., python main.py fetch)")
        sys.exit(1)
        
    step = sys.argv[1]
    
    if step == "fetch": fetch_repos()
    elif step == "script": generate_script()
    elif step == "audio": generate_audio()
    elif step == "visuals": asyncio.run(capture_visuals())
    elif step == "video": assemble_video()
    elif step == "publish": publish_video()
    else: print(f"Unknown step: {step}")
