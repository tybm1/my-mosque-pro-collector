"""Read each mosque website's profile: Jumu'ah times, sisters' facilities, other facilities.

    python -m collector.profile --limit 200      # each mosque's profile, read ONCE
    python -m collector.profile --jumuah         # weekly: re-check Jumu'ah times only

For each mosque with a website (checked weekly, newest first):
  1. read the home page plus up to 4 pages about Jumu'ah / Friday prayer,
     facilities, sisters, about / visiting (opened in a browser when the plain
     page has almost no text)
  2. keep only the parts that mention those things (cheap)
  3. if that text changed since last week, Claude reads it and returns the
     Jumu'ah slots (khutbah / jamaat times), whether there is a sisters' area,
     and the facilities listed
  4. Jumu'ah times are checked to be between 11:30 and 15:30 before saving
The app shows these on the mosque page, with the website as the source.
"""
import argparse
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

from . import config, fetch
from .extract import CLOCK, MONTH_FILE, TIMETABLE_PAGE, Reader, page_text, where
from .recipes import old_file_year, pdf_tables, soup_of
from .learn import screen_host

PROFILE_WORDS = re.compile(r"jum[u']?'?[a]?h?|jumm?ah|jumu|friday|khutb|sister|women|ladies|female|facilit|wudu|wudhu|"
                           r"ablution|parking|wheelchair|disab|access|about|visit|contact", re.I)
NOT_PAGES = re.compile(r"donat|zakat|login|account|cart|shop|wp-admin|facebook|twitter|instagram|whatsapp|mailto:|tel:|"
                       r"\.(pdf|png|jpe?g|webp|zip|mp[34])(\?|$)", re.I)
MAX_PAGES = 6
JUM = re.compile(r"j[uo]mm?[uo]?['’‘ʿ`]?a?h?\b|jumu|friday|khutb", re.I)
HAS_TIME = CLOCK
MEDIA = re.compile(r"\.(pdf|png|jpe?g|webp)(\?|$)", re.I)

PROMPT = """These are extracts from the website of a UK mosque: {name}, {where}.
If the site covers several mosques or centres, answer ONLY for this one (match by name or street).

Return ONLY JSON:
{{"jumuah": {{"slots": [{{"name": "1st Jumu'ah", "khutbah": "13:15", "jamaat": "13:30"}}], "note": "short note, e.g. 'Khutbah in English and Arabic'" or null}} or null,
  "sisters": "yes" | "no" | "unknown",
  "sisters_note": "short, e.g. 'Sisters' prayer hall on the first floor'" or null,
  "facilities": ["Wudu area", "Parking", "Wheelchair access", ...]}}

Rules:
- Jumu'ah: only times printed for Friday prayer (khutbah / jamaat / adhan of Jumu'ah). 24-hour HH:MM. Use null for a part not printed. If no Jumu'ah times are printed, "jumuah": null.
- If summer and winter Jumu'ah times are both printed, give the ones that apply on {today} (UK clocks go back on the last Sunday of October).
- Jumu'ah note: only facts useful to a worshipper (khutbah language, brothers/sisters only, a different venue). Never describe the web page or what is or isn't printed. Otherwise null.
- "sisters": "yes" only if the text says there is a women's / sisters' prayer area or that sisters are welcome to pray; "no" only if it says there isn't; otherwise "unknown".
- facilities: only things the text clearly states (max 8, short names). Never guess.

EXTRACTS:
{text}
"""

TIME = re.compile(r"^(\d{1,2})[:.](\d{2})\s*(?:([ap])\.?\s*m\.?)?$", re.I)


def jumuah_minutes(t):
    """Minutes after midnight for a Friday time such as '13:15', '1:15', '1.15 pm' or '13:15pm'
    (sites often write a 24-hour time with 'pm' stuck on); None if it isn't a plausible Jumu'ah time."""
    m = TIME.match(str(t or "").strip())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    ap = (m.group(3) or "").lower()
    if ap == "a" and h != 11:        # Jumu'ah is never in the morning, except 11:xx am
        return None
    if h < 10:                       # '1:30' / '1:30 pm' means 13:30
        h += 12
    v = h * 60 + mi
    return v if 11 * 60 + 30 <= v <= 15 * 60 + 30 else None


def clean_jumuah(j):
    """Keep only plausible Friday times; returns None if nothing usable."""
    if not isinstance(j, dict):
        return None
    slots = []
    for s in (j.get("slots") or [])[:4]:
        if not isinstance(s, dict):
            continue
        k, q = jumuah_minutes(s.get("khutbah")), jumuah_minutes(s.get("jamaat"))
        if k is None and q is None:
            continue
        f = lambda v: None if v is None else f"{v // 60:02d}:{v % 60:02d}"
        slots.append({"name": str(s.get("name") or f"Jumu'ah {len(slots) + 1}")[:30], "khutbah": f(k), "jamaat": f(q)})
    if not slots:
        return None
    return {"slots": slots, "note": user_note(j.get("note"))}


