#!/usr/bin/env python3
"""Build a combined RSS feed from a public LinkedIn profile plus daily Apify
Instagram and Threads updates.

ORIGIN: AI-generated (Claude Opus 5; extended 2026-12-24 by Gemini with
Codex gpt-6.3-astra security review).

LinkedIn runs hourly from the public JSON-LD profile graph. Instagram and
Threads run at most once per 20 hours (gated by Apify server-side run history)
whenever remaining Apify credit covers the combined run cap. Everything merges
into one chronological posts.json cache and public/feed.xml, suppressing
Threads cross-posts that duplicate a LinkedIn post.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

PROFILE = os.environ["PROFILE"]
AUTHOR = os.environ["AUTHOR"]
SITE_URL = (os.environ.get("SITE_URL") or "").strip() or PROFILE
SITE_ICON = (os.environ.get("SITE_ICON") or "").strip()
OUT_DIR = os.environ.get("OUT_DIR", "public")
CACHE = os.environ.get("CACHE_FILE", "posts.json")
KEEP = 100

APIFY_TOKEN = (os.environ.get("APIFY_TOKEN") or "").strip()
IG_HANDLE = (os.environ.get("IG_HANDLE") or "").strip().lstrip("@")
THREADS_HANDLE = (os.environ.get("THREADS_HANDLE") or "").strip().lstrip("@")
APIFY_FORCE = (os.environ.get("APIFY_FORCE") or "0").strip().lower() in ("1", "true", "yes")
APIFY_LOOKBACK_DAYS = max(1, min(90, int(os.environ.get("APIFY_LOOKBACK_DAYS") or "10")))

APIFY_MIN_REMAINING_USD = 0.40
APIFY_IG_CAP_USD = 0.25
APIFY_THREADS_CAP_USD = 0.10
APIFY_DEDUP_HOURS = 20
APIFY_POLL_TIMEOUT_SECS = 120
VIDEO_EXTS = (".mp4", ".mov", ".webm", ".m4v")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def get(url, tries=3):
    last = None
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (n + 1))
    raise RuntimeError("fetch failed (%s)" % type(last).__name__)


def parse_iso_utc(raw):
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def profile_posts(page):
    m = re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)
    if not m:
        return []
    data = json.loads(html.unescape(m.group(1)))
    nodes = data.get("@graph", data if isinstance(data, list) else [data])
    out = []
    for n in nodes:
        if n.get("@type") != "DiscussionForumPosting":
            continue
        if (n.get("author") or {}).get("name") != AUTHOR:
            continue
        url = (n.get("url") or "").split("?")[0]
        if not url:
            continue
        out.append({
            "source": "linkedin",
            "url": url,
            "text": n.get("text") or "",
            "date": n.get("datePublished") or "",
        })
    return out


def post_id(url):
    m = re.search(r"activity[:-](\d+)", url)
    return m.group(1) if m else url


def cache_key(p):
    src = p.get("source") or "linkedin"
    if src in ("instagram", "threads") and p.get("guid"):
        return p["guid"]
    return post_id(p["url"])


def own_card(page):
    """A post page stacks several activity cards; keep only the first one."""
    marks = [m.start() for m in re.finditer("main-feed-activity-card__ellipsis-menu", page)]
    body = re.search(r"attributed-text-segment-list__content", page)
    start = body.start() if body else 0
    after = [m for m in marks if m > start]
    return page[:after[0]] if after else page


def resolve_short(short):
    """Follow a lnkd.in interstitial to the real destination."""
    try:
        page = get(short, tries=2)
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r'data-tracking-control-name="external_url_click"[^>]*?href="([^"]+)"', page)
    if not m:
        m = re.search(r'href="([^"]+)"[^>]*data-tracking-control-name="external_url_click"', page)
    return html.unescape(m.group(1)) if m else None


def enrich(url, text):
    """One fetch of the post page for images, plus one per shortlink in the text."""
    extra = {"images": [], "links": {}}
    try:
        page = get(url)
    except Exception as e:  # noqa: BLE001
        print("  ! enrich failed (%s)" % type(e).__name__, file=sys.stderr)
        return extra

    card = own_card(page)
    imgs = []
    for u in re.findall(r'https://media[a-z.\-]*licdn\.com/dms/image/[^"\' ]+', card):
        u = html.unescape(u)
        if re.search(r"(feedshare|articleshare)", u) and u not in imgs:
            imgs.append(u)
    if not imgs:
        og = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        if og:
            u = html.unescape(og.group(1))
            if re.search(r"licdn\.com/dms/image.*(feedshare|articleshare)", u):
                imgs.append(u)
    extra["images"] = imgs[:8]

    for short in sorted(set(re.findall(r'https://lnkd\.in/[A-Za-z0-9_\-]+', text or ""))):
        real = resolve_short(short)
        if real:
            extra["links"][short] = real
        time.sleep(1)
    return extra


# ---------------------------------------------------------------------------
# Apify daily polling (Instagram + Threads) — Header Bearer auth only,
# sanitized logs, server-side dedup, bounded polling with abort on timeout.


class ApifyError(RuntimeError):
    """Sanitized Apify error carrying only HTTP status or category."""


def apify_json(method, path, body=None, timeout=30):
    url = "https://api.apify.com/v2/" + path.lstrip("/")
    headers = {
        "Authorization": "Bearer " + APIFY_TOKEN,
        "User-Agent": "notes-feed/1.0",
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise ApifyError("HTTP %d" % e.code) from None
    except urllib.error.URLError:
        raise ApifyError("network_error") from None
    except Exception as e:  # noqa: BLE001
        raise ApifyError(type(e).__name__) from None


def apify_remaining_usd():
    data = apify_json("GET", "users/me/limits").get("data") or {}
    max_usd = (data.get("limits") or {}).get("maxMonthlyUsageUsd")
    used_usd = (data.get("current") or {}).get("monthlyUsageUsd")
    if max_usd is None or used_usd is None:
        raise ApifyError("missing_limits")
    return float(max_usd) - float(used_usd)


def apify_actor_id(actor_slug):
    data = apify_json("GET", "acts/" + actor_slug).get("data") or {}
    return data.get("id")


def apify_recent_run(actor_id, recent_runs, now_utc):
    cutoff = now_utc - timedelta(hours=APIFY_DEDUP_HOURS)
    for run in recent_runs:
        if run.get("actId") != actor_id:
            continue
        started = parse_iso_utc(run.get("startedAt"))
        if started and started >= cutoff:
            return run
    return None


def apify_run_and_fetch(label, actor_slug, payload, cap_usd, recent_runs, now_utc):
    actor_id = apify_actor_id(actor_slug)
    if not actor_id:
        print("apify %s: actor lookup failed; skipping" % label, file=sys.stderr)
        return []

    prior = None if APIFY_FORCE else apify_recent_run(actor_id, recent_runs, now_utc)
    if prior:
        st = prior.get("status")
        if st == "SUCCEEDED" and prior.get("defaultDatasetId"):
            print("apify %s: reusing succeeded run within %dh" % (label, APIFY_DEDUP_HOURS))
            return apify_json("GET", "datasets/%s/items?format=json&clean=true" % prior["defaultDatasetId"], timeout=60)
        print("apify %s: skipped (recent run status=%s within %dh)" % (label, st, APIFY_DEDUP_HOURS))
        return []

    run = apify_json(
        "POST",
        "acts/%s/runs?maxTotalChargeUsd=%.2f" % (actor_slug, cap_usd),
        body=payload,
        timeout=30,
    ).get("data") or {}
    run_id = run.get("id")
    dataset_id = run.get("defaultDatasetId")
    if not run_id or not dataset_id:
        raise ApifyError("missing_run_id")

    deadline = time.monotonic() + APIFY_POLL_TIMEOUT_SECS
    status = run.get("status") or "READY"
    while status not in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"):
        if time.monotonic() >= deadline:
            try:
                apify_json("POST", "actor-runs/%s/abort" % run_id, timeout=15)
            except ApifyError:
                pass
            print("apify %s: aborted after %ds poll timeout" % (label, APIFY_POLL_TIMEOUT_SECS), file=sys.stderr)
            return []
        time.sleep(5)
        st_data = apify_json("GET", "actor-runs/%s" % run_id, timeout=20).get("data") or {}
        status = st_data.get("status") or status

    if status != "SUCCEEDED":
        print("apify %s: run ended with status=%s" % (label, status), file=sys.stderr)
        return []

    items = apify_json("GET", "datasets/%s/items?format=json&clean=true" % dataset_id, timeout=60)
    return items if isinstance(items, list) else []


def normalize_instagram(items):
    out = []
    for r in items:
        sc = (r.get("shortCode") or r.get("code") or "").strip()
        ts = parse_iso_utc(r.get("timestamp"))
        url = (r.get("url") or "").strip()
        if not sc or not ts or not url:
            continue
        imgs = []
        for ch in r.get("childPosts") or []:
            u = ch.get("displayUrl")
            if isinstance(u, str) and u.startswith("http") and u not in imgs:
                imgs.append(u)
        for u in r.get("images") or []:
            if isinstance(u, str) and u.startswith("http") and u not in imgs:
                imgs.append(u)
        if not imgs and isinstance(r.get("displayUrl"), str) and r["displayUrl"].startswith("http"):
            imgs.append(r["displayUrl"])
        out.append({
            "source": "instagram",
            "guid": "ig:" + sc,
            "url": url,
            "date": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "location": (r.get("locationName") or "").strip(),
            "text": (r.get("caption") or "").strip(),
            "images": imgs[:8],
            "links": {},
        })
    return out


def is_image_url(url):
    if not isinstance(url, str) or not url.startswith("http"):
        return False
    path = urllib.parse.urlsplit(url).path.lower()
    return not path.endswith(VIDEO_EXTS)


def normalize_threads(items):
    out = []
    for r in items:
        if r.get("dataType") != "post":
            continue
        url = (r.get("url") or "").strip()
        pid = str(r.get("id") or "").strip()
        if not pid and "/post/" in url:
            pid = url.rstrip("/").split("/post/")[-1].split("?")[0]
        ts = parse_iso_utc(r.get("createdAt"))
        if not pid or not ts or not url:
            continue
        imgs = []
        for u in r.get("images") or []:
            if is_image_url(u) and u not in imgs:
                imgs.append(u)
        text = (r.get("text") or "").strip()
        preview_url = (r.get("linkPreviewUrl") or "").strip()
        if preview_url and preview_url.startswith("http") and preview_url not in text:
            text = (text + "\n\n" + preview_url).strip()
        out.append({
            "source": "threads",
            "guid": "th:" + pid,
            "url": url,
            "date": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "text": text,
            "images": imgs[:8],
            "links": {},
        })
    return out


def fetch_apify_posts(now_utc):
    if not APIFY_TOKEN or (not IG_HANDLE and not THREADS_HANDLE):
        print("apify: disabled (no token or handles configured)")
        return []

    try:
        remaining = apify_remaining_usd()
    except ApifyError as e:
        print("apify: limits check failed (%s); skipping" % e, file=sys.stderr)
        return []

    if remaining < APIFY_MIN_REMAINING_USD:
        print("apify: skipped (remaining credit $%.2f < $%.2f)" % (remaining, APIFY_MIN_REMAINING_USD))
        return []

    try:
        recent_runs = (apify_json("GET", "actor-runs?desc=true&limit=20").get("data") or {}).get("items") or []
    except ApifyError as e:
        print("apify: run-history check failed (%s); failing closed" % e, file=sys.stderr)
        return []

    collected = []
    lookback = "%d days" % APIFY_LOOKBACK_DAYS
    if IG_HANDLE:
        try:
            ig_payload = {
                "addParentData": False,
                "directUrls": ["https://www.instagram.com/%s/" % IG_HANDLE],
                "resultsLimit": max(25, APIFY_LOOKBACK_DAYS),
                "resultsType": "posts",
                "onlyPostsNewerThan": lookback,
            }
            raw_ig = apify_run_and_fetch(
                "instagram", "apify~instagram-scraper", ig_payload, APIFY_IG_CAP_USD, recent_runs, now_utc
            )
            ig_posts = normalize_instagram(raw_ig)
            print("apify instagram: %d posts fetched" % len(ig_posts))
            collected.extend(ig_posts)
        except ApifyError as e:
            print("apify instagram: failed (%s)" % e, file=sys.stderr)

    if THREADS_HANDLE:
        try:
            th_payload = {
                "usernames": [THREADS_HANDLE],
                "profileContent": ["posts"],
                "maxItemsPerInput": max(40, APIFY_LOOKBACK_DAYS * 4),
                "postedAfter": lookback,
                "includeViewCounts": False,
                "includeReplyViewCounts": False,
                "includeReplies": False,
                "includeNestedReplies": False,
            }
            raw_th = apify_run_and_fetch(
                "threads", "deepmine~threads-scraper", th_payload, APIFY_THREADS_CAP_USD, recent_runs, now_utc
            )
            th_posts = normalize_threads(raw_th)
            print("apify threads: %d posts fetched" % len(th_posts))
            collected.extend(th_posts)
        except ApifyError as e:
            print("apify threads: failed (%s)" % e, file=sys.stderr)

    return collected


def norm_crosspost_text(text):
    t = re.sub(r"https?://\S+", "", (text or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def is_linkedin_crosspost(post, linkedin_index):
    if (post.get("source") or "linkedin") != "threads":
        return False
    dt = parse_iso_utc(post.get("date"))
    tn = norm_crosspost_text(post.get("text"))
    if not dt or not tn:
        return False
    tw = set(tn.split())
    for ldt, ln, lw in linkedin_index:
        if abs((dt - ldt).total_seconds()) > 72 * 3600:
            continue
        if tn == ln:
            return True
        if len(tn) >= 30 and len(ln) >= 30:
            if tn[:40] == ln[:40] or tn in ln or ln in tn:
                return True
            if (len(tw & lw) / max(1, len(tw | lw))) >= 0.70:
                return True
    return False


# ---------------------------------------------------------------------------
# RSS rendering


def smart_title(text, location="", src="linkedin"):
    """Build a short, scannable ~50-char title rather than a long mid-sentence wall."""
    if src == "instagram" and location:
        return location[:56]
    raw = (text or "").strip()
    if not raw:
        return "Photo" if src == "instagram" else "Post"
    first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    cleaned = re.sub(r"https?://\S+", "", first_line)
    cleaned = " ".join(cleaned.split()).strip(" -–—:;,")
    if not cleaned:
        return "Photo" if src == "instagram" else "Post"
    if len(cleaned) <= 55:
        return cleaned
    # Prefer cutting at a natural sentence or clause boundary between 16 and 55 chars
    for pat in (r"^(.{16,54}?[.?!])(?:\s|$)", r"^(.{16,52}?)(?:\s[-–—:]\s|:\s)"):
        m = re.match(pat, cleaned)
        if m:
            return m.group(1).strip()
    cut = cleaned[:52].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
    return (cut or cleaned[:50]) + "…"


def render_item(p):
    esc = html.escape
    src = p.get("source") or "linkedin"
    dt = parse_iso_utc(p.get("date"))
    if dt is None:
        return None

    body = []
    text = (p.get("text") or "").strip()
    for short, real in (p.get("links") or {}).items():
        text = text.replace(short, real)

    location = (p.get("location") or "").strip()
    if src == "instagram":
        if location:
            body.append("<p><strong>Instagram</strong> - %s</p>" % esc(location))
        else:
            body.append("<p><strong>Instagram</strong></p>")
    elif src == "threads":
        body.append("<p><strong>Threads</strong></p>")

    if text:
        safe = esc(text).replace("\n", "<br/>\n")
        safe = re.sub(r'(https?://[^\s<]+)', r'<a href="\1">\1</a>', safe)
        body.append("<p>%s</p>" % safe)

    for img in p.get("images", []):
        if is_image_url(img):
            body.append('<p><img src="%s" alt=""/></p>' % esc(img))

    if src == "instagram":
        body.append('<p><a href="%s">View on Instagram</a></p>' % esc(p["url"]))
        title = smart_title(text, location=location, src="instagram")
        category = "Instagram"
        guid_tag = '<guid isPermaLink="false">%s</guid>' % esc(p["guid"])
    elif src == "threads":
        body.append('<p><a href="%s">View on Threads</a></p>' % esc(p["url"]))
        title = smart_title(text, src="threads")
        category = "Threads"
        guid_tag = '<guid isPermaLink="false">%s</guid>' % esc(p["guid"])
    else:
        body.append('<p><a href="%s">View on LinkedIn</a></p>' % esc(p["url"]))
        title = smart_title(text, src="linkedin")
        category = "LinkedIn"
        guid_tag = '<guid isPermaLink="true">%s</guid>' % esc(p["url"])

    content = "\n".join(body)
    return """    <item>
      <title>%s</title>
      <link>%s</link>
      <category>%s</category>
      %s
      <pubDate>%s</pubDate>
      <description><![CDATA[%s]]></description>
    </item>""" % (esc(title), esc(p["url"]), esc(category), guid_tag, format_datetime(dt), content)


def main():
    now_utc = datetime.now(timezone.utc)
    cache = {}
    if os.path.exists(CACHE):
        with open(CACHE, encoding="utf-8") as f:
            cache = json.load(f)

    # 1. LinkedIn (hourly)
    try:
        found = profile_posts(get(PROFILE))
    except Exception as e:  # noqa: BLE001
        if not cache:
            raise
        print("profile fetch failed (%s); rebuilding from cache" % type(e).__name__, file=sys.stderr)
        found = []
    print("linkedin: %d posts" % len(found))

    new = 0
    for p in found:
        pid = post_id(p["url"])
        if pid in cache:
            if p["text"]:
                cache[pid]["text"] = p["text"]
            if p["date"]:
                cache[pid]["date"] = p["date"]
            continue
        print("  + new linkedin %s" % pid)
        p.update(enrich(p["url"], p["text"]))
        cache[pid] = p
        new += 1
        time.sleep(2)

    # 2. Apify Instagram + Threads (daily gated)
    apify_posts = fetch_apify_posts(now_utc)
    for p in apify_posts:
        k = cache_key(p)
        if k not in cache:
            new += 1
        cache[k] = p

    if not cache:
        raise SystemExit("no posts found and no cache - refusing to write empty feed")

    valid_items = [p for p in cache.values() if parse_iso_utc(p.get("date")) is not None]
    linkedin_index = []
    for p in valid_items:
        if (p.get("source") or "linkedin") == "linkedin":
            ln = norm_crosspost_text(p.get("text"))
            if ln:
                linkedin_index.append((parse_iso_utc(p["date"]), ln, set(ln.split())))

    deduped = []
    suppressed = 0
    for p in valid_items:
        if is_linkedin_crosspost(p, linkedin_index):
            suppressed += 1
            continue
        if p.get("images"):
            p["images"] = [u for u in p["images"] if is_image_url(u)]
        deduped.append(p)
    if suppressed:
        print("threads: suppressed %d LinkedIn cross-posts" % suppressed)

    items = sorted(deduped, key=lambda x: parse_iso_utc(x["date"]), reverse=True)[:KEEP]
    cache = {cache_key(p): p for p in items}
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=1, ensure_ascii=False)

    rendered = [r for r in (render_item(p) for p in items) if r]
    now_rfc = format_datetime(now_utc)
    image_xml = ""
    if SITE_ICON:
        image_xml = (
            "    <image>\n"
            "      <url>%s</url>\n"
            "      <title>Notes</title>\n"
            "      <link>%s</link>\n"
            "    </image>\n"
        ) % (html.escape(SITE_ICON), html.escape(SITE_URL))
    feed = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>Notes</title>
    <link>%s</link>
    <atom:link href="%s" rel="self" type="application/rss+xml"/>
%s    <description>Saved posts across LinkedIn, Instagram, and Threads, with full text and images.</description>
    <language>en</language>
    <lastBuildDate>%s</lastBuildDate>
    <ttl>60</ttl>
%s
  </channel>
</rss>
""" % (html.escape(SITE_URL), html.escape(os.environ.get("FEED_URL", "")), image_xml, now_rfc, "\n".join(rendered))

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "feed.xml"), "w", encoding="utf-8") as f:
        f.write(feed)
    print("wrote %s/feed.xml - %d items, %d new" % (OUT_DIR, len(rendered), new))


if __name__ == "__main__":
    main()
