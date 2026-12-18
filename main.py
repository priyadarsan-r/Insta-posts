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
from playwright.async_api import async_playwright
from moviepy.editor import ImageClip, AudioFileClip, TextClip, CompositeVideoClip, concatenate_videoclips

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

def _make_vignette_overlay(width=1080, height=1920):
    """Create a subtle top/bottom dark gradient overlay so text and badges stay readable."""
    arr = np.zeros((height, width, 4), dtype=np.uint8)
    # Top gradient (0..320px)
    top_h = 320
    alpha_top = np.linspace(150, 0, top_h, dtype=np.uint8)[:, None]
    arr[:top_h, :, 3] = alpha_top
    # Bottom gradient (1100..1920px)
    bot_start = 1100
    bot_h = height - bot_start
    alpha_bot = np.linspace(0, 190, bot_h, dtype=np.uint8)[:, None]
    arr[bot_start:, :, 3] = alpha_bot
    return arr

def assemble_video():
    print("[5] Rendering Video...")
    with open(REPOS_FILE, "r") as f:
        repos = json.load(f)

    audio = AudioFileClip(OUTPUT_AUDIO)
    n_repos = len(repos)
    fade_dur = 0.35
    # Account for crossfade overlap so total duration matches audio.duration
    time_per_image = (audio.duration + fade_dur * max(0, n_repos - 1)) / n_repos

    bg_clips = []
    badge_clips = []
    for i, repo in enumerate(repos):
        img = f"repo_{i}.png"
        # Smooth vertical scroll/pan across the 1080x2400 capture inside 1080x1920 frame
        scroll_clip = (
            ImageClip(img)
            .set_duration(time_per_image)
            .set_position(lambda t, d=time_per_image: ('center', int(-480 * (t / max(d, 0.01)))))
        )
        framed = CompositeVideoClip([scroll_clip], size=(1080, 1920)).set_duration(time_per_image)
        if i > 0:
            framed = framed.crossfadein(fade_dur)
        bg_clips.append(framed)

        # Repo title pill in upper safe zone
        seg_start = i * (time_per_image - fade_dur)
        seg_dur = time_per_image if i == n_repos - 1 else (time_per_image - fade_dur)
        badge = (
            TextClip(
                f" {i + 1}/{n_repos}  {repo['name']} ",
                fontsize=44,
                color='white',
                font='Liberation-Sans-Bold',
                bg_color='rgba(20, 20, 28, 0.85)',
                method='label'
            )
            .set_start(seg_start)
            .set_duration(seg_dur)
            .set_position(('center', 170))
        )
        badge_clips.append(badge)

    base_video = concatenate_videoclips(bg_clips, method="compose", padding=-fade_dur).set_audio(audio)
    vignette = ImageClip(_make_vignette_overlay(), ismask=False).set_duration(audio.duration)

    with open(OUTPUT_SRT, 'r', encoding='utf-8') as f:
        blocks = [b for b in f.read().strip().split('\n\n') if b.strip()]

    subtitle_clips = []
    for block in blocks:
        lines = block.split('\n')
        if len(lines) >= 3:
            start_str, end_str = lines[1].split(' --> ')
            def to_sec(t_str):
                h, m, s_ms = t_str.split(':')
                return int(h)*3600 + int(m)*60 + int(s_ms.split(',')[0]) + int(s_ms.split(',')[1])/1000.0

            txt_clip = TextClip(
                " ".join(lines[2:]),
                fontsize=80,
                color='#FFE84D',
                font='Liberation-Sans-Bold',
                stroke_color='black',
                stroke_width=5,
                method='caption',
                size=(940, None),
                align='center'
            )
            txt_clip = (
                txt_clip
                .set_start(to_sec(start_str))
                .set_end(to_sec(end_str))
                .set_position(('center', 1240))
            )
            subtitle_clips.append(txt_clip)

    final_video = CompositeVideoClip([base_video, vignette] + badge_clips + subtitle_clips, size=(1080, 1920))
    final_video = final_video.set_duration(audio.duration)

    final_video.write_videofile(
        OUTPUT_VIDEO,
        fps=30,
        codec="libx264",
        audio_codec="aac",
        audio_fps=44100,
        audio_bitrate="192k",
        ffmpeg_params=["-pix_fmt", "yuv420p", "-profile:v", "main"]
    )
    print("✅ Video rendered.")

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
