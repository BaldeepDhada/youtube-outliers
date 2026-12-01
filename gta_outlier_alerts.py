#!/usr/bin/env python3
"""
GTA 6 outlier alerts: YouTube Data API v3 -> Telegram.

Finds videos uploaded in the last MAX_AGE_HOURS that already have MIN_VIEWS+
views on channels with fewer than MAX_SUBS subscribers, then sends a Telegram
alert (with a short "competition" list of similar videos).

Standard library only. Python 3.8+.

Setup (environment variables):
    YOUTUBE_API_KEY      key from Google Cloud Console (YouTube Data API v3)
    TELEGRAM_BOT_TOKEN   from @BotFather
    TELEGRAM_CHAT_ID     your chat (or group) id

Usage:
    python gta_outlier_alerts.py --test      # send a test Telegram message
    python gta_outlier_alerts.py --dry-run   # print alerts instead of sending
    python gta_outlier_alerts.py             # normal run (schedule this hourly)

Quota: each search costs 100 units (free limit: 10,000/day). A normal run uses
len(QUERIES) searches, plus one more search per alert for the competition list.
"""

import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ----------------------------- settings -----------------------------------

QUERIES = [
    "GTA 6|GTA VI|GTA6",
    "Grand Theft Auto 6|Grand Theft Auto VI",
]
MIN_VIEWS = 10_000          # alert threshold
MAX_SUBS = 100_000          # channel must have fewer subscribers than this
MAX_AGE_HOURS = 12          # video must be newer than this
MIN_DURATION_SECONDS = 181  # skip Shorts: they can run up to 3 min, so require longer than that
EXCLUDE_LIVESTREAMS = True  # skip live, upcoming and past livestreams (also catches premieres)
MAX_ALERTS_PER_RUN = 5      # safety cap (also protects your quota)
COMPETITION_ENABLED = True  # +100 quota units per alert
COMPETITION_DAYS = 14       # how far back to look for similar videos
COMPETITION_COUNT = 3
SEEN_FILE = Path(__file__).with_name("seen.json")

# Video must actually be about GTA 6 (search results can be loose)
TOPIC_RE = re.compile(r"(gta\s*-?\s*(6|vi)\b|gta6|grand theft auto\s*-?\s*(6|vi)\b)", re.I)

STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "was",
    "this", "that", "with", "from", "by", "at", "as", "it", "its", "you", "your",
    "gta", "6", "vi", "grand", "theft", "auto", "new", "how", "why", "what",
}

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# ----------------------------- helpers ------------------------------------


def http_json(url, data=None, fatal=True):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"} if body else {}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if not fatal:
            print(f"Warning: HTTP {e.code}: {detail[:200]}")
            return None
        if "quotaExceeded" in detail:
            sys.exit("YouTube API quota exceeded. It resets at midnight Pacific time.")
        sys.exit(f"HTTP {e.code} from {url.split('?')[0]}: {detail[:300]}")


def yt(endpoint, **params):
    params["key"] = YOUTUBE_API_KEY
    url = f"https://www.googleapis.com/youtube/v3/{endpoint}?" + urllib.parse.urlencode(params)
    return http_json(url)


def chunks(items, n=50):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_num(n):
    if n is None:
        return "?"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}K" if n >= 10_000 else f"{n / 1_000:.1f}K"
    return str(n)


def fmt_age(published):
    hours = (datetime.now(timezone.utc) - published).total_seconds() / 3600
    return f"{int(hours)}h ago" if hours < 48 else f"{int(hours // 24)}d ago"


def link(video_id):
    return f"https://youtu.be/{video_id}"


def best_thumbnail(snippet, video_id):
    thumbs = snippet.get("thumbnails", {})
    for key in ("maxres", "standard", "high", "medium", "default"):
        if key in thumbs:
            return thumbs[key]["url"]
    return f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"


