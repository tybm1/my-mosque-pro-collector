"""Learn each mosque website's timetable recipe.

    python -m collector.learn --limit 120

For every source that has no recipe yet (or whose recipe broke):
  1. start at the mosque's website and find its prayer-times page(s)
     (links mentioning prayer / timetable / salah / jamaat, timetable PDFs,
     an embedded Mawaqit screen)
  2. show Claude a compact outline of the page (tables, elements holding times,
     timetable links) and ask where the JAMAAT times are
  3. turn the answer into a recipe and run it with plain code
  4. accept the recipe only if its times pass the sunrise/sunset checks AND agree
     with Claude reading the same page directly (≥ 90% of times within a minute)
  5. save the recipe, the timetable URL and the first days of times

Runs daily in the workflow until every website has been learned, then only
picks up new sources, broken recipes, and sites with nothing found (monthly).
"""
import argparse
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from . import config, fetch
from .extract import TIMETABLE_WORDS, MediaError, Reader, has_times, media_type_for, page_text, where
from .recipes import (PRAYER_KEYS, PRAYER_WORDS, RecipeError, apply_fields, apply_mawaqit, apply_table_html,
                      apply_table_pdf, context_of, css_path, link_words, mawaqit_slug, pdf_tables, signature,
                      page_images, soup_of, table_rows, times_in, old_file_year)
from .validate import check_timetable, to_minutes

MAX_PAGES_PER_SITE = 9
GUESS_PATHS = ("/prayer-times/", "/prayer-timetable/", "/timetable/", "/salah-times/", "/prayer-time/")  # usual places when the menu hides the link
MAX_RENDERS_PER_SITE = 3        # pages opened in a real browser when plain download shows no times
PAGE_WORDS = re.compile(r"prayer|salah|salat|namaz|jama'?a?h?t|iqam|timetable|time-table|times", re.I)
NOT_PAGES = re.compile(r"donat|zakat|login|account|cart|shop|wp-admin|facebook|twitter|instagram|whatsapp|mailto:|tel:|#", re.I)

RECIPE_PROMPT = """You are helping a mosque app read the published prayer times of {name} ({where}) automatically.
If the page shows several mosques (often named by street), map ONLY this mosque — match it by name OR by its street/address.
A mosque's own website often uses another name than ours (its charity, trust or building name). If the page shows only one mosque and its address is on the same street as ours, it IS this mosque even under another name: map it (the postcode may differ slightly). This adds to matching by name; it never replaces it.
Below is an outline of one page of the mosque's website{what}. Today is {today}.

We need the JAMAAT times (also called iqamah / congregation / jama'ah) — NOT the start / begins / adhan times.

Reply with ONLY one JSON object, one of:

1. A dated timetable table (one row per date):
{{"kind": "table", "table": "T0", "header_rows": 1, "date_col": 0,
  "date_style": "day_of_month" | "full_date",
  "cols": {{"fajr": {{"col": 3, "nth": 0}}, "dhuhr": {{...}}, "asr": {{...}}, "maghrib": {{...}}, "isha": {{...}}, "jumuah": {{...}} or null}}}}
   - "col" is the 0-based column number as shown in the outline; "nth" is which time inside that cell (0 = first, 1 = second) when a cell holds two times.
   - date_style "day_of_month" when the date column only has a day number (1, 2, 3 … or "Mon 1"); "full_date" when it has day and month.
   - Use null for a prayer with no jamaat column (e.g. Maghrib "at sunset").

2. A box showing only today's times (elements marked E…):
{{"kind": "fields", "fields": {{"fajr": {{"el": "E4", "nth": 0}}, "dhuhr": …, "asr": …, "maghrib": …, "isha": …, "jumuah": {{"el": "E20"}} or null}}}}
   - Pick the element holding the JAMAAT time for each prayer; "nth" as above when the element holds more than one time.

3. The jamaat times are not on this page but one of its links (L…) is the timetable:
{{"kind": "follow", "link": "L3"}}

4. This page has jamaat times but in a layout that can't be mapped as above — including a page with one
   table per month (a whole year), or column headings that don't line up with the cells:
{{"kind": "page_ai"}}

5. No jamaat times here (only start times, or no times at all):
{{"kind": "none", "reason": "short reason"}}

Never pick start/begins columns as jamaat. If you are not sure which column is jamaat, answer kind "none" with the reason.

OUTLINE:
{outline}
"""


