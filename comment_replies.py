"""Send the project link by DM to people who comment a Reel's word, and tell them so under their comment.

The word and the project are read from each Reel's own caption, so new and old
Reels work without any setup. Logs of this public repository never contain
names, comment texts or message contents.

    python comment_replies.py check   # what the token may do and what would be sent
    python comment_replies.py send    # send the DMs and the public replies
"""
import json
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone

import openpyxl
import requests

GRAPH = "https://graph.facebook.com/v25.0"
IG_USER_ID = os.environ.get("IG_USER_ID")
IG_ACCESS_TOKEN = os.environ.get("IG_ACCESS_TOKEN")
EXCEL_FILE = "posted_repos.xlsx"
STATE_FILE = "replies_state/handled.json"
NEEDED = ("instagram_basic", "instagram_manage_comments", "instagram_manage_messages", "pages_read_engagement")
# Instagram refuses a private reply to a comment older than 7 days
REPLY_WINDOW = timedelta(days=6, hours=23)
MAX_MEDIA = 100
MAX_SENDS = 100
# Several wordings, because the same reply again and again looks like spam
PUBLIC_REPLIES = (
    "Sent! Check your DMs 📩 (it may be in Message Requests)",
    "Just sent you the link 🙌 Look in your DMs or Message Requests",
    "Done ✅ The link is in your DMs. Not there? Check Message Requests",
    "It's in your DMs now 🚀 Have a look in Message Requests too",
)

KEYWORD_LINE = re.compile(r'Comment\s+["“]([A-Za-z0-9]+)["”]')
REPO_LINE = re.compile(r"⭐\s*([\w.-]+/[\w.-]+)\s+on GitHub")


class GraphError(RuntimeError):
    def __init__(self, error):
        self.code = error.get("code")
        self.subcode = error.get("error_subcode")
        super().__init__(f"{error.get('type')} code={self.code} subcode={self.subcode}")


def graph(method, path, **params):
    """The token travels in a header, so no error message or log line can contain it."""
    resp = requests.request(method, f"{GRAPH}/{path}", timeout=60, headers={"Authorization": f"Bearer {IG_ACCESS_TOKEN}"},
                            **({"json": params} if method == "POST" else {"params": params}))
    data = resp.json()
    if "error" in data:
        raise GraphError(data["error"])
    return data


def pages(path, limit, **params):
    after = None
    while True:
        data = graph("GET", path, limit=limit, **params, **({"after": after} if after else {}))
        yield from data.get("data", [])
        paging = data.get("paging", {})
        after = paging.get("cursors", {}).get("after")
        if not after or "next" not in paging:
            return


def posted_repos():
    wb = openpyxl.load_workbook(EXCEL_FILE, read_only=True, data_only=True)
    names = {str(row[0]).lower() for row in wb.active.iter_rows(min_row=2, values_only=True) if row and row[0]}
    wb.close()
    return names


def read_caption(caption, known_repos):
    """(word, project) of a Reel, or None. Only projects this bot has posted are ever linked."""
    keyword, repo = KEYWORD_LINE.search(caption or ""), REPO_LINE.search(caption or "")
    if keyword and repo and repo[1].lower() in known_repos:
        return keyword[1], repo[1]
    return None


def asks_for_link(text, keyword):
    """The word counts anywhere in the comment and in any case: 'Cube', 'cube please', '#CUBE!'."""
    return re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text or "", re.IGNORECASE) is not None


