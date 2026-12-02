#!/usr/bin/env python3
"""
GTA 6 outlier finder (keyword-search version): YouTube Data API v3 -> Telegram.

This is the notebook workflow, reformatted as a script that runs unattended:
  1. Search recent GTA 6 uploads, page by page.
  2. Fetch video stats + duration, then channel subscriber counts.
  3. Compute hours since upload and views per hour.
  4. Filter: MIN_VIEWS+ views, channel under MAX_SUBS subs, long-form, mentions GTA 6.
  5. Send new matches to Telegram (thumbnail + caption + competition list).
  6. Optionally export everything to CSV (--csv).

Standard library only (no pandas / requests / isodate), so it runs on GitHub Actions
with no installs. Uses the same seen.json as gta_outlier_alerts.py, so running both
won't send duplicate alerts.

Environment variables (never put keys in the code):
    YOUTUBE_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

Usage:
    python gta_search_alerts.py --test       # send a test Telegram message
    python gta_search_alerts.py --dry-run    # print results, send nothing, save nothing
    python gta_search_alerts.py --csv        # also write gta6_all_videos.csv / gta6_filtered_videos.csv
    python gta_search_alerts.py              # normal run

Quota: every search page costs 100 units (free limit 10,000/day). One run costs about
100 x pages fetched, plus ~15 units for details. With MAX_PAGES = 5 that's ~500 units,
so schedule it every 3 hours or so, not hourly. The log ends with the units used.
"""

import csv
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

# =====================================================
# 1. CONFIGURATION
# =====================================================

QUERIES = ["GTA 6|GTA VI|GTA6"]  # "|" means OR
HOURS_AGO = 24                   # search window AND maximum video age
MAX_PAGES = 10                    # pages of results per query (100 quota units each)
MAX_RESULTS_PER_PAGE = 50
SEARCH_ORDER = "date"            # "date" = newest first, "viewCount" = most-viewed first

MIN_VIEWS = 10_000
MAX_SUBS = 100_000
MIN_VIEWS_PER_HOUR = 0           # optional speed filter, e.g. 1000
MIN_DURATION_SECONDS = 80       # Shorts can run up to 3 min, so require longer than that
EXCLUDE_LIVESTREAMS = True       # skips live, upcoming and past streams (also premieres)
MAX_ALERTS_PER_RUN = 10

COMPETITION_ENABLED = True       # +100 quota units per alert
COMPETITION_DAYS = 14
COMPETITION_COUNT = 3

SEEN_FILE = Path(__file__).with_name("seen.json")
ALL_CSV = Path("gta6_all_videos.csv")
FILTERED_CSV = Path("gta6_filtered_videos.csv")
BASE_URL = "https://www.googleapis.com/youtube/v3"

TOPIC_RE = re.compile(r"(gta\s*-?\s*(6|vi)\b|gta6|grand theft auto\s*-?\s*(6|vi)\b)", re.I)
STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "is", "are", "was",
    "this", "that", "with", "from", "by", "at", "as", "it", "its", "you", "your",
    "gta", "6", "vi", "grand", "theft", "auto", "new", "how", "why", "what",
}

API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

QUOTA_USED = 0

CSV_FIELDS = [
    "title", "channel", "published_at", "views", "likes", "comments", "subscribers",
    "duration_minutes", "hours_since_upload", "views_per_hour", "is_live", "url",
]

# =====================================================
# 2. HELPERS
# =====================================================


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
        if "quotaExceeded" in detail:
            sys.exit("YouTube API quota exceeded. It resets at midnight Pacific time.")
        if not fatal:
            print(f"Warning: HTTP {e.code}: {detail[:200]}")
            return None
        sys.exit(f"HTTP {e.code} from {url.split('?')[0]}: {detail[:300]}")


def yt(endpoint, **params):
    global QUOTA_USED
    QUOTA_USED += 100 if endpoint == "search" else 1
    params["key"] = API_KEY
    return http_json(f"{BASE_URL}/{endpoint}?" + urllib.parse.urlencode(params))


def chunks(items, n=50):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_duration(s):
    """ISO 8601 duration (e.g. 'PT12M5S') -> seconds. Returns 0 if missing/unparseable."""
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s or "")
    if not m:
        return 0
    d, h, mi, sec = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + sec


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


def is_long_form(v):
    if v["duration_seconds"] < MIN_DURATION_SECONDS:
        return False
    if EXCLUDE_LIVESTREAMS and v["is_live"]:
        return False
    return True


def is_on_topic(v):
    return bool(TOPIC_RE.search(v["title"] + " " + v["description"]))


def opt_int(stats, key):
    """Stat as int, or None when YouTube hides it (likes/comments can be off)."""
    return int(stats[key]) if key in stats else None