def parse_duration(s):
    """ISO 8601 duration (e.g. 'PT12M5S') -> seconds. Returns 0 if missing/unparseable."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s or "")
    if not m:
        return 0
    d, h, mi, sec = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


def is_long_form(v):
    """True for regular long-form uploads: not a Short, not a livestream."""
    if v["duration"] < MIN_DURATION_SECONDS:
        return False
    if EXCLUDE_LIVESTREAMS and v["is_live"]:
        return False
    return True


# ----------------------------- YouTube ------------------------------------


def search_ids(query, published_after, max_results=50):
    data = yt(
        "search",
        part="id",
        type="video",
        q=query,
        order="viewCount",  # highest-viewed recent uploads first
        publishedAfter=iso(published_after),
        maxResults=max_results,
    )
    return [item["id"]["videoId"] for item in data.get("items", [])]


def video_details(ids):
    out = {}
    for batch in chunks(ids):
        data = yt(
            "videos",
            part="snippet,statistics,contentDetails,liveStreamingDetails",
            id=",".join(batch),
        )
        for item in data.get("items", []):
            sn, st = item["snippet"], item.get("statistics", {})
            out[item["id"]] = {
                "id": item["id"],
                "title": sn["title"],
                "description": sn.get("description", ""),
                "channel_id": sn["channelId"],
                "channel": sn["channelTitle"],
                "published": parse_time(sn["publishedAt"]),
                "views": int(st["viewCount"]) if "viewCount" in st else 0,
                "duration": parse_duration(item.get("contentDetails", {}).get("duration", "")),
                "is_live": "liveStreamingDetails" in item
                or sn.get("liveBroadcastContent", "none") != "none",
                "thumbnail": best_thumbnail(sn, item["id"]),
            }
    return out


def channel_subs(channel_ids):
    """Return {channel_id: subscribers or None if hidden}."""
    out = {}
    for batch in chunks(set(channel_ids)):
        data = yt("channels", part="statistics", id=",".join(batch))
        for item in data.get("items", []):
            st = item.get("statistics", {})
            hidden = st.get("hiddenSubscriberCount", False)
            out[item["id"]] = None if hidden or "subscriberCount" not in st else int(st["subscriberCount"])
    return out


def find_outliers():
    after = datetime.now(timezone.utc) - timedelta(hours=MAX_AGE_HOURS)
    ids = []
    for q in QUERIES:
        ids.extend(search_ids(q, after))
    ids = list(dict.fromkeys(ids))  # de-dupe, keep order
    if not ids:
        return []

    videos = video_details(ids)
    candidates = [
        v for v in videos.values()
        if v["views"] >= MIN_VIEWS
        and v["published"] >= after
        and is_long_form(v)
        and TOPIC_RE.search(v["title"] + " " + v["description"])
    ]
    if not candidates:
        return []

    subs = channel_subs(v["channel_id"] for v in candidates)
    outliers = []
    for v in candidates:
        s = subs.get(v["channel_id"])
        if s is None or s >= MAX_SUBS:  # hidden subs are skipped
            continue
        v["subs"] = s
        outliers.append(v)
    return sorted(outliers, key=lambda v: v["views"], reverse=True)


def keywords_from_title(title):
    words = re.findall(r"[A-Za-z0-9']+", title.lower())
    words = [w for w in words if w not in STOPWORDS and len(w) > 2]
    return " ".join(words[:5])


def competition(video):
    """Similar videos from the last COMPETITION_DAYS days, highest views first."""
    kw = keywords_from_title(video["title"])
    if not kw:
        return []
    after = datetime.now(timezone.utc) - timedelta(days=COMPETITION_DAYS)
    ids = [i for i in search_ids(f"GTA 6 {kw}", after, max_results=15) if i != video["id"]]
    if not ids:
        return []
    details = video_details(ids)
    subs = channel_subs(v["channel_id"] for v in details.values())
    rivals = []
    for v in details.values():
        if not is_long_form(v) or not TOPIC_RE.search(v["title"] + " " + v["description"]):
            continue
        v["subs"] = subs.get(v["channel_id"])
        rivals.append(v)
    rivals.sort(key=lambda v: v["views"], reverse=True)
    return rivals[:COMPETITION_COUNT]


# ----------------------------- Telegram -----------------------------------


def build_caption(video):
    e = html.escape
    text = "\n".join([
        f"🔥 <b>{e(video['title'])}</b>",
        f"{e(video['channel'])} · {fmt_num(video['views'])} views · "
        f"{fmt_num(video['subs'])} subs · {fmt_age(video['published'])}",
        link(video["id"]),
    ])
    return text


def build_competition(rivals):
    e = html.escape
    lines = ["<b>Competition:</b>"]
    for i, r in enumerate(rivals, 1):
        lines.append(
            f"{i}. {e(r['title'])} - {fmt_num(r['views'])} views, "
            f"{fmt_num(r['subs'])} subs, {fmt_age(r['published'])}\n{link(r['id'])}"
        )
    return "\n".join(lines)


def send_telegram(text, preview=True):
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    if not preview:
        payload["disable_web_page_preview"] = True
    http_json(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", payload)


def send_alert(video, rivals):
    """Thumbnail + caption as one photo message, then the competition list as text."""
    caption = build_caption(video)  # well under Telegram's 1024-character caption limit
    sent = http_json(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "photo": video["thumbnail"],
            "caption": caption,
            "parse_mode": "HTML",
        },
        fatal=False,
    )
    if sent is None:  # photo failed: fall back to a plain text alert (link preview shows the thumbnail)
        send_telegram(caption)
    if rivals:
        send_telegram(build_competition(rivals), preview=False)


# ----------------------------- state / main -------------------------------


def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen[-2000:]))


def main():
    args = set(sys.argv[1:])
    dry = "--dry-run" in args

    if "--test" in args:
        if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
            sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        send_telegram("✅ GTA outlier alerts: Telegram connection works.")
        print("Test message sent.")
        return

    missing = [n for n, v in [("YOUTUBE_API_KEY", YOUTUBE_API_KEY)] if not v]
    if not dry:
        missing += [n for n, v in [("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
                                   ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID)] if not v]
    if missing:
        sys.exit("Missing environment variables: " + ", ".join(missing))

    seen = load_seen()
    new = [v for v in find_outliers() if v["id"] not in seen][:MAX_ALERTS_PER_RUN]
    print(f"{len(new)} new outlier(s) found.")

    for v in new:
        rivals = competition(v) if COMPETITION_ENABLED else []
        if dry:
            text = build_caption(v) + "\nThumbnail: " + v["thumbnail"]
            if rivals:
                text += "\n\n" + build_competition(rivals)
            print("\n" + re.sub(r"</?b>", "", html.unescape(text)) + "\n")
        else:
            send_alert(v, rivals)
            seen.append(v["id"])

    if not dry:
        save_seen(seen)


if __name__ == "__main__":
    main()
