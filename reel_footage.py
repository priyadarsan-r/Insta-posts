"""Record what a project really looks like: its website, README demos and GitHub page.

Each shot is a folder of numbered JPEG frames, which the Remotion project plays back.
A shot that fails is skipped. The Reel is stopped only if none could be recorded.
"""
import csv
import glob
import io
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from PIL import Image, ImageStat

from reel_script import OPEN_LICENSES, _github, name_pattern

VIEW_W, VIEW_H, SCALE = 800, 940, 1.5
SCROLL_FRAMES = 150
MAX_MEDIA_BYTES = 40 * 1024 * 1024
# Homepages that show a chat, a shop or an app list instead of the product
NOT_PRODUCT_SITES = ("github.com", "t.me", "discord.gg", "discord.com", "x.com", "twitter.com", "www.npmjs.com", "pypi.org")
README_HOSTS = ("raw.githubusercontent.com", "github.com", "user-images.githubusercontent.com")
# Cookie banners, chat bubbles and other companies' ads do not belong in the recording
HIDE_OVERLAYS = """
[id*="cookie" i],[class*="cookie" i],[id*="consent" i],[class*="consent" i],[id*="onetrust" i],
[class*="intercom" i],[id*="crisp" i],iframe[title*="chat" i],
[id*="carbon" i],[class*="carbon" i],[class*="adsbygoogle" i],[id^="google_ads" i],iframe[src*="ads" i],[class~="ad" i],[class~="ads" i]{display:none!important}
::-webkit-scrollbar{display:none}html{scroll-behavior:auto!important}
.Layout-sidebar{display:none!important}.Layout{display:block!important}
"""


# Logos usually show the name, so they are blurred along with every mention of it in the text
BLUR_LOGOS = """
header img,header svg,nav img,nav svg,[class*="logo" i],[id*="logo" i],img[alt*="logo" i],img[src*="logo" i],
.secret-name{filter:blur(24px)!important}
span.secret-name{filter:blur(12px)!important}
"""
BLUR_NAMES = """(pattern) => {
    const secret = new RegExp(pattern, 'gi');
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) if (walker.currentNode.data.search(secret) >= 0) nodes.push(walker.currentNode);
    for (const node of nodes) {
        if (!node.parentElement || ['SCRIPT', 'STYLE'].includes(node.parentElement.tagName)) continue;
        // Gradient text is painted by the element around it, so that element has to be blurred
        for (let el = node.parentElement, i = 0; el && i < 3; el = el.parentElement, i++) {
            if (getComputedStyle(el).webkitBackgroundClip === 'text') el.classList.add('secret-name');
        }
        const parts = document.createDocumentFragment();
        let last = 0;
        for (const match of node.data.matchAll(secret)) {
            const span = document.createElement('span');
            span.className = 'secret-name';
            span.style.display = 'inline-block';
            // Large blurred words can still be read, so the letters are swapped as well
            span.textContent = [...match[0]].map((c, i) => 'nxosuzec'[(c.charCodeAt(0) * 7 + i * 3) % 8]).join('');
            parts.append(node.data.slice(last, match.index), span);
            last = match.index + match[0].length;
        }
        parts.append(node.data.slice(last));
        node.replaceWith(parts);
    }
    for (const img of document.images) {
        if ((img.alt + ' ' + img.src.split('/').pop()).search(secret) >= 0 && img.width < 500) img.classList.add('secret-name');
    }
}"""
# Share of letters outside the Latin alphabet. Viewers could not read such a page
FOREIGN_SHARE = """() => {
    const letters = document.body.innerText.match(/\\p{L}/gu) || [];
    return letters.filter((c) => !/\\p{Script=Latin}/u.test(c)).length / Math.max(1, letters.length);
}"""
OCR_EVERY = 5


def _frames(folder):
    return sorted(glob.glob(os.path.join(folder, "*.jpg")))


def _is_blank(path):
    return max(ImageStat.Stat(Image.open(path).convert("RGB")).stddev) < 6