# =====================================================
# 3. SEARCH, VIDEO DETAILS, CHANNEL STATS
# =====================================================


def search_videos(published_after):
    """Page through search results for every query. Returns de-duplicated video ids."""
    ids = []
    for q in QUERIES:
        token = None
        for page in range(1, MAX_PAGES + 1):
            params = dict(
                part="id", type="video", q=q, order=SEARCH_ORDER,
                publishedAfter=iso(published_after), maxResults=MAX_RESULTS_PER_PAGE,
            )
            if token:
                params["pageToken"] = token
            data = yt("search", **params)
            items = data.get("items", [])
            if not items:
                print(f"  '{q}' page {page}: no more videos.")
                break
            ids += [item["id"]["videoId"] for item in items]
            print(f"  '{q}' page {page}: {len(items)} videos")
            token = data.get("nextPageToken")
            if not token:
                print("  reached the last page YouTube returns for this query.")
                break
        else:
            print(f"  stopped at MAX_PAGES={MAX_PAGES}; older results may exist.")
    return list(dict.fromkeys(ids))


def get_video_details(ids):
    out = {}
    for batch in chunks(ids):
        data = yt(
            "videos",
            part="snippet,statistics,contentDetails,liveStreamingDetails",
            id=",".join(batch),
        )
        for item in data.get("items", []):
            sn, st = item["snippet"], item.get("statistics", {})
            seconds = parse_duration(item.get("contentDetails", {}).get("duration", ""))
            out[item["id"]] = {
                "id": item["id"],
                "title": sn["title"],
                "description": sn.get("description", ""),
                "channel_id": sn["channelId"],
                "channel": sn["channelTitle"],
                "published": parse_time(sn["publishedAt"]),
                "views": int(st.get("viewCount", 0)),
                "likes": opt_int(st, "likeCount"),
                "comments": opt_int(st, "commentCount"),
                "duration_seconds": seconds,
                "is_live": "liveStreamingDetails" in item
                or sn.get("liveBroadcastContent", "none") != "none",
                "thumbnail": best_thumbnail(sn, item["id"]),
            }
    return out


def get_channel_subs(channel_ids):
    """Return {channel_id: subscribers, or None when the channel hides its count}."""
    out = {}
    for batch in chunks(set(channel_ids)):
        data = yt("channels", part="statistics", id=",".join(batch))
        for item in data.get("items", []):
            st = item.get("statistics", {})
            hidden = st.get("hiddenSubscriberCount", False) or "subscriberCount" not in st
            out[item["id"]] = None if hidden else int(st["subscriberCount"])
    return out


# =====================================================
# 4. MERGE STATS AND FILTER
# =====================================================


def build_records(videos, subs, now):
    records = []
    for v in videos.values():
        hours = max((now - v["published"]).total_seconds() / 3600, 0.01)
        v["subs"] = subs.get(v["channel_id"])
        v["hours_since_upload"] = round(hours, 2)
        v["views_per_hour"] = round(v["views"] / hours, 1)
        records.append(v)
    return sorted(records, key=lambda v: v["published"], reverse=True)


def filter_records(records):
    """Apply the outlier filters in order, logging how many survive each step."""
    step = [v for v in records if v["views"] >= MIN_VIEWS and v["hours_since_upload"] <= HOURS_AGO]
    print(f"  {len(step)} have {MIN_VIEWS:,}+ views and are under {HOURS_AGO}h old")
    if MIN_VIEWS_PER_HOUR:
        step = [v for v in step if v["views_per_hour"] >= MIN_VIEWS_PER_HOUR]
        print(f"  {len(step)} of those have {MIN_VIEWS_PER_HOUR:,}+ views per hour")
    step = [v for v in step if is_long_form(v)]
    print(f"  {len(step)} of those are long-form (not Shorts or livestreams)")
    step = [v for v in step if is_on_topic(v)]
    print(f"  {len(step)} of those mention GTA 6 in the title or description")
    step = [v for v in step if v["subs"] is not None and v["subs"] < MAX_SUBS]
    print(f"  {len(step)} of those are on channels under {MAX_SUBS:,} subscribers")
    return sorted(step, key=lambda v: v["views"], reverse=True)


# =====================================================
# 5. COMPETITION LIST
# =====================================================


def keywords_from_title(title):
    words = re.findall(r"[A-Za-z0-9']+", title.lower())
    words = [w for w in words if w not in STOPWORDS and len(w) > 2]
    return " ".join(words[:5])