# ──────────────────────────── outlines ────────────────────────────

MONTH_HEADING = re.compile(r"^\s*(january|february|march|april|may|june|july|august|september|october|november|december)"
                           r"(\s+\d{4})?\s*$", re.I)

def html_outline(html: bytes, base: str) -> tuple[str, dict]:
    soup = soup_of(html)
    refs, lines = {}, []
    tables = soup.find_all("table")
    for i, t in enumerate(tables):
        rows = table_rows(t)
        if not rows or not any(times_in(" ".join(r)) for r in rows):
            continue
        refs[f"T{i}"] = ("table", i)
        head = t.find_previous(string=MONTH_HEADING)
        under = f' under heading "{head.strip()[:30]}"' if head else ""
        lines.append(f"[T{i}] table{under}, {len(rows)} rows x {max(len(r) for r in rows)} cols")
        show = rows[:4] + (rows[-1:] if len(rows) > 4 else [])
        for k, r in enumerate(show):
            lines.append(f"   row{'' if k < 4 else ' (last)'}: " + " | ".join(f"{c}:{x[:30]}" for c, x in enumerate(r)))
    seen, n = set(), 0
    for s in soup.find_all(string=re.compile(r"\d{1,2}\s*[:.]\s*\d{2}")):
        el = s.parent
        if el is None or id(el) in seen or not times_in(el.get_text(" ")):
            continue
        seen.add(id(el))
        refs[f"E{n}"] = ("el", el)
        lines.append(f"[E{n}] \"{el.get_text(' ', strip=True)[:40]}\"   in: {context_of(el)[:160]}")
        n += 1
        if n >= 160:
            break
    k = 0
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"])
        label = a.get_text(" ", strip=True)
        if NOT_PAGES.search(href) or not (TIMETABLE_WORDS.search(label) or TIMETABLE_WORDS.search(href)):
            continue
        refs[f"L{k}"] = ("link", href, label)
        lines.append(f"[L{k}] {label[:60]} -> {href[:140]}")
        k += 1
        if k >= 25:
            break
    return "\n".join(lines)[:24000], refs


def pdf_outline(tables: list) -> tuple[str, dict]:
    refs, lines = {}, []
    for i, rows in enumerate(tables):
        if not rows or not any(times_in(" ".join(r)) for r in rows):
            continue
        refs[f"T{i}"] = ("table", i)
        lines.append(f"[T{i}] table, {len(rows)} rows x {max(len(r) for r in rows)} cols")
        for k, r in enumerate(rows[:4] + rows[-1:]):
            lines.append("   row: " + " | ".join(f"{c}:{x[:30]}" for c, x in enumerate(r)))
    return "\n".join(lines)[:24000], refs


def table_recipe(ans: dict, refs: dict, rows_of) -> dict | None:
    ref = refs.get(str(ans.get("table")))
    if not ref or ref[0] != "table":
        return None
    idx = ref[1]
    cols = {}
    for key in (*PRAYER_KEYS, "jumuah"):
        c = (ans.get("cols") or {}).get(key)
        if isinstance(c, dict) and isinstance(c.get("col"), int):
            cols[key] = {"col": c["col"], "nth": int(c.get("nth") or 0)}
    if sum(k in cols for k in PRAYER_KEYS) < 3 or not isinstance(ans.get("date_col"), int):
        return None
    return {"index": idx, "sig": signature(rows_of(idx)), "header_rows": int(ans.get("header_rows") or 1),
            "date_col": ans["date_col"], "date_style": ans.get("date_style") or "day_of_month", "cols": cols}