def _record_page(browser, url, folder, secret, dark=False):
    """Scroll slowly through a page, taking one screenshot per frame."""
    page = browser.new_page(viewport={"width": VIEW_W, "height": VIEW_H}, device_scale_factor=SCALE,
                            color_scheme="dark" if dark else "light", locale="en-US")
    try:
        resp = page.goto(url, wait_until="domcontentloaded", timeout=30000)
        if not resp or resp.status >= 400:
            raise RuntimeError(f"page answered {resp.status if resp else 'nothing'}")
        page.wait_for_timeout(4000)
        if page.evaluate(FOREIGN_SHARE) > 0.3:
            raise RuntimeError("page is not in English")
        page.add_style_tag(content=HIDE_OVERLAYS + BLUR_LOGOS)
        page.evaluate(BLUR_NAMES, secret)
        # GitHub pages start at the README instead of the file list; no page scrolls into its footer
        start, end = page.evaluate("""() => {
            const top = (el) => el ? el.getBoundingClientRect().top + scrollY : null;
            const limit = document.documentElement.scrollHeight;
            const footers = [...document.querySelectorAll('footer')].map(top).filter((y) => y > innerHeight);
            const first = location.hostname === 'github.com' ? top(document.querySelector('article.markdown-body')) : 0;
            return [Math.max(0, (first || 0) - 70), Math.min(limit, ...footers) - innerHeight];
        }""")
        distance = max(0, min(end - start, 1800))
        inner_scroll = distance < 100  # the page scrolls inside a panel, or not at all
        page.mouse.move(VIEW_W / 2, VIEW_H / 2)
        for i in range(SCROLL_FRAMES):
            p = i / (SCROLL_FRAMES - 1)
            if inner_scroll:
                page.mouse.wheel(0, 8)
            else:
                page.evaluate("y => window.scrollTo(0, y)", start + distance * p * p * (3 - 2 * p))
            page.screenshot(path=os.path.join(folder, f"{i:04d}.jpg"), type="jpeg", quality=90)
            if i == 0 and _is_blank(os.path.join(folder, "0000.jpg")):
                raise RuntimeError("page is blank")
    finally:
        page.close()


def _find_showcase(browser, home):
    """A page on the same website that shows the product, such as examples or features."""
    page = browser.new_page()
    try:
        page.goto(home, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2000)
        links = page.evaluate("[...document.querySelectorAll('a[href]')].map((a) => [a.innerText.trim().toLowerCase(), a.href])")
    finally:
        page.close()
    host = urlparse(home).hostname
    for wanted in ("demo", "examples", "gallery", "showcase", "templates", "features", "screenshots"):
        for text, url in links:
            clean = url.split("#")[0].rstrip("/")
            if wanted in text and len(text) < 30 and urlparse(url).hostname == host and clean != home.split("#")[0].rstrip("/"):
                return clean
    return None


def _is_advert(tag, url, owner):
    """Sponsor banners and other people's projects sit among a README's pictures and would look like the project itself."""
    parsed = urlparse(url)
    path = parsed.path.lower()
    if parsed.hostname in ("github.com", "raw.githubusercontent.com") and not path.startswith(("/user-attachments/", f"/{owner.lower()}/")):
        return True
    link, heading = tag.find_parent("a", href=True), tag.find_previous(["h1", "h2", "h3", "h4"])
    return bool(
        re.search(r"sponsor|backers", f"{path} {tag.get('alt', '')}", re.IGNORECASE)
        or (heading and re.search(r"sponsor|backers|supporters|partners", heading.get_text(), re.IGNORECASE))
        or (link and re.search(r"[?&](aff|ref|via|utm_\w+)=", link["href"])))