# Sentences that describe the web page rather than the prayer are dropped: worshippers see this note.
META = re.compile(r"print|not stated|not given|not shown|not mention|label|listed|\bpage\b|\bsite\b|website|homepage|timetable|"
                  r"column|\btable\b|\btext\b|read as|assumed|typo|appears|apply on|applies on|\bshown\b|seasonal|summer|winter|"
                  r"clock|\bBST\b|\bGMT\b|\b20\d\d\b|approximate|outdated|out of date|check the|not included|not split|only one|"
                  r"no separate|no khutbah|no jamaat|no jama", re.I)


def user_note(note) -> str | None:
    if not note:
        return None
    parts = [p.strip() for p in re.split(r"(?<=[.;])\s+", str(note)) if p.strip()]
    if parts and not parts[-1].endswith((".", ";", "!", ")")):
        parts = parts[:-1]                                   # cut off mid-sentence
    keep = [p.rstrip(";").rstrip(".") for p in parts if not META.search(p)]
    out = ". ".join(keep)
    return (out + ".")[:140] if out else None


def relevant(text: str, limit: int = 6000) -> str:
    """The lines that mention Jumu'ah, sisters or facilities, with a little context."""
    lines = [l for l in text.split("\n") if l.strip()]
    keep = set()
    for i, l in enumerate(lines):
        if PROFILE_WORDS.search(l):
            keep.update(range(max(0, i - 3), min(len(lines), i + 8)))
    out = "\n".join(lines[i] for i in sorted(keep))
    return out[:limit]


def same_page(a: str | None, b: str | None) -> bool:
    """Same page whatever the scheme, www. or trailing slash (http://m.org == https://www.m.org/)."""
    if not a or not b:
        return False
    pa, pb = urlparse(a), urlparse(b)
    return (pa.netloc.lower().removeprefix("www."), pa.path.rstrip("/"), pa.query) == \
           (pb.netloc.lower().removeprefix("www."), pb.path.rstrip("/"), pb.query)


def site_pages(m: dict, start: str, extra: list[str] | None = None, render_first: bool = False,
               render: list[str] | None = None, timetable_pdfs: list[str] | None = None):
    """([(url, relevant text)], combined text, [Jumu'ah poster/PDF urls]) for the home page, the
    mosque's timetable page and the most relevant linked pages. Pages in `render` (the timetable page
    when its times only appear in a browser) are always opened in a browser. `timetable_pdfs`, if given,
    collects the timetable PDFs linked from those pages."""
    site = urlparse(start).netloc.lower().removeprefix("www.")
    got, queue, seen, media = [], [start] + [u for u in (extra or []) if u and not same_page(u, start)], set(), []
    while queue and len(got) < MAX_PAGES:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        asked = url
        try:
            body, ctype, _ = fetch.get(url)
        except fetch.Blocked:
            if url == start:
                raise
            continue
        except fetch.FetchError:
            continue
        if url == start:
            moved = fetch.final_url.get(url, url)       # site moved to a new address: its links are its own
            if moved != url:
                site = urlparse(moved).netloc.lower().removeprefix("www.")
                url = moved
        if "html" not in ctype:
            continue
        text, files = page_text(body, url)
        jum_lines = [l for l in text.split("\n") if JUM.search(l)]
        needs_browser = len(text) < 400 or render_first or (jum_lines and not HAS_TIME.search(relevant(text))) or \
            any(same_page(url, r) or same_page(asked, r) for r in (render or []))
        if needs_browser:                         # page fills in its content with JavaScript
            try:
                body = fetch.render(url)
                text, files = page_text(body, url)
            except (fetch.Blocked, fetch.FetchError):
                pass
        if timetable_pdfs is not None:
            timetable_pdfs += [f for f in files if re.search(r"\.pdf(\?|$)", f, re.I) and f not in timetable_pdfs]
        # Jumu'ah times posted as a poster image or PDF
        for tag in soup_of(body).find_all(["img", "a"]):
            src = tag.get("src") or tag.get("href") or ""
            label = " ".join(filter(None, [tag.get("alt"), tag.get("title"), tag.get_text(" ", strip=True) if tag.name == "a" else "", src]))
            if src and JUM.search(label) and (tag.name == "img" or MEDIA.search(src)):
                u = urljoin(url, src)
                if u not in media and not u.startswith("data:"):
                    media.append(u)
        rel = relevant(text)
        if rel:
            got.append((url, rel))
        if url == start or len(seen) <= 2:
            scored = []
            for a in soup_of(body).find_all("a", href=True):
                href = urljoin(url, a["href"]).split("#")[0]
                if screen_host(href):                    # MasjidBox / MyMasjid screen: shows Jumu'ah too
                    scored.append((4, href))
                    continue
                if NOT_PAGES.search(href) or urlparse(href).netloc.lower().removeprefix("www.") != site:
                    continue
                hay = a.get_text(" ", strip=True) + " " + urlparse(href).path
                score = (3 if re.search(r"jum|friday|khutb", hay, re.I) else 0) + \
                        (2 if re.search(r"sister|women|ladies|facilit", hay, re.I) else 0) + \
                        (2 if TIMETABLE_PAGE.search(hay) else 0) + \
                        (1 if re.search(r"about|visit|contact|prayer|service|amenit|our-mosque|centre", hay, re.I) else 0)
                if score:
                    scored.append((score, href))
            for tag in soup_of(body).find_all("iframe", src=True):
                src = urljoin(url, tag["src"])
                if screen_host(src):
                    scored.append((5, src))
            for _, h in sorted(scored, key=lambda x: -x[0]):
                if h not in queue and h not in seen:
                    queue.append(h)
    combined = "\n\n".join(f"[page {urlparse(u).path or '/'}]\n{t}" for u, t in got)[:20000]
    return got, combined, media[:3]


