import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone

import openpyxl
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

from reel_audio import mix_command, synthesize_voice, write_effects, write_music
from reel_footage import assign_footage, capture_shots
from reel_script import (
    FACT_CHECK_PROMPT, JARGON, SCORE_PROMPT, SCRIPT_PROMPT, FactCheck, ReelScript, RepoScores, add_homepages,
    build_scenes, claims, fetch_repo_facts, rank_repos, script_problems,
    secret_names, style_problems,
)

# --- SECRETS & CONFIG ---
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
IG_USER_ID = os.environ.get("IG_USER_ID")
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")

EXCEL_FILE = "posted_repos.xlsx"
REPOS_FILE = "repos.json"
MAX_CANDIDATES = 40
STORYBOARD_FILE = "storyboard.json"
OUTPUT_VIDEO = "final_reel.mp4"
OUTPUT_COVER = "cover.jpg"
REEL_DIR = "reel"
BUILD_DIR = "build"
SHOTS_DIR = os.path.join(BUILD_DIR, "shots")
VOICE_FILE = os.path.join(BUILD_DIR, "voice.wav")
MUSIC_FILE = os.path.join(BUILD_DIR, "music.wav")
EFFECTS_FILE = os.path.join(BUILD_DIR, "effects.wav")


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


def _gemini_json(client, prompt, schema):
    resp = _gemini_with_retry(client, prompt, types.GenerateContentConfig(
        response_mime_type="application/json", response_schema=schema, temperature=0.7))
    return schema.model_validate_json(resp.text)


def _ensure_excel_and_load_seen(excel_path=EXCEL_FILE):
    if not os.path.exists(excel_path):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Posted Repos"
        ws.append(["Repo Name", "URL", "Description", "Posted At (UTC)", "Comment Keyword"])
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


def _used_keywords(excel_path=EXCEL_FILE):
    """Comment keywords of earlier Reels. Reusing one could send viewers the wrong link."""
    used = set()
    if os.path.exists(excel_path):
        wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
        for row in wb.active.iter_rows(min_row=2, values_only=True):
            if row and row[0]:
                used.add(str(row[4]).upper() if len(row) > 4 and row[4] else _repo_keyword(row[0]))
        wb.close()
    return used