def parse_time(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")


def find_requests(now, handled):
    """List (comment id, project) for every unanswered comment that contains its Reel's word."""
    known = posted_repos()
    stats = {"reels": 0, "comments": 0}
    media = pages(f"{IG_USER_ID}/media", 50, fields="caption,comments_count")
    found = []
    for index, item in enumerate(media):
        if index >= MAX_MEDIA:
            break
        parsed = read_caption(item.get("caption"), known)
        if not parsed:
            continue
        stats["reels"] += 1
        if not item.get("comments_count"):
            continue
        keyword, repo = parsed
        for comment in pages(f"{item['id']}/comments", 50, fields="text,timestamp,from"):
            if now - parse_time(comment["timestamp"]) > REPLY_WINDOW:
                break  # newest first
            stats["comments"] += 1
            own = (comment.get("from") or {}).get("id") == IG_USER_ID
            if not own and comment["id"] not in handled and asks_for_link(comment.get("text"), keyword):
                found.append((comment["id"], repo))
    return found, stats


def load_handled():
    if not os.path.exists(STATE_FILE):
        return {}
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_handled(handled, now):
    oldest = (now - timedelta(days=8)).isoformat()
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in handled.items() if v > oldest}, f)


def reply_in_public(comment_id):
    """Only called once the DM is out. The DM matters more, so a failure here is only reported."""
    try:
        graph("POST", f"{comment_id}/replies", message=random.choice(PUBLIC_REPLIES))
        return 1
    except (GraphError, requests.RequestException, ValueError) as exc:
        # Other errors can contain the address with the comment's id, so only their type is shown
        print(f"    No public reply: {exc if isinstance(exc, GraphError) else type(exc).__name__}")
        return 0


def send_links():
    now = datetime.now(timezone.utc)
    handled = load_handled()
    wanted, stats = find_requests(now, handled)
    sent = replied = refused = 0
    try:
        for comment_id, repo in wanted[:MAX_SENDS]:
            try:
                graph("POST", f"{IG_USER_ID}/messages", recipient={"comment_id": comment_id},
                      message={"text": f"Here's the link you asked for: https://github.com/{repo}"})
                sent += 1
            except GraphError as exc:
                # Token, permission and rate problems hit every comment: stop and try again next run
                if exc.code in (3, 4, 10, 17, 32, 190, 200, 613):
                    raise
                refused += 1  # this comment only, e.g. already answered or DMs closed
                print(f"    Not delivered: {exc}")
                handled[comment_id] = now.isoformat()
                continue
            handled[comment_id] = now.isoformat()
            replied += reply_in_public(comment_id)
    finally:
        save_handled(handled, now)
    print(f"✅ {stats['reels']} Reels, {stats['comments']} recent comments, "
          f"{sent} DMs sent, {replied} public replies, {refused} not deliverable.")


def notice(text):
    print(f"::notice title=Comment replies::{text}")


def check():
    """Reads only. Reports what works without naming anyone."""
    try:
        granted = {p["permission"] for p in pages("me/permissions", 100) if p.get("status") == "granted"}
        notice("Permissions: " + ", ".join(f"{p}={'yes' if p in granted else 'NO'}" for p in NEEDED))
    except GraphError as exc:
        notice(f"Permissions could not be listed: {exc}")
    try:
        info = graph("GET", "debug_token", input_token=IG_ACCESS_TOKEN)["data"]
        expires = info.get("expires_at")
        notice(f"Token: type {info.get('type')}, "
               + (f"expires {datetime.fromtimestamp(expires, timezone.utc):%Y-%m-%d}" if expires else "no expiry date"))
    except GraphError as exc:
        notice(f"Token details unavailable: {exc}")
    try:  # DM access, shown without opening any conversation
        graph("GET", f"{IG_USER_ID}/conversations", platform="instagram", fields="id", limit=1)
        notice("DM access: yes")
    except GraphError as exc:
        notice(f"DM access: NO ({exc})")
    try:
        wanted, stats = find_requests(datetime.now(timezone.utc), {})
        notice(f"{stats['reels']} Reels with a comment word, {stats['comments']} comments in the last 7 days, "
               f"{len(wanted)} would get a DM")
    except GraphError as exc:
        notice(f"Reading comments: NO ({exc})")


if __name__ == "__main__":
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        raise SystemExit("Missing Instagram secrets (IG_USER_ID / IG_ACCESS_TOKEN).")
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    if mode not in ("check", "send"):
        raise SystemExit(f"Unknown mode: {mode}")
    send_links() if mode == "send" else check()