def _readme_media(name):
    """Demo images and clips in the README, animated ones first. Badges, logos and adverts are left out."""
    soup = BeautifulSoup(_github(f"/repos/{name}/readme", "application/vnd.github.html+json").text, "html.parser")
    base = f"https://raw.githubusercontent.com/{name}/HEAD/"
    found = []
    for tag in soup.find_all(["img", "video"]):
        src = tag.get("data-canonical-src") or tag.get("src") or ""
        url = urljoin("https://github.com/" if src.startswith("/") else base, src)
        url = url.replace(f"github.com/{name}/blob/", f"github.com/{name}/raw/")
        path = urlparse(url).path.lower()
        if urlparse(url).hostname not in README_HOSTS or path.endswith(".svg") or "badge" in path or "logo" in path \
                or _is_advert(tag, url, name.split("/")[0]):
            continue
        found.append((0 if tag.name == "video" or path.endswith((".gif", ".mp4", ".webm")) else 1, len(found), url))
    return list(dict.fromkeys(url for _, _, url in sorted(found)))


def _save_media(url, folder):
    source = folder + ".src"
    size = 0
    with requests.get(url, stream=True, timeout=40) as resp:
        resp.raise_for_status()
        with open(source, "wb") as f:
            for chunk in resp.iter_content(1 << 18):
                size += len(chunk)
                if size > MAX_MEDIA_BYTES:
                    raise RuntimeError("file is too large")
                f.write(chunk)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-t", "6", "-i", source, "-vf",
         "fps=30,scale='min(1600,iw)':-2:flags=lanczos", "-frames:v", "180", "-q:v", "3",
         "-start_number", "0", os.path.join(folder, "%04d.jpg")], check=True, timeout=120)
    os.remove(source)
    first = Image.open(_frames(folder)[0])
    if first.width < 600 or first.height < 300 or _is_blank(_frames(folder)[0]):
        raise RuntimeError(f"picture is not usable ({first.width}x{first.height})")


def _name_boxes(path, secret):
    """Where the name can be read in a picture, found with OCR. Neighbouring words are joined first."""
    # One thread each: several pictures are read at once, and tesseract's own threads would fight over the cores
    out = subprocess.run(["tesseract", path, "-", "--psm", "11", "tsv"], capture_output=True, text=True, check=True,
                         timeout=60, env={**os.environ, "OMP_THREAD_LIMIT": "1"}).stdout
    rows = [r for r in csv.DictReader(io.StringIO(out), delimiter="\t", quoting=csv.QUOTE_NONE) if (r["text"] or "").strip()]
    boxes = []
    for i, first in enumerate(rows):
        for count in (1, 2, 3):
            group = rows[i:i + count]
            if len(group) < count or any((r["block_num"], r["line_num"]) != (first["block_num"], first["line_num"]) for r in group):
                break
            if secret.search(" ".join(r["text"] for r in group)):
                sides = [(int(r["left"]), int(r["top"]), int(r["left"]) + int(r["width"]), int(r["top"]) + int(r["height"])) for r in group]
                boxes.append((min(b[0] for b in sides), min(b[1] for b in sides), max(b[2] for b in sides), max(b[3] for b in sides)))
                break
    return boxes