def fields_recipe(ans: dict, refs: dict) -> dict | None:
    out = {}
    for key in (*PRAYER_KEYS, "jumuah"):
        f = (ans.get("fields") or {}).get(key)
        if not isinstance(f, dict):
            continue
        ref = refs.get(str(f.get("el")))
        if not ref or ref[0] != "el":
            continue
        el = ref[1]
        ctx = context_of(el)
        m = re.search(PRAYER_WORDS[key], ctx, re.I)
        out[key] = {"sel": css_path(el), "nth": int(f.get("nth") or 0), "label": m.group(0) if m else None}
    return out if sum(k in out for k in PRAYER_KEYS) >= 3 else None


# ──────────────────────────── checking a recipe ────────────────────────────

def agreement(a: dict, b: dict) -> tuple[float, int]:
    """Share of times two readings agree on (within a minute), and how many were compared."""
    same = total = 0
    for d in set(a) & set(b):
        for p in PRAYER_KEYS:
            x, y = to_minutes((a[d] or {}).get(p), p), to_minutes((b[d] or {}).get(p), p)
            if x is None or y is None:
                continue
            total += 1
            same += abs(x - y) <= 1
    return (same / total if total else 0.0), total


class Learner:
    def __init__(self, reader: Reader, today: date):
        self.reader, self.today = reader, today

    def ask_recipe(self, m: dict, outline: str, what: str = "") -> dict:
        return self.reader.ask(RECIPE_PROMPT.format(name=m["name"], where=where(m), today=self.today,
                                                    what=what, outline=outline))

    def verify(self, m: dict, days: dict, *, text=None, data=None, media_type=None) -> tuple[bool, str, dict]:
        clean, problems, ok = check_timetable(days, m["lat"], m["lng"], self.today)
        if not ok:
            return False, "recipe times failed checks: " + "; ".join(problems[:2]), {}
        ai = self.reader.read(m, self.today, text=text, data=data, media_type=media_type)
        if not ai.get("has_jamaat"):
            return False, "AI reading of the same page found no jamaat times", {}
        share, n = agreement(clean, ai.get("days", {}))
        if n < 3 or share < 0.9:
            return False, f"recipe and AI reading disagree ({share:.0%} of {n} times match)", {}
        return True, f"{len(clean)} days, {share:.0%} agreement with AI reading", clean

    # one HTML page
    def try_page(self, m: dict, url: str, body: bytes) -> tuple[dict | None, str, dict, list]:
        """Returns (recipe or None, message, clean_days, follow_urls)."""
        slug = mawaqit_slug(body)
        if slug:
            r, msg, days = self.try_mawaqit(m, slug)
            if r:
                return r, msg, days, []
        text, files = page_text(body, url)
        if PAGE_WORDS.search(urlparse(url).path) or re.search(r"timetable|prayer times|salah times|jama'?at times", text[:3000], re.I):
            # a timetable often appears as a picture on the prayer-times page rather than as a link
            imgs = [h for h, alt in page_images(soup_of(body), url)]
            imgs.sort(key=lambda h: (not re.search(r"time|table|salah|prayer|namaz|jama", h, re.I),
                                     not re.search(rf"{self.today.year}|{self.today.strftime('%b')}", h, re.I)))
            files = list(dict.fromkeys(files + imgs[:2]))
        outline, refs = html_outline(body, url)
        if not has_times(text):
            return None, "no times on page", {}, files
        if not any(k[0] == "T" for k in refs) and sum(k[0] == "E" for k in refs) < 5:
            # the text has times but no single element does (e.g. hours and minutes in separate boxes on a
            # prayer screen): nothing to map, so let AI read the text — still checked like everything else
            ans = {"kind": "page_ai"}
        else:
            ans = self.ask_recipe(m, outline)
        kind = ans.get("kind")
        if kind == "table":
            spec = table_recipe(ans, refs, lambda i: table_rows(soup_of(body).find_all("table")[i]))
            if spec:
                recipe = {"kind": "table", "table": spec}
                try:
                    days = apply_table_html(recipe, body, self.today)
                    ok, msg, clean = self.verify(m, days, text=text)
                    if ok:
                        return recipe, msg, clean, []
                    return None, msg, {}, files
                except RecipeError as e:
                    return None, str(e), {}, files
        if kind == "fields":
            spec = fields_recipe(ans, refs)
            if spec:
                recipe = {"kind": "fields", "fields": spec}
                try:
                    days = apply_fields(recipe, body, self.today)
                    ok, msg, clean = self.verify(m, days, text=text)
                    if ok:
                        return recipe, msg, clean, []
                    return None, msg, {}, files
                except RecipeError as e:
                    return None, str(e), {}, files
        if kind == "follow":
            ref = refs.get(str(ans.get("link")))
            return None, "timetable is on a linked page", {}, ([ref[1]] if ref and ref[0] == "link" else []) + files
        if kind == "page_ai":
            ai = self.reader.read(m, self.today, text=text)
            clean, problems, ok = check_timetable(ai.get("days", {}), m["lat"], m["lng"], self.today)
            if ai.get("has_jamaat") and ok:
                return {"kind": "page_ai"}, f"AI reads this page ({len(clean)} days)", clean, []
            return None, "page times could not be read reliably", {}, files
        return None, ans.get("reason") or "no jamaat times on page", {}, files

    def try_mawaqit(self, m: dict, slug: str) -> tuple[dict | None, str, dict]:
        url = f"https://mawaqit.net/en/{slug}"
        try:
            body, _, _ = fetch.get(url)
            days = apply_mawaqit(body, self.today)
        except (fetch.Blocked, fetch.FetchError, RecipeError) as e:
            return None, f"Mawaqit: {e}", {}
        clean, problems, ok = check_timetable(days, m["lat"], m["lng"], self.today)
        if not ok:
            return None, "Mawaqit times failed checks: " + "; ".join(problems[:2]), {}
        return {"kind": "mawaqit", "slug": slug, "url": url}, f"Mawaqit screen, {len(clean)} days", clean

    def try_file(self, m: dict, page_url: str | None, href: str, label: str) -> tuple[dict | None, str, dict]:
        """One bad file (wrong type label, huge picture, broken PDF) must not stop the rest of the site."""
        try:
            return self._try_file(m, page_url, href, label)
        except MediaError as e:
            return None, f"file: {e}", {}
        except Exception as e:
            if type(e).__name__ != "BadRequestError":     # anthropic: the API refused this file
                raise
            return None, "file: the AI could not open this file", {}

    def _try_file(self, m: dict, page_url: str | None, href: str, label: str) -> tuple[dict | None, str, dict]:
        old = old_file_year(href, self.today)
        if old:
            return None, f"timetable file is from {old} (old)", {}
        try:
            data, ctype, _ = fetch.get(href)
        except (fetch.Blocked, fetch.FetchError) as e:
            return None, f"file: {e}", {}
        mt = media_type_for(href, ctype)
        if not mt:
            return None, "link is not a PDF or image", {}
        base = {"link_from": page_url, "words": link_words(href, label), "file": href if not page_url else None}
        if mt == "application/pdf":
            try:
                tables, _ = pdf_tables(data)
            except Exception:
                tables = []
            outline, refs = pdf_outline(tables)
            if refs:
                ans = self.ask_recipe(m, outline, " (tables extracted from its timetable PDF)")
                if ans.get("kind") == "table":
                    spec = table_recipe(ans, refs, lambda i: tables[i])
                    if spec:
                        recipe = {"kind": "table", "source": "pdf", "table": spec, **base}
                        try:
                            days = apply_table_pdf(recipe, data, self.today, label + " " + href)
                            ok, msg, clean = self.verify(m, days, data=data, media_type=mt)
                            if ok:
                                return recipe, "PDF table: " + msg, clean
                        except RecipeError:
                            pass
        ai = self.reader.read(m, self.today, data=data, media_type=mt)
        clean, problems, ok = check_timetable(ai.get("days", {}), m["lat"], m["lng"], self.today)
        if ai.get("has_jamaat") and ok:
            return {"kind": "file_ai", **base}, f"AI reads the {'PDF' if mt.endswith('pdf') else 'image'} ({len(clean)} days)", clean
        return None, "timetable file has no readable jamaat times", {}

    def learn(self, m: dict, start: str) -> tuple[dict, str, dict, str]:
        """Returns (recipe, message, clean_days, timetable_url)."""
        site = urlparse(start).netloc.lower().removeprefix("www.")
        queue, seen, notes, guesses = [start], set(), [], set()
        pages = renders = 0
        while queue and pages < MAX_PAGES_PER_SITE:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            try:
                body, ctype, _ = fetch.get(url)
            except fetch.Blocked as e:
                if url == start:
                    raise
                notes.append(f"{url}: blocked")
                continue
            except fetch.FetchError as e:
                if url not in guesses:
                    notes.append(f"{url}: {e}")
                if url == start and pages == 0:
                    # the saved page is gone (moved / renamed, e.g. HTTP 404): start again from the homepage
                    root = f"{urlparse(url).scheme}://{urlparse(url).netloc}/"
                    if root not in seen and root.rstrip("/") != url.rstrip("/"):
                        start = root
                        queue.insert(0, root)
                continue
            pages += 1
            if url == start:
                # the site may have moved (e.g. old domain → new domain): follow it, so links on the new
                # address count as the mosque's own pages
                moved = fetch.final_url.get(url, url)
                if moved != url:
                    site = urlparse(moved).netloc.lower().removeprefix("www.")
                    # keep `start` in step: "https://m.org" comes back as "https://m.org/", and the homepage
                    # checks below (open in a browser, page size note) test url == start
                    start = url = moved
                    seen.add(url)
            if media_type_for(url, ctype):
                recipe, msg, days = self.try_file(m, None, url, "")
                if recipe:
                    return recipe, msg, days, url
                notes.append(msg)
                continue
            if "html" not in ctype:
                continue
            recipe, msg, days, more = self.try_page(m, url, body)
            few = bool(recipe) and recipe["kind"] == "page_ai" and len(days) <= 2
            if ((few or msg == "page times could not be read reliably") and renders < MAX_RENDERS_PER_SITE
                    and (url == start or PAGE_WORDS.search(url) or screen_host(url))):
                # The plain download showed only a "today / next prayers" box (or text the AI couldn't read
                # with confidence); the full month table is often filled in by JavaScript (e.g.
                # lancasterisoc.org/times). Open it in a browser and keep whichever reading covers more
                # days — both are checked the same way.
                renders += 1
                try:
                    rbody = fetch.render(url)
                except (fetch.Blocked, fetch.FetchError):
                    rbody = None
                if rbody:
                    r2, msg2, days2, more2 = self.try_page(m, url, rbody)
                    if r2 and len(days2) > len(days):
                        if r2["kind"] in ("table", "fields", "page_ai"):
                            r2["render"] = True
                        return r2, msg2 + " (page opened in a browser)", days2, r2.get("url") or url
                    if not recipe:
                        more = list(dict.fromkeys(more + more2))
                        body = rbody
                        msg = f"{msg} (also checked in a browser)"
            if recipe:
                return recipe, msg, days, recipe.get("url") or url
            if msg == "no times on page" and renders < MAX_RENDERS_PER_SITE and (url == start or PAGE_WORDS.search(url) or screen_host(url)):
                # Many mosque sites fill in the times with JavaScript: open the page in a browser and look again.
                renders += 1
                try:
                    rbody = fetch.render(url)
                except (fetch.Blocked, fetch.FetchError) as e:
                    notes.append(f"{urlparse(url).path or '/'}: browser — {e}")
                else:
                    recipe, msg, days, more2 = self.try_page(m, url, rbody)
                    if recipe:
                        if recipe["kind"] in ("table", "fields", "page_ai"):
                            recipe["render"] = True
                        return recipe, msg + " (page opened in a browser)", days, recipe.get("url") or url
                    more = list(dict.fromkeys(more + more2))
                    body = rbody                # look for timetable links on the rendered page too
                    msg = f"{msg} (also checked in a browser)"
            if msg.startswith("no times on page") and url == start:
                first = page_text(body, url)[0].strip().split("\n")[0][:60]
                msg = f"{msg} [{len(body) // 1024} KB, starts '{first}']"
            notes.append(f"{urlparse(url).path or '/'}: {msg}")
            # timetable files linked from this page
            for href in more:
                if TIMETABLE_FILE_RX.search(href) or re.search(r"\.(png|jpe?g|webp)", href, re.I):
                    label = next((a.get_text(" ", strip=True) for a in soup_of(body).find_all("a", href=True)
                                  if urljoin(url, a["href"]) == href), "")
                    recipe, msg2, days = self.try_file(m, url, href, label)
                    if recipe:
                        return recipe, msg2, days, href if recipe.get("file") else url
                    notes.append(msg2)
                elif href not in seen:
                    queue.insert(0, href)
            # other prayer-times pages on the same site, best first
            if url == start or pages <= 2:
                for link in candidate_pages(body, url, site):
                    if link not in seen and link not in queue:
                        queue.append(link)
            if pages == 1:
                root = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
                for path in GUESS_PATHS:
                    g = root + path
                    if g not in seen and g not in queue and g.rstrip("/") not in queue:
                        guesses.add(g)
                        queue.append(g)
        if pages == 0 and notes:
            # Not one page could be loaded (DNS failure, timeout, HTTP 5xx): the site is down, which tells us
            # nothing about whether it publishes times. Marked so it is looked at again in a few days instead
            # of a month (Misbah-ul-Qur'an Birmingham was parked on 21 Nov by a DNS blip; its times are online).
            return {"kind": "none"}, (UNREACHABLE + "; ".join(notes[-2:]))[:300], {}, start
        return {"kind": "none"}, "; ".join(notes[-4:])[:300] or "no timetable found", {}, start