def _append_repo_to_excel(repo_name, url="", description="", keyword="", excel_path=EXCEL_FILE):
    seen = _ensure_excel_and_load_seen(excel_path)
    norm = repo_name.strip().lower()
    if norm in seen:
        print(f"    {repo_name} already exists in {excel_path}, skipping duplicate append.")
        return
    wb = openpyxl.load_workbook(excel_path)
    ws = wb.active
    ws["E1"] = "Comment Keyword"
    ws.append([
        repo_name,
        url or f"https://github.com/{repo_name}",
        description,
        datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        keyword,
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
            if len(repos) >= MAX_CANDIDATES:
                break
        if len(repos) >= MAX_CANDIDATES:
            break

    if not repos:
        print("⚠️ All trending repos were already in Excel; falling back to top daily repos.")
        repos = first_page_fallback

    with open(REPOS_FILE, "w", encoding="utf-8") as f:
        json.dump(repos, f, indent=2)
    print(f"✅ Saved {len(repos)} fresh trending repo(s) to {REPOS_FILE}: {[r['name'] for r in repos]}")


def _write_script(client, facts, used_keywords):
    """A script that keeps the format and only says what the project's page backs, or None after five tries."""
    prompt = SCRIPT_PROMPT.format(**{**facts, "used_keywords": ", ".join(sorted(used_keywords)) or "none", "license": facts["license"] or "unknown",
                                     "jargon": ", ".join(sorted(JARGON))})
    problems, usable = [], None
    for _ in range(5):
        retry_note = "\n\nFix these problems from your last try:\n- " + "\n- ".join(problems) if problems else ""
        script = _gemini_json(client, prompt + retry_note, ReelScript)
        misfits, style = script_problems(script, facts, used_keywords), style_problems(script)
        if not misfits:
            check = _gemini_json(client, FACT_CHECK_PROMPT.format(
                **{**facts, "license": facts["license"] or "unknown"},
                lines="\n".join(claims(script) + script.instagram_caption.splitlines())), FactCheck)
            misfits = [f"not backed by the project's own text: '{c.line}' ({c.reason})" for c in check.lines if not c.supported]
        if not misfits:
            usable = script
            if not style:
                break
        problems = misfits + style
        print(f"    Script needs another try: {problems}")
    return usable


def generate_script():
    print("[2] Choosing a repo and writing the scene script...")
    with open(REPOS_FILE, "r", encoding="utf-8") as f:
        repos = json.load(f)

    client = genai.Client(api_key=GEMINI_API_KEY)
    listing = json.dumps(repos, indent=2, ensure_ascii=False)
    add_homepages(repos)
    used_keywords = _used_keywords()
    # Some projects cannot be described without their name, such as prompts.chat, so the next one gets its turn
    for repo in rank_repos(repos, _gemini_json(client, SCORE_PROMPT.format(repos=listing), RepoScores).scores)[:3]:
        facts = fetch_repo_facts(repo)
        script = _write_script(client, facts, used_keywords)
        if script:
            break
        print(f"    No usable script for {repo['name']}, trying the next project.")
    else:
        raise RuntimeError("No usable, fact-checked script for the best three projects.")

    storyboard = {
        "repo_name": repo["name"],
        "facts": {k: v for k, v in facts.items() if k != "readme"},
        "instagram_caption": script.instagram_caption,
        "hashtags": script.hashtags,
        "keyword": script.keyword.upper(),
        "cover": {"title": script.cover_title, "accent": script.cover_accent},
        "secret_names": secret_names(facts, script.product_name),
        "scenes": build_scenes(script, facts),
    }
    _save_storyboard(storyboard)
    print(f"✅ Script saved for {repo['name']}:")
    for scene in storyboard["scenes"]:
        print(f"    [{scene['kind']}] {scene['voice']}")


def _load_storyboard():
    with open(STORYBOARD_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_storyboard(storyboard):
    with open(STORYBOARD_FILE, "w", encoding="utf-8") as f:
        json.dump(storyboard, f, indent=2, ensure_ascii=False)


def generate_audio():
    print("[3] Recording the voiceover, music and sound effects...")
    os.makedirs(BUILD_DIR, exist_ok=True)
    storyboard = _load_storyboard()
    scenes = storyboard["scenes"]
    total = synthesize_voice(scenes, VOICE_FILE)

    for scene in scenes:  # subtitles show the keyword exactly as it should be typed
        for word in scene["words"] if scene.get("cta") == "comment" else []:
            if word["t"].strip(",").upper() == storyboard["keyword"]:
                word["t"] = word["t"].upper()

    # Each picture changes just before its line is spoken
    for scene, following in zip(scenes, scenes[1:] + [None]):
        scene["from"] = 0 if scene is scenes[0] else round(scene["start"] - 0.07, 3)
        scene["to"] = round(following["start"] - 0.07, 3) if following else total
    storyboard["total"] = total

    write_music(total, MUSIC_FILE)
    write_effects(
        total,
        cuts=[s["from"] for s in scenes[2:] if not s.get("cta")],
        hits=[0, scenes[1]["from"], next(s["from"] for s in scenes if s.get("cta"))],
        pops=[s["from"] + 0.35 for s in scenes if s.get("label") or s.get("cta")],
        path=EFFECTS_FILE,
    )
    _save_storyboard(storyboard)
    print(f"✅ Audio ready ({total:.1f}s).")


def capture_visuals():
    print("[4] Recording the project...")
    storyboard = _load_storyboard()
    shots = capture_shots(storyboard["facts"], storyboard["secret_names"], SHOTS_DIR)
    assign_footage(storyboard["scenes"], shots)
    _save_storyboard(storyboard)
    print(f"✅ {len(shots)} shot(s) recorded.")


def _write_presenter_frames(folder):
    from presenter_data import PRESENTER_MP4_B64

    clip = os.path.join(BUILD_DIR, "presenter.mp4")
    with open(clip, "wb") as f:
        f.write(base64.b64decode(PRESENTER_MP4_B64))
    os.makedirs(folder)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", clip, "-vf", "scale=1080:1920:flags=lanczos,unsharp=5:5:0.5",
         "-q:v", "3", "-start_number", "0", os.path.join(folder, "%04d.jpg")], check=True)
    return len(os.listdir(folder))


def _cover_shot(scenes):
    """The clearest picture of the product: a README demo if there is one, else the first recording."""
    shots = [s["shot"] for s in scenes if s.get("shot")]
    return next((s for s in shots if s["kind"] == "clip"), shots[0])


def assemble_video():
    print("[5] Rendering the Reel...")
    storyboard = _load_storyboard()
    public = os.path.join(REEL_DIR, "public")
    shutil.rmtree(public, ignore_errors=True)
    shutil.copytree(SHOTS_DIR, public)
    props = {
        "scenes": storyboard["scenes"],
        "total": storyboard["total"],
        "keyword": storyboard["keyword"],
        "cover": {**storyboard["cover"], "shot": _cover_shot(storyboard["scenes"])},
        "presenterFrames": _write_presenter_frames(os.path.join(public, "presenter")),
    }
    props_path = os.path.abspath(os.path.join(BUILD_DIR, "props.json"))
    with open(props_path, "w", encoding="utf-8") as f:
        json.dump(props, f, ensure_ascii=False)

    raw_video = os.path.abspath(os.path.join(BUILD_DIR, "raw.mp4"))
    options = [f"--props={props_path}", "--image-format=jpeg", "--jpeg-quality=92", "--log=warn"]
    if os.environ.get("CHROME_PATH"):
        options.append(f"--browser-executable={os.environ['CHROME_PATH']}")
    remotion = ["npx", "remotion"]
    subprocess.run([*remotion, "render", "src/index.jsx", "Reel", raw_video, "--codec=h264", "--crf=16", *options],
                   cwd=REEL_DIR, check=True)
    subprocess.run([*remotion, "still", "src/index.jsx", "Cover", os.path.abspath(OUTPUT_COVER), *options],
                   cwd=REEL_DIR, check=True)
    subprocess.run(mix_command(raw_video, VOICE_FILE, MUSIC_FILE, EFFECTS_FILE, OUTPUT_VIDEO, storyboard["total"]), check=True)
    print(f"✅ Reel rendered: {OUTPUT_VIDEO}")

    facts = storyboard["facts"]
    _append_repo_to_excel(facts["name"], f"https://github.com/{facts['name']}", facts["description"], storyboard["keyword"])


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

    prose_lines = prose_lines[:4]
    keyword = storyboard.get("keyword") or _repo_keyword(repo_name)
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
        if len(tags) >= 5:
            break

    fallbacks = ["#python", "#github", "#opensource", "#coding", "#devtools", "#programming"]
    for fb in fallbacks:
        if len(tags) >= 4:
            break
        key = fb.lstrip("#")
        if key not in seen:
            seen.add(key)
            tags.append(fb)

    return "\n".join(prose_lines + cta_lines + [" ".join(tags)])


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


def _report_ai_label(media_id, api_version):
    """The Reel is already live, so a failed check is only reported."""
    try:
        res = requests.get(f"https://graph.facebook.com/{api_version}/{media_id}",
                           params={"fields": "is_ai_generated"},
                           headers={"Authorization": f"Bearer {IG_ACCESS_TOKEN}"}, timeout=60).json()
        print("    AI label is on." if res.get("is_ai_generated") else "::warning::The Reel was posted without its AI label.")
    except (requests.RequestException, ValueError):
        print("    AI label could not be checked.")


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

    # A cover problem must never stop a post. Without one, Instagram shows the hook title.
    cover_url = next(_upload_video_urls(OUTPUT_COVER), None) if os.path.exists(OUTPUT_COVER) else None

    def create_container(video_url, cover_url):
        cover = {"cover_url": cover_url} if cover_url else {"thumb_offset": "1000"}
        return requests.post(
            f"https://graph.facebook.com/{api_version}/{IG_USER_ID}/media",
            data={
                "media_type": "REELS",
                "video_url": video_url,
                "caption": caption,
                "share_to_feed": "true",
                # Instagram requires this for a realistic AI voice, and stops recommending Reels without it
                "is_ai_generated": "true",
                "access_token": IG_ACCESS_TOKEN,
                **cover,
            },
            timeout=60,
        ).json()

    container_id = None
    for video_url in _upload_video_urls(OUTPUT_VIDEO):
        print("    Creating Instagram Container...")
        res = create_container(video_url, cover_url)
        if "id" not in res and cover_url:
            print(f"    Cover was not accepted ({res}); continuing without it.")
            cover_url = None
            res = create_container(video_url, None)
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
                print("    Meta processing ERROR for this host; trying next host without the cover...")
                cover_url = None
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
            _report_ai_label(pub_res["id"], api_version)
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
        capture_visuals()
    elif step == "video":
        assemble_video()
    elif step == "publish":
        publish_video()
    else:
        print(f"Unknown step: {step}")