def other_month_file(url: str, today) -> bool:
    """A file named after other months only (Masjid Bilal still linked May-2026.pdf in December): its Jumu'ah
    may be the summer time, so it is not used. Files naming this month, or no month at all, are fine."""
    from urllib.parse import unquote
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    months = {m.lower()[:3] for m in MONTH_FILE.findall(name)}
    return bool(months) and today.strftime("%b").lower() not in months


def pdf_mentions_jumuah(url: str, today) -> bool:
    """A timetable PDF that prints Jumu'ah next to a time ("JUMU'AH PRAYERS: 1PM"), found without AI."""
    if old_file_year(url, today) or other_month_file(url, today):
        return False
    try:
        data, _, _ = fetch.get(url)
        return bool(PDF_JUMUAH.search(pdf_tables(data)[1] or ""))
    except Exception as e:                       # refused, missing or broken file: nothing to read
        print(f"  timetable PDF {url} not checked for Jumu'ah — {type(e).__name__}: {str(e)[:100]}")
        return False


PDF_JUMUAH = re.compile(r"(?i)\b(?:j[uo]mm?[uo]?['’‘ʿ`]?a?h?|khutbah?)\b[^\n]{0,60}?(?:\n[^\n]{0,40}?)?(?<![\d:.])\d{1,2}(?:[:.]\d{2}|\s*[ap]\.?m)")


POSTER_PROMPT = """This image/PDF is from the website of a UK mosque ({name}). If it covers several mosques, use only this one's times. If it shows Friday (Jumu'ah) prayer times,
return ONLY JSON {{"slots": [{{"name": "1st Jumu'ah", "khutbah": "13:15", "jamaat": "13:30"}}], "note": null}}; if the times change
with the clocks, give the ones that apply on {today}. If it shows no Jumu'ah times return {{"slots": []}}."""


def read_poster(m: dict, url: str, reader: Reader, today, why: list | None = None):
    """Jumu'ah from a poster / timetable file. `why` (optional) gets the reason when nothing comes back."""
    from .extract import MediaError, media_type_for, prepare_media
    note = why.append if why is not None else (lambda _: None)
    try:
        data, ctype, _ = fetch.get(url)
    except (fetch.Blocked, fetch.FetchError) as e:
        note(f"fetch: {str(e)[:80]}")
        return None
    mt = media_type_for(url, ctype)
    # PDFs from design programs are often big (abuzahra.org: 7 MB); the 5 MB cap is only for pictures
    if not mt or len(data) > (20_000_000 if mt == "application/pdf" else 5_000_000):
        note(f"file type {ctype} / {len(data) // 1024} KB")
        return None
    try:
        data, mt = prepare_media(data, mt)
    except MediaError as e:
        note(f"media: {str(e)[:80]}")
        return None
    import base64
    block = {"type": "document" if mt == "application/pdf" else "image",
             "source": {"type": "base64", "media_type": mt, "data": base64.standard_b64encode(data).decode()}}
    from .extract import UNREADABLE, parse_reply
    # 500 tokens was too little: most answers came back empty or cut off mid-JSON, so posters gave nothing.
    # Ask with room to spare, and once more with more room if the answer still isn't readable JSON.
    for max_tokens in (2000, 6000):
        reader._count()
        msg = reader.client.messages.create(model=config.CLAUDE_MODEL, max_tokens=max_tokens, messages=[{"role": "user", "content": [
            block, {"type": "text", "text": POSTER_PROMPT.format(name=m["name"], today=today)}]}])
        reply = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        ans = parse_reply(reply)
        if not ans.get(UNREADABLE):
            break
    j = clean_jumuah(ans)
    if not j:
        note("AI: " + " ".join(reply.split())[:160])
    return j