UNREACHABLE = "site unreachable: "
UNREACHABLE_RETRY_DAYS = 3


WORKING_KINDS = ("table", "fields", "mawaqit", "page_ai", "file_ai")
RELEARN_TRIES = 3
MONTH_START_TRIES = 14  # days: in the first half of a month many sites have not yet put up the new month's timetable
MONTH_START_DAYS = 14


def worked_recently(src: dict, days: int = 7) -> bool:
    """True if this source gave times in the last few days (so 'no times on page' now is probably a blip)."""
    try:
        when = datetime.fromisoformat(str(src.get("last_changed")).replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - when < timedelta(days=days)


def keep_working_recipe(prev: dict | None, recipe: dict, msg: str, recent: bool = False,
                        today: date | None = None) -> tuple[dict, str, str]:
    """A site that had a working recipe and now shows no times is often only briefly down or mid-update.
    Don't switch it off for a month on one bad look: keep the old recipe (status 'broken', so the daily run
    still tries it and falls back to an AI read) and learn again next run. Give up after RELEARN_TRIES looks.
    Returns (recipe, recipe_status, message)."""
    prev = prev or {}
    if recipe["kind"] != "none":
        return recipe, "ok", msg
    if prev.get("kind") not in WORKING_KINDS and not recent and not prev.get("relearn_misses"):
        return recipe, "none", msg
    # At most one miss is counted per day: extra learning batches on the same day (dispatched by hand) used to
    # burn through the tries in hours — Madni Jamia, Masjid Uthman, LICS and Al-Quba lost their monthly-file
    # recipes on 3 Dec, before their December files were even posted.
    day = today.isoformat() if today is not None else None
    tries = int(prev.get("relearn_misses") or 0) + (0 if day and prev.get("relearn_day") == day else 1)
    tries = max(tries, 1)
    limit = MONTH_START_TRIES if today is not None and today.day <= MONTH_START_DAYS else RELEARN_TRIES
    if tries >= limit:
        return recipe, "none", f"{msg} (no times found on {tries} days)"
    base = prev if prev.get("kind") in WORKING_KINDS else {"kind": "none"}
    kept = {**base, "relearn_misses": tries, **({"relearn_day": day} if day else {})}
    return (kept, "broken",
            f"no times found when learning again ({tries}/{limit}), will try again next run: {msg}")


TIMETABLE_FILE_RX = re.compile(r"\.(pdf|png|jpe?g|webp)(\?|$)", re.I)


# Timetable services many mosques use instead of putting times on their own site. A link or embedded
# frame pointing at one of these is the mosque's own live timetable, so it is followed even though
# it is on another website. (Mawaqit is handled separately.)
SCREEN_HOSTS = ("masjidbox.com", "mymasjid.uk", "my-masjid.com", "masjidal.com", "fiveprayers.org")


def screen_host(url: str) -> bool:
    host = urlparse(url).netloc.lower()
    return any(host == h or host.endswith("." + h) for h in SCREEN_HOSTS)


def candidate_pages(body: bytes, base: str, site: str) -> list[str]:
    soup = soup_of(body)
    scored = []
    for tag in soup.find_all("iframe", src=True):
        src = urljoin(base, tag["src"])
        if screen_host(src):
            scored.append((10, src))
    for a in soup.find_all("a", href=True):
        href = urljoin(base, a["href"]).split("#")[0]
        if not href.startswith("http"):
            continue
        if screen_host(href):
            scored.append((9, href))
            continue
        if NOT_PAGES.search(href) or TIMETABLE_FILE_RX.search(href):
            continue
        host = urlparse(href).netloc.lower().removeprefix("www.")
        if host != site and not host.endswith("." + site):
            # the mosque's own subdomains count as its site (e.g. prayertime.duhornchurch.org.uk)
            continue
        hay = a.get_text(" ", strip=True) + " " + urlparse(href).path
        if not PAGE_WORDS.search(hay):
            continue
        score = sum(bool(re.search(w, hay, re.I)) for w in (r"prayer", r"timetable", r"jama", r"salah|salat|namaz", r"iqam", r"times"))
        scored.append((score, href))
    out = []
    for _, h in sorted(scored, key=lambda x: -x[0]):
        if h not in out:
            out.append(h)
    return out[:5]


def due(store, limit: int) -> list[dict]:
    if limit <= 0:          # "--limit 0" means none (a "0--1" row range returned every due site)
        return []
    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # A site that refused us is asked again once a week: refusals are often a passing firewall or
    # robots.txt glitch. A robots.txt that really says no is still obeyed every time.
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # a site that couldn't be reached at all is looked at again after a few days, not a month
    down_ago = (datetime.now(timezone.utc) - timedelta(days=UNREACHABLE_RETRY_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = store._req("GET", "sources?select=*,mosques!inner(id,name,address,town,postcode,lat,lng,website)"
                             "&enabled=is.true&mosques.active=is.true"
                             f"&or=(and(blocked_reason.is.null,or(recipe_status.is.null,recipe_status.eq.broken,"
                             f"and(recipe_status.eq.none,recipe_learned_at.lt.{month_ago}),"
                             f"and(recipe_status.eq.none,recipe_learned_at.lt.{down_ago},last_message.like.site unreachable*))),"
                             f"and(blocked_reason.not.is.null,last_checked.lt.{week_ago}))"
                             "&order=priority.desc,recipe_status.asc.nullsfirst,id", headers={"Range": f"0-{limit - 1}"})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=120, help="websites to learn this run")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--try", dest="try_url", metavar="URL",
                    help="learn one website and print the result, without touching the database")
    args = ap.parse_args()
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    if args.try_url:
        import json
        lat, lng = 52.48, -1.89          # checks use central England unless the mosque is in the database
        m = {"id": 0, "name": urlparse(args.try_url).netloc, "town": "UK", "lat": lat, "lng": lng}
        reader = Reader(max_calls=12)
        try:
            recipe, msg, days, url = Learner(reader, today).learn(m, args.try_url)
        except fetch.Blocked as e:
            print(json.dumps({"timetable_url": args.try_url, "recipe": None,
                              "message": f"website refuses automated visits — {e}", "ai_calls": reader.calls}, indent=2))
            return
        print(json.dumps({"timetable_url": url, "recipe": recipe, "message": msg, "ai_calls": reader.calls,
                          "first_days": dict(list(days.items())[:3])}, indent=2))
        return
    from .store import Store
    store = Store()
    reader = Reader(max_calls=config.MAX_AI_CALLS_LEARN)
    learner = Learner(reader, today)
    log, counts = [], {}

    def one(src):
        m = src["mosques"]
        now = datetime.now(timezone.utc).isoformat()
        try:
            recipe, msg, days, tt_url = learner.learn(m, src["url"])
        except fetch.Blocked as e:
            store.update_source(src["id"], {"blocked_reason": str(e), "last_status": "blocked", "last_checked": now})
            return "blocked", f"{m['name']}: blocked — {e}"
        except Exception as e:
            if "AI call limit" in str(e):
                return "stopped", f"{m['name']}: not learned (AI limit for this run reached)"
            if type(e).__name__ == "AIReplyError":   # unreadable AI answer: leave it queued for the next run
                return "stopped", f"{m['name']}: not learned ({str(e)[:80]})"
            store.update_source(src["id"], {"recipe_status": "none", "recipe_learned_at": now, "last_message": str(e)[:300]})
            return "error", f"{m['name']}: error — {str(e)[:120]}"
        breaks = int((src.get("recipe") or {}).get("breaks") or 0)
        if breaks >= 2 and recipe["kind"] in ("table", "fields"):
            # this site's layout keeps shifting: let AI read it whenever it changes instead
            recipe = {"kind": "page_ai", "render": bool(recipe.get("render")), "breaks": breaks}
            msg += " — layout changes often, so AI reads it when it changes"
        recipe, status, msg = keep_working_recipe(src.get("recipe"), recipe, msg, worked_recently(src), today)
        if status == "broken":
            store.update_source(src["id"], {"recipe": recipe, "recipe_status": "broken", "recipe_learned_at": now,
                                            "last_message": msg[:300], "blocked_reason": None})
            return "retry", f"{m['name']}: kept old recipe — {msg}"
        fields = {"recipe": recipe, "recipe_status": status, "recipe_learned_at": now, "last_message": msg[:300],
                  "last_hash": None, "blocked_reason": None}
        if tt_url != src["url"]:
            fields["url"] = tt_url
        try:
            store.update_source(src["id"], fields)
        except RuntimeError as e:                 # this timetable URL is already another source of the mosque
            if "duplicate" in str(e) or "23505" in str(e):
                fields.pop("url")
                store.update_source(src["id"], {**fields, "enabled": False, "last_message": "duplicate of another source"})
                return "duplicate", f"{m['name']}: same timetable as another source"
            raise
        if days:
            store.save_days(m["id"], src["id"], tt_url, days)
        return recipe["kind"], f"{m['name']}: {recipe['kind']} — {msg}"

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for fut in as_completed([pool.submit(one, s) for s in due(store, args.limit)]):
            kind, line = fut.result()
            counts[kind] = counts.get(kind, 0) + 1
            log.append(line)
    summary = (f"## Recipe learning — {today}\n\n" + " · ".join(f"{k}: {v}" for k, v in sorted(counts.items()))
               + f" · AI calls: {reader.calls}\n\n" + "\n".join(f"- {l}" for l in sorted(log)[:600]))
    print(summary)
    import os
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(summary + "\n")


if __name__ == "__main__":
    main()