def _hide_names(folder, secret, scrolling):
    """Second check, for names inside pictures and videos: pixelate whatever OCR can still read."""
    frames = _frames(folder)
    samples = frames[::OCR_EVERY]
    with ThreadPoolExecutor(os.cpu_count()) as pool:
        found = list(pool.map(lambda f: _name_boxes(f, secret), samples))
    margin = 60 if scrolling else 14  # a scrolled name moves between the frames that were read
    hidden = 0
    for i, path in enumerate(frames):
        near = i // OCR_EVERY
        boxes = found[near] + (found[near + 1] if near + 1 < len(found) else [])
        if not boxes:
            continue
        with Image.open(path) as opened:
            img = opened.convert("RGB")
        for left, top, right, bottom in boxes:
            area = (max(0, left - 14), max(0, top - margin), min(img.width, right + 14), min(img.height, bottom + margin))
            block = max(16, int((bottom - top) * 0.8))  # blocks about as large as a letter
            size = (area[2] - area[0], area[3] - area[1])
            tiny = img.crop(area).resize((max(1, size[0] // block), max(1, size[1] // block)), Image.Resampling.BOX)
            img.paste(tiny.resize(size, Image.Resampling.NEAREST), area)
        img.save(path, quality=92)
        hidden += 1
    if hidden:
        print(f"    Hid the name in {hidden} frames.")


def _open_browser(playwright):
    path = os.environ.get("CHROME_PATH")
    return playwright.chromium.launch(executable_path=path) if path else playwright.chromium.launch(channel="chrome")


def capture_shots(facts, names, out_dir):
    """Record up to four shots, best first, with the project's name hidden. Returns their folder, frame count and shape."""
    from playwright.sync_api import sync_playwright

    shutil.rmtree(out_dir, ignore_errors=True)
    shots = []
    pattern = name_pattern(*names)
    secret = re.compile(pattern, re.IGNORECASE)

    def shoot(kind, title, record):
        shot_id = f"shot{len(shots)}"
        folder = os.path.join(out_dir, shot_id)
        shutil.rmtree(folder, ignore_errors=True)
        os.makedirs(folder)
        try:
            record(folder)
            _hide_names(folder, secret, scrolling=kind == "scroll")
            frames = _frames(folder)
            width, height = Image.open(frames[0]).size
            shots.append({"id": shot_id, "kind": kind, "frames": len(frames),
                          "width": width, "height": height})
            print(f"    Recorded {title} ({len(frames)} frames).")
            return True
        except Exception as exc:
            shutil.rmtree(folder, ignore_errors=True)
            print(f"    ⚠️ Skipped {title}: {exc}")
            return False

    name = facts["name"]
    media = []
    if facts["license"] in OPEN_LICENSES:  # only reuse a project's files when its licence allows it
        try:
            media = _readme_media(name)
        except Exception as exc:
            print(f"    ⚠️ README demos unavailable: {exc}")

    with sync_playwright() as p:
        browser = _open_browser(p)
        try:
            home = facts["homepage"]
            host = urlparse(home).hostname or ""
            if home.startswith(("https://", "http://")) and host not in NOT_PRODUCT_SITES:
                shoot("scroll", host.removeprefix("www."), lambda d: _record_page(browser, home, d, pattern))
                try:
                    showcase = _find_showcase(browser, home)
                except Exception:
                    showcase = None
                if showcase:
                    shoot("scroll", host.removeprefix("www."), lambda d: _record_page(browser, showcase, d, pattern))
            used = 0
            for url in media[:8]:
                if used == 2:
                    break
                used += shoot("clip", name.split("/")[-1].lower(), lambda d, u=url: _save_media(u, d))
            if len(shots) < 3:
                shoot("scroll", f"github.com/{name}", lambda d: _record_page(browser, f"https://github.com/{name}", d, pattern, dark=True))
        finally:
            browser.close()
    if not shots:
        raise RuntimeError(f"No footage could be recorded for {name}.")
    return shots


def assign_footage(scenes, shots, fps=30):
    """Give each footage scene a shot and the part of it to play, so that no part repeats."""
    footage = [s for s in scenes if s["kind"] in ("hook", "footage")]
    # The opening decides whether people stay, so it gets a demo that moves by itself if there is one
    shots = sorted(shots, key=lambda s: not (s["kind"] == "clip" and s["frames"] >= 45))
    uses = {}
    for i, scene in enumerate(footage):
        uses.setdefault(i % len(shots), []).append(scene)
    for index, users in uses.items():
        shot = shots[index]
        part = shot["frames"] / len(users)
        for n, scene in enumerate(users):
            first = int(n * part)
            last = max(first, int((n + 1) * part) - 1)
            if shot["kind"] == "clip":  # a clip plays at its own speed
                if scene["kind"] == "hook":  # many demos start on an empty screen
                    first += int(part / 5)
                last = min(last, first + int((scene["to"] - scene["from"]) * fps))
            scene["shot"] = {"id": shot["id"], "kind": shot["kind"], "first": first, "last": last,
                             "ratio": round(shot["height"] / shot["width"], 4)}
