"""Collect how each Reel performed, read only.

    python reel_stats.py stats.json

The numbers go to the file and never to the log, because this repository's logs are public.
"""
import json
import sys
from datetime import datetime, timezone

from comment_replies import IG_USER_ID, GraphError, graph, pages

METRICS = ("views", "reach", "likes", "comments", "shares", "saved", "reposts",
           "ig_reels_avg_watch_time", "reels_skip_rate")


def insights(media_id):
    """One request per metric, so that one unavailable metric does not hide the others."""
    values, errors = {}, {}
    for metric in METRICS:
        try:
            data = graph("GET", f"{media_id}/insights", metric=metric)["data"]
            values[metric] = data[0]["values"][0]["value"] if data else None
        except GraphError as exc:
            errors[metric] = str(exc)
            if exc.code in (10, 200):  # no permission: every other metric fails the same way
                break
    return values, errors


def optional(path, **params):
    try:
        return graph("GET", path, **params)
    except GraphError as exc:
        return {"error": str(exc)}


def main(out):
    reels = []
    for media in pages(f"{IG_USER_ID}/media", 50,
                       fields="id,timestamp,media_product_type,permalink,caption,like_count,comments_count"):
        if media.get("media_product_type") != "REELS":
            continue
        media["insights"], media["errors"] = insights(media["id"])
        reels.append(media)
        if len(reels) == 60:
            break
    # Temporary: compare how the older Reels looked with the current ones
    import requests
    extra = {}
    for name, fields in {"views": "view_count", "ai": "is_ai_generated"}.items():
        extra[name] = {r["id"]: optional(r["id"], fields=fields) for r in (reels if name == "views" else reels[:4])}
    dated = {r["timestamp"][:13]: r for r in reels}
    for key in ("2026-10-01T00", "2026-09-30T06", "2026-10-06T18", "2026-10-03T06", "2026-10-04T12",
                "2026-12-21T14", "2026-12-22T13", "2026-12-22T22", "2026-12-24T05"):
        url = graph("GET", dated[key]["id"], fields="media_url").get("media_url")
        if url:
            with open(f"reel-{key}.mp4", "wb") as f:
                f.write(requests.get(url, timeout=60).content)
    now = int(datetime.now(timezone.utc).timestamp())
    stats = {
        "account": optional(IG_USER_ID, fields="followers_count,follows_count,media_count,biography"),
        "permissions": [p["permission"] for p in pages("me/permissions", 100) if p["status"] == "granted"],
        "views_by_follower": optional(f"{IG_USER_ID}/insights", metric="views", period="day", metric_type="total_value",
                                      breakdown="follow_type", since=now - 14 * 86400, until=now),
        "reels": reels, "extra": extra,
    }
    with open(out, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=1, ensure_ascii=False)
    print(f"✅ Saved the numbers of {len(reels)} Reels.")


if __name__ == "__main__":
    main(sys.argv[1])