# "Jumu'ah ... 13:15", "Jumma Salah:\nFirst Salah: 12:15 PM", "Friday prayer 1:00pm"
JUMUAH_TIME = re.compile(r"(?i)\b(?:jum[a-z'’]*|friday)\b(?:(?!fajr|zuhr|dhuhr|duhr|asr|maghrib|isha|sunrise)[\s\S]){0,80}?(?<!\d)\d{1,2}[:.]\d{2}(?!\d)")


def read_profile(m: dict, start: str, reader: Reader, last_hash: str | None, today,
                 timetable_url: str | None = None, render_timetable: bool = False) -> dict:
    """Returns fields to save on the mosque (may be just profile_checked_at when nothing changed)."""
    now = datetime.now(timezone.utc).isoformat()
    pdfs = []
    pages, text, media = site_pages(m, start, [timetable_url] if timetable_url else None, timetable_pdfs=pdfs,
                                    render=[timetable_url] if render_timetable and timetable_url else None)
    if render_timetable and timetable_url and not any(same_page(u, timetable_url) for u, _ in pages):
        try:
            t2 = relevant(page_text(fetch.render(timetable_url), timetable_url)[0])
            if t2:
                pages.append((timetable_url, t2))
                text = (text + f"\n\n[page {urlparse(timetable_url).path or '/'}]\n{t2}")[:20000]
        except (fetch.Blocked, fetch.FetchError):
            pass
    h = hashlib.sha256((re.sub(r"\b\d{1,2}:\d{2}:\d{2}\b", "", text) + "|".join(media)).encode()).hexdigest()
    # Many timetable PDFs carry the Jumu'ah time under the table while the website itself never says it
    # (abuzahra.org: "JUMU'AH PRAYERS: 1PM"). A new month's file has a new address, so it is looked at again.
    if m.get("jumuah") is None and pdfs:
        h = hashlib.sha256((h + "|".join(sorted(pdfs)[:4])).encode()).hexdigest()
    if not text.strip() and not pdfs:
        return {"profile_checked_at": now, "profile_hash": h}
    if h == last_hash and not (m.get("jumuah") is None and "jumuah" in m and JUMUAH_TIME.search(text)):
        return {"profile_checked_at": now}
    # Same text, but no Jumu'ah stored although the text shows one next to a time: ask again. One empty
    # answer used to lock in "none" for good (Mitcham 439: "Jumma Salah: First Salah: 12:15 PM" on the
    # homepage since at least 2 Dec, unread until 7 Dec because the page hash never changed).
    ans = reader.ask(PROMPT.format(name=m["name"], where=where(m), today=today, text=text), max_tokens=800) if text.strip() else {}
    src = urlparse(start).netloc.lower().removeprefix("www.")
    fields = {"profile_checked_at": now, "profile_at": now, "profile_hash": h, "profile_src": src}
    j = clean_jumuah(ans.get("jumuah"))
    poster = None
    if not j:
        for u in media:                           # Jumu'ah times posted as an image or PDF
            j = read_poster(m, u, reader, today)
            if j:
                poster = u
                break
    if not j:
        for u in [u for u in pdfs[:4] if u not in media and pdf_mentions_jumuah(u, today)][:1]:
            why = []
            j = read_poster(m, u, reader, today, why)
            if j:
                poster = u
            else:
                print(f"  {m['name']}: Jumu'ah is mentioned in {u} but was not read — {'; '.join(why)}")
    jum_url = next((u for u, t in pages if re.search(r"jum|friday|khutb", urlparse(u).path, re.I)), None) or \
        next((u for u, t in pages if re.search(r"khutb|jamaa?t", t, re.I) and re.search(r"jum|friday", t, re.I)), start)
    fields["jumuah"] = {**j, "src": src, "url": poster or jum_url, "at": now[:10]} if j else None
    fac = [str(x)[:40] for x in (ans.get("facilities") or []) if isinstance(x, str)][:8]
    fields["facilities"] = fac or None
    sis = ans.get("sisters")
    if sis in ("yes", "no"):
        fields["sisters_web"] = sis
        fields["sisters_web_note"] = (str(ans.get("sisters_note"))[:160] if ans.get("sisters_note") else None)
    return fields


JUMUAH_ONLY = """This is text from the Jumu'ah / Friday prayer page of a UK mosque: {name}, {where}.
Return ONLY JSON {{"slots": [{{"name": "1st Jumu'ah", "khutbah": "13:15", "jamaat": "13:30"}}], "note": null}}. "note" only for facts useful to a worshipper (khutbah language, brothers/sisters only, a different venue), never about the web page.
24-hour HH:MM, null for parts not printed. If summer and winter times are both shown, give the ones for {today}
(UK clocks go back on the last Sunday of October, forward on the last Sunday of March). If none are shown: {{"slots": []}}.

TEXT:
{text}
"""


