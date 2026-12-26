"""Publish a Reel with the Instagram API.

The video goes straight to Instagram. The temporary file hosts are only a fallback,
because they are often down. The cover has to come from a public address, so it still
uses them, but a missing cover never stops a post.
"""
import os
import time

import requests

API_VERSION = "v25.0"
GRAPH = f"https://graph.facebook.com/{API_VERSION}"
IG_USER_ID = os.environ.get("IG_USER_ID")
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")


def _graph(method, path, **params):
    """The token travels in a header, so no error message or log line can contain it."""
    return requests.request(method, f"{GRAPH}/{path}", headers={"Authorization": f"Bearer {IG_ACCESS_TOKEN}"},
                            timeout=60, **({"data": params} if method == "POST" else {"params": params})).json()


def _public_urls(path):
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


def _create_container(caption, cover_url, **source):
    res = _graph(
        "POST", f"{IG_USER_ID}/media",
        media_type="REELS",
        caption=caption,
        share_to_feed="true",
        # Instagram requires this for a realistic AI voice, and stops recommending Reels without it
        is_ai_generated="true",
        **source,
        **({"cover_url": cover_url} if cover_url else {"thumb_offset": "1000"}),
    )
    if "id" not in res:
        raise RuntimeError(f"no container: {res.get('error', res)}")
    return res["id"]


def _wait_until_ready(container_id):
    for _ in range(20):
        res = _graph("GET", container_id, fields="status_code,status")
        if res.get("status_code") == "FINISHED":
            return
        if res.get("status_code") in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"processing failed: {res.get('status')}")
        time.sleep(15)
    raise RuntimeError("processing took too long")


def prepare_direct(video, caption, cover_url):
    """Send the file itself to Instagram. Returns a container that is ready to publish."""
    container_id = _create_container(caption, cover_url, upload_type="resumable")
    with open(video, "rb") as f:
        res = requests.post(
            f"https://rupload.facebook.com/ig-api-upload/{API_VERSION}/{container_id}", data=f, timeout=(20, 300),
            headers={"Authorization": f"OAuth {IG_ACCESS_TOKEN}", "offset": "0", "file_size": str(os.path.getsize(video))}).json()
    if not res.get("success"):
        raise RuntimeError(f"upload failed: {res.get('debug_info', res)}")
    _wait_until_ready(container_id)
    return container_id


def _prepare(video, caption, cover_url):
    for cover in dict.fromkeys((cover_url, None)):
        try:
            return prepare_direct(video, caption, cover)
        except (requests.RequestException, ValueError, RuntimeError, OSError) as exc:
            print(f"    ⚠️ Direct upload {'with' if cover else 'without'} the cover: {exc}")
    for video_url in _public_urls(video):
        try:
            container_id = _create_container(caption, None, video_url=video_url)
            _wait_until_ready(container_id)
            return container_id
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            print(f"    ⚠️ Upload through {video_url}: {exc}")
    raise RuntimeError("Instagram accepted the video through none of the ways to upload it.")


def _report_ai_label(media_id):
    """The Reel is already live, so a failed check is only reported."""
    try:
        res = _graph("GET", media_id, fields="is_ai_generated")
        print("    AI label is on." if res.get("is_ai_generated") else "::warning::The Reel was posted without its AI label.")
    except (requests.RequestException, ValueError):
        print("    AI label could not be checked.")


def publish_reel(video, cover, caption):
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        raise RuntimeError("Missing Instagram secrets (IG_USER_ID / IG_ACCESS_TOKEN).")
    cover_url = next(_public_urls(cover), None) if os.path.exists(cover) else None
    container_id = _prepare(video, caption, cover_url)
    print("    Processing complete. Waiting 60s for Meta's backend to sync...")
    time.sleep(60)
    for attempt in range(3):
        res = _graph("POST", f"{IG_USER_ID}/media_publish", creation_id=container_id)
        if "id" in res:
            print(f"✅ Published! Reel ID: {res['id']}")
            _report_ai_label(res["id"])
            return
        print(f"    Publish attempt {attempt + 1} failed: {res}")
        if attempt < 2:
            time.sleep(30)
    raise RuntimeError(f"Publish failed after 3 attempts: {res}")
