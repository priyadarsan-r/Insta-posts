"""Temporary: find out which way of uploading Instagram accepts. Nothing is ever published."""
import os
import time

import requests

import reel_publish as p

video, size, auth = "final_reel.mp4", str(os.path.getsize("final_reel.mp4")), {"Authorization": f"OAuth {p.IG_ACCESS_TOKEN}"}


def direct(name, headers, body=None):
    try:
        cid = p._create_container("Upload check", None, upload_type="resumable")
        r = requests.post(f"https://rupload.facebook.com/ig-api-upload/{p.API_VERSION}/{cid}", data=body, headers={**auth, **headers}, timeout=120)
        print(name, "->", r.status_code, r.text[:300], flush=True)
        if r.json().get("success"):
            t = time.time()
            p._wait_until_ready(cid)
            print(name, "READY after", round(time.time() - t), "s", flush=True)
    except Exception as exc:
        print(name, "FAILED", str(exc)[:300], flush=True)


data = open(video, "rb").read()
print("size", size)
direct("bytes", {"offset": "0", "file_size": size}, data)
direct("octet", {"offset": "0", "file_size": size, "Content-Type": "application/octet-stream"}, data)
direct("form", {"offset": "0", "file_size": size, "Content-Type": "application/x-www-form-urlencoded"}, data)
url = next(p._public_urls(video), None)
print("host address:", bool(url))
if url:
    direct("file_url", {"file_url": url})
    try:
        cid = p._create_container("Upload check", None, video_url=url)
        p._wait_until_ready(cid)
        print("video_url READY")
    except Exception as exc:
        print("video_url FAILED", str(exc)[:300])