MANUAL = "manual"   # jumuah_hash value for Jumu'ah times entered by hand
TIMETABLE = "timetable"   # jumuah_hash value for Jumu'ah times taken from the Friday row of the daily timetable
TIMETABLE_FILE = "timetable-file"   # Jumu'ah read by AI from the timetable file whose Friday cell had several times
TRIED = "tried:"   # jumuah_hash prefix (with jumuah null): that timetable file was read and showed no Jumu'ah
NOT_ONE_JUMUAH = re.compile(r"khutb|adh[aā]n|azaan|azan|bay[a]+n|talk|lecture|\b1st\b|\b2nd\b|first|second|sisters|ladies", re.I)
CELL_TIME = re.compile(r"\b(\d{1,2})[:.](\d{2})\s*([ap])?\.?m?\b", re.I)


def jumuah_from_cell(cell, separate_slots: bool = False) -> dict | None:
    """Jumu'ah from the Friday cell of a daily timetable. Only an unambiguous cell is used: one clock time
    (e.g. '13:15', '1:00 PM'). Several times are only used when the source lists separate Jumu'ahs
    (Mawaqit's jumua / jumua2 / jumua3); otherwise '12:30, 13:15' could be khutbah + jamaat or two Jumu'ahs."""
    s = str(cell or "")
    if NOT_ONE_JUMUAH.search(s):
        return None
    times = CELL_TIME.findall(s)
    if not times or (len(times) > 1 and not separate_slots):
        return None
    slots = []
    for i, (h, mi, ap) in enumerate(times[:4]):
        h = int(h)
        if ap.lower() == "p" and h < 12:
            h += 12
        name = "Jumu'ah" if len(times) == 1 else ("1st", "2nd", "3rd", "4th")[i] + " Jumu'ah"
        slots.append({"name": name, "khutbah": None, "jamaat": f"{h}:{mi}"})
    j = clean_jumuah({"slots": slots})
    return j if j and len(j["slots"]) == len(slots) else None    # one implausible time: use none of them


def file_key(url: str) -> str:
    return TRIED + hashlib.sha256(url.encode()).hexdigest()[:16]


def jumuah_from_file(m: dict, r: dict, reader, today) -> tuple[dict | None, dict | None]:
    """The Friday cell has several times ('12:30, 13:30' — two Jumu'ahs, or khutbah + jamaat?). When it came from a
    timetable file (PDF / picture), let the AI read that file for Jumu'ah, where the labels tell which is which.
    Each file is read once: returns (jumuah, fields to save)."""
    url = r.get("source_url") or ""
    if reader is None or not MEDIA.search(url) or len(CELL_TIME.findall(str(r.get("jumuah") or ""))) < 2:
        return None, None
    old = m.get("jumuah") or {}
    if old and m.get("jumuah_hash") != TIMETABLE_FILE:
        return None, None                         # keep a single Friday time already taken from the timetable
    if m.get("jumuah_hash") == file_key(url) or url in (old.get("url"), old.get("file_tried")):
        return None, None                         # this file was read already
    why = []
    try:
        j = read_poster(m, url, reader, today, why)
    except Exception as e:                        # AI limit reached, API error: try again next run
        print(f"  {m['name']}: Jumu'ah from {url} — {str(e)[:100]}")
        return None, None
    if not j or not j.get("slots"):
        print(f"  {m['name']}: no Jumu'ah from {url} — {'; '.join(why)}")
        if not why or not why[0].startswith("AI:"):
            return None, None                     # file not fetched/readable: try again next run
        # the AI read the file and found no Jumu'ah: don't read it again (keep earlier times)
        return None, ({"jumuah": {**old, "file_tried": url}} if old else {"jumuah_hash": file_key(url)})
    return j, None


def latest_friday_cells(store, today) -> dict:
    """{mosque_id: (newest Friday Jumu'ah cell in the last 2 weeks, separate_slots, source_url)}."""
    frm = (today - timedelta(days=13)).isoformat()
    to = (today + timedelta(days=7)).isoformat()
    latest, start = {}, 0
    while True:
        page = store._req("GET", f"jamaat_times?select=mosque_id,day,jumuah,source_id,source_url&jumuah=not.is.null"
                                 f"&day=gte.{frm}&day=lte.{to}&order=day.desc", headers={"Range": f"{start}-{start + 999}"})
        for r in page:
            latest.setdefault(r["mosque_id"], r)
        if len(page) < 1000:
            break
        start += 1000
    sids = sorted({r["source_id"] for r in latest.values() if r.get("source_id")})
    kinds = {}
    for i in range(0, len(sids), 150):
        for s in store._req("GET", f"sources?select=id,recipe&id=in.({','.join(map(str, sids[i:i + 150]))})"):
            kinds[s["id"]] = (s.get("recipe") or {}).get("kind")
    return {mid: (r["jumuah"], kinds.get(r.get("source_id")) == "mawaqit", r.get("source_url")) for mid, r in latest.items()}


