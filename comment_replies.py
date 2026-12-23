"""Send the project link by DM to people who comment a Reel's word.

The word and the project are read from each Reel's own caption, so new and old
Reels work without any setup. Logs of this public repository never contain
names, comment texts or message contents.

    python comment_replies.py check   # what the token may do and what would be sent
    python comment_replies.py send    # send the DMs
"""
import json
import os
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
NEEDED = ("instagram_basic", "instagram_manage_comments", "instagram_manage_messages", "pages_read_engagement",
          "pages_show_list", "pages_messaging", "pages_manage_metadata", "business_management")
# Instagram refuses a private reply to a comment older than 7 days
REPLY_WINDOW = timedelta(days=6, hours=23)
MAX_MEDIA = 100
MAX_SENDS = 100

KEYWORD_LINE = re.compile(r'Comment\s+["“]([A-Za-z0-9]+)["”]')
REPO_LINE = re.compile(r"⭐\s*([\w.-]+/[\w.-]+)\s+on GitHub")


class GraphError(RuntimeError):
    def __init__(self, error):
        self.code = error.get("code")
        self.subcode = error.get("error_subcode")
        super().__init__(f"{error.get('type')} code={self.code} subcode={self.subcode}")


def graph(method, path, token, **params):
    """The token travels in a header, so no error message or log line can contain it."""
    resp = requests.request(method, f"{GRAPH}/{path}", timeout=60, headers={"Authorization": f"Bearer {token}"},
                            **({"json": params} if method == "POST" else {"params": params}))
    data = resp.json()
    if "error" in data:
        raise GraphError(data["error"])
    return data


def pages(path, token, limit, **params):
    after = None
    while True:
        data = graph("GET", path, token, limit=limit, **params, **({"after": after} if after else {}))
        yield from data.get("data", [])
        paging = data.get("paging", {})
        after = paging.get("cursors", {}).get("after")
        if not after or "next" not in paging:
            return


def page_token():
    """DMs go through the Facebook Page that the Instagram account belongs to. Returns (token, how it was found)."""
    fields = "access_token,instagram_business_account"

    def is_ours(page):
        return (page.get("instagram_business_account") or {}).get("id") == IG_USER_ID

    try:
        if is_ours(graph("GET", "me", IG_ACCESS_TOKEN, fields="instagram_business_account")):
            return IG_ACCESS_TOKEN, "it is a Page token"
    except GraphError:
        pass  # a person's token has no such field
    for page in pages("me/accounts", IG_ACCESS_TOKEN, 50, fields=fields):
        if is_ours(page) and page.get("access_token"):
            return page["access_token"], "from the Page list"
    # Tokens limited to chosen Pages may leave the list empty but still name the Pages
    scopes = graph("GET", "debug_token", IG_ACCESS_TOKEN, input_token=IG_ACCESS_TOKEN)["data"].get("granular_scopes", [])
    for target in sorted({t for s in scopes if s["scope"].startswith("pages_") for t in s.get("target_ids", [])}):
        try:
            page = graph("GET", target, IG_ACCESS_TOKEN, fields=fields)
        except GraphError:
            continue
        if is_ours(page) and page.get("access_token"):
            return page["access_token"], "from the token's own Pages"
    return None, "not found"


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


def find_requests(token, now, handled):
    """Yield (comment id, project) for every unanswered comment that contains its Reel's word."""
    known = posted_repos()
    stats = {"reels": 0, "comments": 0}
    media = pages(f"{IG_USER_ID}/media", token, 50, fields="caption,comments_count")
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
        for comment in pages(f"{item['id']}/comments", token, 50, fields="text,timestamp,from"):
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


def send_links():
    now = datetime.now(timezone.utc)
    handled = load_handled()
    token, _ = page_token()
    if not token:
        raise RuntimeError("The token gives no access to the Facebook Page of this Instagram account.")
    wanted, stats = find_requests(IG_ACCESS_TOKEN, now, handled)
    sent = refused = 0
    try:
        for comment_id, repo in wanted[:MAX_SENDS]:
            try:
                graph("POST", f"{IG_USER_ID}/messages", token, recipient={"comment_id": comment_id},
                      message={"text": f"Here's the link you asked for: https://github.com/{repo}"})
                sent += 1
            except GraphError as exc:
                # Token, permission and rate problems hit every comment: stop and try again next run
                if exc.code in (3, 4, 10, 17, 32, 190, 200, 613):
                    raise
                refused += 1  # this comment only, e.g. already answered or DMs closed
                print(f"    Not delivered: {exc}")
            handled[comment_id] = now.isoformat()
    finally:
        save_handled(handled, now)
    print(f"✅ {stats['reels']} Reels, {stats['comments']} recent comments, {sent} DMs sent, {refused} not deliverable.")


def notice(text):
    print(f"::notice title=Comment replies::{text}")


def check():
    """Reads only. Reports what works without naming anyone."""
    try:
        granted = {p["permission"] for p in pages("me/permissions", IG_ACCESS_TOKEN, 100) if p.get("status") == "granted"}
        notice("Permissions: " + ", ".join(f"{p}={'yes' if p in granted else 'NO'}" for p in NEEDED))
    except GraphError as exc:
        notice(f"Permissions could not be listed: {exc}")
    try:
        info = graph("GET", "debug_token", IG_ACCESS_TOKEN, input_token=IG_ACCESS_TOKEN)["data"]
        expires = info.get("expires_at")
        notice(f"Token: type {info.get('type')}, "
               + (f"expires {datetime.fromtimestamp(expires, timezone.utc):%Y-%m-%d}" if expires else "no expiry date"))
    except GraphError as exc:
        notice(f"Token details unavailable: {exc}")
    try:
        token, how = page_token()
        notice(f"Pages in the list: {sum(1 for _ in pages('me/accounts', IG_ACCESS_TOKEN, 50, fields='id'))}")
        notice(f"Page access: {'yes' if token else 'NO'} ({how})")
    except GraphError as exc:
        notice(f"Page access: NO ({exc})")
    try:  # DM access, shown without opening any conversation
        graph("GET", f"{IG_USER_ID}/conversations", IG_ACCESS_TOKEN, platform="instagram", fields="id", limit=1)
        notice("DM access with this token: yes")
    except GraphError as exc:
        notice(f"DM access with this token: NO ({exc})")
    try:
        wanted, stats = find_requests(IG_ACCESS_TOKEN, datetime.now(timezone.utc), {})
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