def competition(video, now):
    """Similar videos from the last COMPETITION_DAYS days, highest views first."""
    kw = keywords_from_title(video["title"])
    if not kw:
        return []
    after = now - timedelta(days=COMPETITION_DAYS)
    data = yt("search", part="id", type="video", q=f"GTA 6 {kw}", order="viewCount",
              publishedAfter=iso(after), maxResults=15)
    ids = [i["id"]["videoId"] for i in data.get("items", []) if i["id"]["videoId"] != video["id"]]
    if not ids:
        return []
    details = get_video_details(ids)
    subs = get_channel_subs(v["channel_id"] for v in details.values())
    rivals = []
    for v in details.values():
        if not is_long_form(v) or not is_on_topic(v):
            continue
        v["subs"] = subs.get(v["channel_id"])
        rivals.append(v)
    rivals.sort(key=lambda v: v["views"], reverse=True)
    return rivals[:COMPETITION_COUNT]


# =====================================================
# 6. TELEGRAM
# =====================================================


def build_caption(v):
    e = html.escape
    return "\n".join([
        f"🔥 <b>{e(v['title'])}</b>",
        f"{e(v['channel'])} · {fmt_num(v['views'])} views · "
        f"{fmt_num(v['subs'])} subs · {fmt_age(v['published'])}",
        f"👍 {fmt_num(v['likes'])} · 💬 {fmt_num(v['comments'])} · 🚀 {fmt_num(int(v['views_per_hour']))} views/hr",
        link(v["id"]),
    ])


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


def send_alert(v, rivals):
    """Thumbnail + caption as one photo message, then the competition list as text."""
    caption = build_caption(v)
    sent = http_json(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto",
        {"chat_id": TELEGRAM_CHAT_ID, "photo": v["thumbnail"],
         "caption": caption, "parse_mode": "HTML"},
        fatal=False,
    )
    if sent is None:  # photo failed: fall back to text (link preview shows the thumbnail)
        send_telegram(caption)
    if rivals:
        send_telegram(build_competition(rivals), preview=False)


# =====================================================
# 7. CSV EXPORT AND STATE
# =====================================================


def write_csv(path, records):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for v in records:
            writer.writerow({
                "title": v["title"], "channel": v["channel"],
                "published_at": iso(v["published"]),
                "views": v["views"], "likes": v["likes"], "comments": v["comments"],
                "subscribers": v["subs"],
                "duration_minutes": round(v["duration_seconds"] / 60, 2),
                "hours_since_upload": v["hours_since_upload"],
                "views_per_hour": v["views_per_hour"],
                "is_live": v["is_live"], "url": f"https://www.youtube.com/watch?v={v['id']}",
            })


def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen[-2000:]))


# =====================================================
# 8. MAIN
# =====================================================


def main():
    args = set(sys.argv[1:])
    dry = "--dry-run" in args

    if "--test" in args:
        if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
            sys.exit("Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID first.")
        send_telegram("✅ GTA outlier alerts: Telegram connection works.")
        print("Test message sent.")
        return

    missing = [n for n, v in [("YOUTUBE_API_KEY", API_KEY)] if not v]
    if not dry:
        missing += [n for n, v in [("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
                                   ("TELEGRAM_CHAT_ID", TELEGRAM_CHAT_ID)] if not v]
    if missing:
        sys.exit("Missing environment variables: " + ", ".join(missing))

    now = datetime.now(timezone.utc)
    published_after = now - timedelta(hours=HOURS_AGO)
    print(f"Searching for GTA 6 videos published after {iso(published_after)}...")

    ids = search_videos(published_after)
    print(f"Search returned {len(ids)} unique video(s).")
    if not ids:
        print(f"Quota used this run: ~{QUOTA_USED} units")
        return

    videos = get_video_details(ids)
    subs = get_channel_subs(v["channel_id"] for v in videos.values())
    records = build_records(videos, subs, now)

    filtered = filter_records(records)

    if "--csv" in args:
        write_csv(ALL_CSV, records)
        write_csv(FILTERED_CSV, filtered)
        print(f"CSV files written: {ALL_CSV}, {FILTERED_CSV}")

    seen = load_seen()
    fresh = [v for v in filtered if v["id"] not in seen]
    new = fresh[:MAX_ALERTS_PER_RUN]
    print(f"{len(new)} new outlier(s) found.")
    if len(fresh) > len(new):
        print(f"{len(fresh)} qualified; sending the top {len(new)} by views. "
              f"The rest are sent on later runs while still under {HOURS_AGO}h old.")

    for v in new:
        rivals = competition(v, now) if COMPETITION_ENABLED else []
        if dry:
            text = build_caption(v) + "\nThumbnail: " + v["thumbnail"]
            if rivals:
                text += "\n\n" + build_competition(rivals)
            print("\n" + re.sub(r"</?b>", "", html.unescape(text)) + "\n")
        else:
            send_alert(v, rivals)
            seen.append(v["id"])
            save_seen(seen)  # save after each alert so a later failure can't cause duplicates

    print(f"Quota used this run: ~{QUOTA_USED} units")


if __name__ == "__main__":
    main()