def fill_from_timetables(store, today, reader=None) -> list[str]:
    """Mosques whose daily timetable gives Jumu'ah on Fridays, but whose website profile gave none:
    use the timetable's Friday time. Never touches times entered by hand or read from the website."""
    frm, to = (today - timedelta(days=13)).isoformat(), (today + timedelta(days=7)).isoformat()
    latest, start = {}, 0
    while True:
        page = store._req("GET", f"jamaat_times?select=mosque_id,day,jumuah,source_id,source_url&jumuah=not.is.null"
                                 f"&day=gte.{frm}&day=lte.{to}&order=day.desc", headers={"Range": f"{start}-{start + 999}"})
        for r in page:
            latest.setdefault(r["mosque_id"], r)          # newest Friday first
        if len(page) < 1000:
            break
        start += 1000
    ids = list(latest)
    log, now = [], datetime.now(timezone.utc).isoformat()
    for i in range(0, len(ids), 150):
        chunk = ",".join(map(str, ids[i:i + 150]))
        mosques = store._req("GET", f"mosques?select=id,name,jumuah,jumuah_hash,profile_at&active=is.true&id=in.({chunk})"
                                    f"&or=(jumuah.is.null,jumuah_hash.eq.{TIMETABLE},jumuah_hash.eq.{TIMETABLE_FILE})")
        sids = ",".join(sorted({str(latest[m["id"]]["source_id"]) for m in mosques if latest[m["id"]].get("source_id")}))
        kinds = {s["id"]: (s.get("recipe") or {}).get("kind")
                 for s in (store._req("GET", f"sources?select=id,recipe&id=in.({sids})") if sids else [])}
        for m in mosques:
            r = latest[m["id"]]
            j = jumuah_from_cell(r["jumuah"], separate_slots=kinds.get(r.get("source_id")) == "mawaqit")
            how = TIMETABLE
            if not j and m.get("jumuah_hash") != MANUAL:
                j, mark = jumuah_from_file(m, r, reader, today)
                if mark:
                    store._req("PATCH", f"mosques?id=eq.{m['id']}", headers={"Prefer": "return=minimal"}, json=mark)
                how = TIMETABLE_FILE
            elif m.get("jumuah_hash") == TIMETABLE_FILE:
                continue                          # read from the file with labels: better than a bare cell
            if not j:
                continue
            old = m.get("jumuah") or {}
            if old.get("slots") == j["slots"] and m.get("jumuah_hash") == how:
                continue
            src = urlparse(r.get("source_url") or "").netloc.lower().removeprefix("www.") or None
            f = {"jumuah": {**j, "src": src, "url": r.get("source_url"), "at": today.isoformat()},
                 "jumuah_hash": how, "jumuah_checked_at": now}
            if not m.get("profile_at"):
                f["profile_at"] = now        # the app loads Jumu'ah only for mosques with a profile
            store._req("PATCH", f"mosques?id=eq.{m['id']}", headers={"Prefer": "return=minimal"}, json=f)
            log.append(f"{m['name']}: Jumu'ah {', '.join(s.get('jamaat') or s.get('khutbah') or '?' for s in j['slots'])}"
                       f" (from timetable{' file' if how == TIMETABLE_FILE else ''}, {r['day']})")
    return log
CLOCK_WINDOW = 14   # days after a UK clock change during which every Jumu'ah is re-read


def last_sunday(year: int, month: int):
    from datetime import date
    d = date(year, month, 31)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def recent_clock_change(today):
    """The UK clocks change on the last Sunday of March and October. Returns that date if it was
    within CLOCK_WINDOW days before today (Jumu'ah times usually move with the clocks), else None."""
    for d in (last_sunday(today.year, 10), last_sunday(today.year, 3)):
        if 0 <= (today - d).days <= CLOCK_WINDOW:
            return d
    return None


def refresh_jumuah(m: dict, reader: Reader, today, friday=None) -> dict:
    """Weekly: re-read only the page the Jumu'ah times came from; AI only when that page changed.
    friday: (cell, separate_slots, source_url) — this mosque's newest Friday cell in its daily timetable, if any."""
    j = m["jumuah"] or {}
    url = j.get("url")
    if not url or m.get("jumuah_hash") in (MANUAL, TIMETABLE, TIMETABLE_FILE):
        return {"jumuah_checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        return _refresh_jumuah(m, reader, today)
    except fetch.FetchError as e:
        return jumuah_page_gone(m, today, str(e), friday)


def jumuah_page_gone(m: dict, today, why: str, friday=None) -> dict:
    """The page our Jumu'ah times came from can't be read (HTTP 404 — moved, or the site is down). Don't keep
    showing those times unchecked: queue the whole website for a fresh read (the times may have moved to another
    page), and when the mosque's own daily timetable gives a clear Friday time, use that meanwhile.
    Refusals (robots.txt / 403) are fetch.Blocked and never come here."""
    f = {"profile_checked_at": None, "profile_hash": None, "_note": f"page unreadable ({why[:60]}); website queued for a re-read"}
    cell, separate, src_url = friday or (None, False, None)
    new = jumuah_from_cell(cell, separate_slots=separate) if cell else None
    if new:
        now = datetime.now(timezone.utc).isoformat()
        src = urlparse(src_url or "").netloc.lower().removeprefix("www.") or None
        f.update({"jumuah": {**new, "src": src, "url": src_url, "at": today.isoformat()},
                  "jumuah_hash": TIMETABLE, "jumuah_checked_at": now})
        f["_note"] += "; using the daily timetable's Friday time meanwhile"
    return f


def _refresh_jumuah(m: dict, reader: Reader, today) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    j = m["jumuah"] or {}
    url = j.get("url")
    change = recent_clock_change(today)
    force = bool(change and (j.get("at") or "") < change.isoformat())   # read before the clocks changed
    if MEDIA.search(url):                                     # poster / PDF
        data_hash = hashlib.sha256(fetch.get(url)[0]).hexdigest()
        if not force and data_hash == m.get("jumuah_hash"):
            return {"jumuah_checked_at": now}
        new = read_poster(m, url, reader, today)
    else:
        body, ctype, _ = fetch.get(url)
        text = relevant(page_text(body, url)[0])
        if not HAS_TIME.search(text):
            try:
                text = relevant(page_text(fetch.render(url), url)[0])
            except (fetch.Blocked, fetch.FetchError):
                pass
        data_hash = hashlib.sha256(re.sub(r"\b\d{1,2}:\d{2}:\d{2}\b", "", text).encode()).hexdigest()
        if not force and data_hash == m.get("jumuah_hash"):
            return {"jumuah_checked_at": now}
        new = clean_jumuah(reader.ask(JUMUAH_ONLY.format(name=m["name"], where=where(m), today=today, text=text[:8000]),
                                      max_tokens=400))
    f = {"jumuah_checked_at": now, "jumuah_hash": data_hash}
    if new:
        f["jumuah"] = {**new, "src": j.get("src"), "url": url, "at": now[:10]}
    elif m.get("jumuah_hash"):
        # The page changed but this read found no Jumu'ah. Keep the old times for now, but don't save the new
        # page hash (else the old times would be kept, unchecked, until the page changes again — Swindon
        # Shah Jalal kept its summer times through November that way) and queue a full website read.
        f = {"jumuah_checked_at": now, "profile_checked_at": None, "profile_hash": None}
    elif force and (m.get("profile_at") or "") < change.isoformat():
        # After a clock change the page we read before no longer shows the times (they often move to another
        # page or a poster). Queue the whole website for the next profile read so new times are found.
        f.update({"profile_checked_at": None, "profile_hash": None})
    return f


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--workers", type=int, default=config.WORKERS)
    ap.add_argument("--jumuah", action="store_true", help="weekly refresh of Jumu'ah times only")
    ap.add_argument("--try", dest="try_url", metavar="URL", help="read one website and print the profile (nothing saved)")
    args = ap.parse_args()
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    if args.try_url:
        r = Reader(max_calls=3)
        m = {"name": urlparse(args.try_url).netloc, "town": "UK"}
        ask = r.ask

        def show(prompt, **kw):                  # print what the AI is given and what it answers
            print("----- extracts sent -----\n" + prompt.split("EXTRACTS:", 1)[-1][:4000])
            ans = ask(prompt, **kw)
            print("----- AI answer -----\n" + json.dumps(ans, indent=2))
            return ans
        r.ask = show
        try:
            print(json.dumps(read_profile(m, args.try_url, r, None, today), indent=2))
        except fetch.Blocked as e:
            print(f"website refuses automated visits — {e}")
        return
    if args.limit <= 0:
        # "--limit 0" must mean none: as a database row range ("0--1") it returned every due mosque
        print("Profile reads: limit 0 — nothing read this run")
        return
    from .store import Store
    store = Store()
    reader = Reader(max_calls=config.MAX_AI_CALLS_LEARN)
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    if args.jumuah:
        change = recent_clock_change(today)
        stale = f",jumuah->>at.lt.{change.isoformat()}" if change else ""
        if change:
            print(f"Clocks changed on {change}: re-reading every Jumu'ah read before then")
        rows = store._req("GET", "mosques?select=id,name,address,town,postcode,jumuah,jumuah_hash,profile_at&active=is.true"
                                 f"&jumuah=not.is.null"
                                 f"&or=(jumuah_checked_at.is.null,jumuah_checked_at.lt.{week_ago}{stale})"
                                 "&order=jumuah_checked_at.asc.nullsfirst", headers={"Range": f"0-{args.limit - 1}"})
        changed, log = 0, []

        try:
            fridays = latest_friday_cells(store, today)
        except Exception:                           # only a fallback: never let it stop the refresh
            fridays = {}

        def jone(m):
            try:
                f = refresh_jumuah(m, reader, today, friday=fridays.get(m["id"]))
            except Exception as e:
                return f"{m['name']}: {str(e)[:100]}"
            note = f.pop("_note", None)
            store._req("PATCH", f"mosques?id=eq.{m['id']}", json=f, headers={"Prefer": "return=minimal"})
            return f"{m['name']}: " + ("updated " + ", ".join(s.get("jamaat") or s.get("khutbah") for s in f["jumuah"]["slots"])
                                       if f.get("jumuah") else "unchanged") + (f" — {note}" if note else "")
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            log = [f.result() for f in as_completed([pool.submit(jone, m) for m in rows])]
        print(f"## Jumu'ah refresh\n\n{len(rows)} checked · AI calls: {reader.calls}\n\n" + "\n".join(f"- {l}" for l in sorted(log)))
        report_timetable_fill(store, today, reader)
        return
    mosques = store._req("GET", "mosques?select=id,name,address,town,postcode,website,profile_hash,profile_at,jumuah,jumuah_hash,sisters_web,sources(url,recipe)"
                                "&active=is.true&website=not.is.null"
                                # never read, or no Jumu'ah found yet: look again every week (AI only
                                # when the website's text changed), so newly posted Jumu'ah times are picked up
                                f"&or=(profile_checked_at.is.null,and(jumuah.is.null,profile_checked_at.lt.{week_ago}))"
                                "&order=profile_priority.desc,profile_checked_at.asc.nullsfirst,id",
                         headers={"Range": f"0-{args.limit - 1}"})
    counts, log = {"jumuah": 0, "sisters": 0, "unchanged": 0, "nothing": 0, "blocked": 0, "error": 0}, []

    def one(m):
        try:
            src = next((s for s in (m.get("sources") or []) if s.get("url")), None)
            f = read_profile(m, m["website"], reader, m.get("profile_hash"), today,
                             timetable_url=src["url"] if src else None,
                             render_timetable=bool(src and (src.get("recipe") or {}).get("render")))
        except fetch.Blocked as e:
            store._req("PATCH", f"mosques?id=eq.{m['id']}", json={"profile_checked_at": datetime.now(timezone.utc).isoformat()},
                       headers={"Prefer": "return=minimal"})
            return "blocked", f"{m['name']}: website refuses automated visits"
        except Exception as e:
            return "error", f"{m['name']}: {str(e)[:120]}"
        if m.get("profile_at"):                     # a re-read that found nothing must not erase what we had
            for k in ("jumuah", "facilities"):
                if f.get(k) is None:
                    f.pop(k, None)
        if f.get("jumuah") and m.get("jumuah_hash") in (TIMETABLE, TIMETABLE_FILE):
            f["jumuah_hash"] = None                 # the website's own Jumu'ah page now gives the times
        if m.get("jumuah_hash") == MANUAL:          # times given to us by hand: never overwrite them
            f.pop("jumuah", None)
            if m.get("sisters_web"):
                f.pop("sisters_web", None)
                f.pop("sisters_web_note", None)
        store._req("PATCH", f"mosques?id=eq.{m['id']}", json=f, headers={"Prefer": "return=minimal"})
        if "profile_at" not in f:
            return "unchanged", f"{m['name']}: unchanged"
        bits = []
        if f.get("jumuah"):
            bits.append("Jumu'ah " + ", ".join(s.get("jamaat") or s.get("khutbah") for s in f["jumuah"]["slots"]))
        if f.get("sisters_web"):
            bits.append(f"sisters: {f['sisters_web']}")
        if f.get("facilities"):
            bits.append(f"{len(f['facilities'])} facilities")
        kind = "jumuah" if f.get("jumuah") else ("sisters" if f.get("sisters_web") else "nothing")
        return kind, f"{m['name']}: " + ("; ".join(bits) or "nothing found")

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for fut in as_completed([pool.submit(one, m) for m in mosques]):
            k, line = fut.result()
            counts[k] = counts.get(k, 0) + 1
            log.append(line)
    summary = (f"## Mosque profiles (Jumu'ah, sisters, facilities)\n\n" + " · ".join(f"{k}: {v}" for k, v in counts.items())
               + f" · AI calls: {reader.calls}\n\n" + "\n".join(f"- {l}" for l in sorted(log)[:600]))
    print(summary)
    import os
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(summary + "\n")
    report_timetable_fill(store, today, reader)


def report_timetable_fill(store, today, reader=None):
    try:
        log = fill_from_timetables(store, today, reader)
    except Exception as e:                       # never let this extra step fail the run
        log = [f"failed: {str(e)[:200]}"]
    summary = f"## Jumu'ah from daily timetables\n\n{len(log)} updated\n\n" + "\n".join(f"- {l}" for l in sorted(log))
    print(summary)
    import os
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as fh:
            fh.write(summary + "\n")


if __name__ == "__main__":
    main()
