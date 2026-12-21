"""Turn a fetched web page, PDF or photo into jamaat times, using Claude.

HTML pages are reduced to their visible text first (cheap). PDFs and images are
sent to Claude directly — it reads printed and scanned timetables.
"""
import base64
import hashlib
import json
import re
import calendar
from datetime import date, timedelta
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from . import config

TIMETABLE_WORDS = re.compile(r"timetable|time-table|prayer|salah|salat|namaz|jama'?a?h?t|iqam|calendar", re.I)
FILE_LINK = re.compile(r"\.(pdf|png|jpe?g|webp)(\?|$)", re.I)
MONTH_FILE = re.compile(r"(?<![a-z])(january|february|march|april|may|june|july|august|september|october|november|december"
                        r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)(?![a-z])", re.I)

# On a prayer-times page a PDF is often just called "Download PDF" with a random file name
# (samrcentre.org/salah-times: "December 2026 / Download PDF" -> /_files/ugd/fd4320_700a….pdf).
TIMETABLE_PAGE = re.compile(r"timetable|time-table|(prayer|salah|salat|namaz|jama'?a?h?t|iqam\w*)[-_ ]?times?", re.I)
PLAIN_PDF_LABEL = re.compile(r"^\W*(click here( to)?|please)?\W*(download|view|open|print|see)?\W*(the|our|as|a|here)?\W*(pdf|file|here|download)?\W*$", re.I)

PROMPT = """You are reading the published prayer timetable of a UK mosque: {name}, {where}.
If the page lists several mosques (e.g. a town's mosques side by side, often named by street), use ONLY this mosque's times — match it by name OR by its street/address.
A mosque's own website often uses another name than ours (its charity, trust or building name). If the page shows only one mosque and its address is on the same street as ours, it IS this mosque even under another name: read it (the postcode may differ slightly). This adds to matching by name; it never replaces it.
Today is {today}. Extract the JAMAAT times (also called iqamah, congregation, jama'ah) —
NOT the start / begins / adhan times. Many timetables show both; use only the jamaat column.
If the page shows only start times and no jamaat times, return has_jamaat false.

Return ONLY JSON in exactly this shape:
{{"has_jamaat": true,
  "days": {{"YYYY-MM-DD": {{"fajr": "HH:MM", "dhuhr": "HH:MM", "asr": "HH:MM", "maghrib": "HH:MM", "isha": "HH:MM", "jumuah": "13:15, 14:00"}}}},
  "note": "one short line about anything unusual"}}

Rules:
- Use 24-hour times. Afternoon/evening prayers are after 12:00.
- Include every date the timetable covers from {today} onwards (up to 2 months).
- A range like "1–7 Nov: Isha 19:30" applies to every date in the range.
- A jamaat time printed once for several days (a merged cell or bracket spanning the rows, ditto marks, or a jamaat column that is filled only on the day the time changes while the begin times are printed every day) applies to each of those days, up to the day before the next printed time for that prayer.
- A separate list that gives times only for named dates (e.g. a small "Fridays" box for another venue) applies to those dates only.
- On a page that shows one day's times, a short note about a coming change ("tomorrow Isha 19:15", "from Monday Fajr moves to 6:45") is not a timetable for that day: give no row for that date.
- Maghrib jamaat is often "sunset+5" or "after adhan": if no clock time is printed, use null.
- Use null for anything not shown. Never guess or calculate a time.
- "jumuah" only on Fridays, as printed (khutbah or jamaat times), else null.
- If no year is printed, assume the dates are in the current or next month around {today}.
"""


def where(m: dict) -> str:
    """'34 Jubilee Road, High Wycombe HP11 2PG' — helps match a mosque on pages listing several."""
    parts = [m.get("address"), m.get("town")]
    return ", ".join(x for x in parts if x) + (" " + m["postcode"] if m.get("postcode") else "")


_SPLIT_CLOCK = re.compile(r"(?m)^(\d{1,2})\n([0-5]\d)$")
# Since Nov 2026 MasjidBox also prints the colon and AM/PM in boxes of their own: '7\n:\n00\nAM'.
_SPLIT_COLON_CLOCK = re.compile(r"(?m)^(\d{1,2})\n:\n([0-5]\d)(?:\n([AaPp][Mm]))?$")


def join_split_clocks(text: str) -> str:
    """Prayer screens (e.g. MasjidBox) print hours and minutes in separate boxes, so the text reads
    'Fajr\n5\n22\nIqamah\n5\n45' (or '7\n:\n00\nAM'). Put them back together as 5:22 / 7:00 AM — only on
    pages that clearly do this (several such pairs), so ordinary numbers elsewhere are never turned into times.
    The colon form goes first, so a 'Jumuah\n1\n12\n:\n00' (first Jumu'ah at 12:00) isn't read as 1:12."""
    if len(_SPLIT_COLON_CLOCK.findall(text)) >= 5:
        text = _SPLIT_COLON_CLOCK.sub(lambda m: f"{m[1]}:{m[2]}" + (f" {m[3].upper()}" if m[3] else ""), text)
    if len(_SPLIT_CLOCK.findall(text)) >= 5:
        text = _SPLIT_CLOCK.sub(r"\1:\2", text)
    return text


ADDRESS_NOTE = "[Address shown on this site: "
_POSTCODE = re.compile(r"\b[A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2}\b")
_MAP_HOST = re.compile(r"(^|\.)(google\.[a-z.]+|maps\.apple\.com|bing\.com|openstreetmap\.org)$", re.I)


def site_addresses(soup) -> list[str]:
    """Addresses a page shows only in a map link (maps.google.com/?q=16-18 Pilgrims Way, London E6 1HW)
    or in its footer, which page_text drops. Many sites name the mosque differently from our list
    (e.g. by its charity's initials), and the address is what lets the reader see it is the same place."""
    found = []
    for a in soup.find_all(["a", "iframe"]):
        href = a.get("href") or a.get("src") or ""
        u = urlparse(href)
        if not _MAP_HOST.search(u.netloc or "") or "map" not in (u.netloc + u.path).lower():
            continue
        q = parse_qs(u.query)
        for key in ("q", "query", "daddr", "address", "destination"):
            for v in q.get(key, []):
                v = " ".join(v.split())
                if 6 <= len(v) <= 150 and not re.fullmatch(r"[-\d.,\s]+", v):   # not bare coordinates
                    found.append(v)
    for f in soup.find_all("footer"):
        for line in f.get_text("\n", strip=True).split("\n"):
            line = " ".join(line.split())
            if _POSTCODE.search(line) and len(line) <= 150:
                found.append(line)
    return list(dict.fromkeys(found))[:3]


OFFSET = re.compile(r"^\s*\+\s*(\d{1,2})\s*min(?:ute)?s?\.?\s*$", re.I)


def expand_offsets(soup) -> None:
    """A My-Masjid screen can show the congregation as minutes after the adhan: "Dhuhr | 12:13 | +10 min | 12:13
    (tomorrow)". Read as it stands, the only clock times are START times (Torbay, 21 Dec 2026: they were about to be
    taken as jamaat). Write the real time instead: 12:23. Only within one row, from the time just before the offset."""
    for node in soup.find_all(string=OFFSET):
        row = node.find_parent(["ul", "tr"])
        if row is None:
            continue
        before = None
        for s in row.find_all(string=True):
            if s is node:
                break
            m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", s)
            if m:
                before = (int(m.group(1)), int(m.group(2)))
        if before is None:
            continue
        total = before[0] * 60 + before[1] + int(OFFSET.match(node).group(1))
        node.replace_with(f"{total // 60 % 24}:{total % 60:02d}")


def page_text(html: bytes, base_url: str, today: date | None = None) -> tuple[str, list[str]]:
    """Visible text of an HTML page (tables kept as rows) and links to timetable files."""
    soup = BeautifulSoup(html, "html.parser")
    addresses = site_addresses(soup)
    expand_offsets(soup)
    body_len = len((soup.body or soup).get_text(" ", strip=True)) or 1
    for form in soup.find_all("form"):
        # ASP.NET WebForms sites wrap the WHOLE page in one <form> (dawatulig.org.uk/Timetable.aspx: the
        # December PDF link sat inside it, so the page looked empty). Keep the contents of a form that
        # holds the page itself; ordinary forms (contact, search, newsletter boxes) are still dropped below.
        if (form.find("input", attrs={"name": "__VIEWSTATE"})
                or len(form.get_text(" ", strip=True)) >= 0.6 * body_len):
            form.unwrap()
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe"]):
        tag.decompose()
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        tr.replace_with(soup.new_string(" | ".join(cells) + "\n"))
    text = re.sub(r"\n\s*\n+", "\n", soup.get_text("\n", strip=True))
    text = join_split_clocks(text)
    links, month_files, plain_pdfs = [], [], []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        label = a.get_text(" ", strip=True) + " " + href
        if FILE_LINK.search(href) and TIMETABLE_WORDS.search(label):
            links.append(href)
        elif FILE_LINK.search(href) and MONTH_FILE.search(urlparse(href).path.rsplit("/", 1)[-1]):
            month_files.append(href)    # a file named after a month (uploads/2026/11/November.pdf), no other words
        elif (re.search(r"\.pdf(\?|$)", href, re.I) and TIMETABLE_PAGE.search(urlparse(base_url).path)
              and PLAIN_PDF_LABEL.search(a.get_text(" ", strip=True))):
            plain_pdfs.append(href)     # only on a prayer-times page; the file is still checked like any other
    links += month_files + plain_pdfs
    links = rank_file_links(list(dict.fromkeys(links)), soup_labels(soup, base_url), today)
    text = text[:60000]
    if addresses:
        text += "\n" + "\n".join(ADDRESS_NOTE + a + "]" for a in addresses)
    return text, links[:3]


_MONTH_NAMES = [m.lower() for m in calendar.month_name]
_MONTH_ABBRS = [m.lower() for m in calendar.month_abbr]


def soup_labels(soup, base_url: str) -> dict[str, str]:
    out = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"])
        out[href] = (out.get(href, "") + " " + a.get_text(" ", strip=True)).strip()
    return out


def rank_file_links(links: list[str], labels: dict[str, str], today: date | None = None) -> list[str]:
    """Only the first few timetable files on a page are tried. A page listing a year of files oldest first
    (blackpool-mosque.co.uk/prayer-times: "January February 2026.pdf" … "November December 2026.pdf") put
    the current one 6th, so it was never read. Files naming this month (or the Islamic month now) go first,
    then next month's, then the rest in page order."""
    from urllib.parse import unquote
    from .recipes import hijri_month, hijri_months_named
    if today is None:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        today = datetime.now(ZoneInfo(config.TIMEZONE)).date()
    nxt = today.month % 12 + 1
    h_now = {hijri_month(today + timedelta(days=o)) for o in (-2, 0, 2)}

    def rank(href: str) -> int:
        name = unquote(urlparse(href).path.rsplit("/", 1)[-1])
        hay = (labels.get(href, "") + " " + name).lower()
        words = set(re.findall(r"[a-z]+", hay))
        if {_MONTH_NAMES[today.month], _MONTH_ABBRS[today.month]} & words or h_now & hijri_months_named(hay):
            return 0
        if {_MONTH_NAMES[nxt], _MONTH_ABBRS[nxt]} & words:
            return 1
        return 2
    return sorted(links, key=rank)


def fingerprint_text(text: str) -> str:
    """Fingerprint that ignores clocks/countdowns that change every minute on many pages."""
    stable = re.sub(r"\b\d{1,2}:\d{2}:\d{2}\b", "", text)
    stable = "\n".join(l for l in stable.split("\n") if not l.startswith(ADDRESS_NOTE))   # same hash as before
    return hashlib.sha256(stable.encode()).hexdigest()


# A clock time in page text: '5:24', '17.30', also with am/pm stuck on ('5:24am', '12:30pm')
CLOCK = re.compile(r"\b\d{1,2}[:.]\d{2}(?:\b|(?=[ap]\.?m\b))", re.I)


def has_times(text: str) -> bool:
    return len(_CLOCK.findall(text)) >= 5


MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december")
_MONTH_LINE = re.compile(r"^\s*(" + "|".join(MONTHS) + r")(\s+\d{4})?\s*$", re.I | re.M)
_CLOCK = CLOCK


def focus_month(text: str, today: date) -> str:
    """Pages that print a whole year (twelve tables, each under a month-name heading) are cut down to
    this month's table (plus next month's near the month end), so the reader doesn't run out of room or
    mix the months up. Text without such headings, or where this month's table can't be found, is left as is."""
    if len(text) < 15000:
        return text
    heads = list(_MONTH_LINE.finditer(text))
    if len(heads) < 4:
        return text
    sections = []                                   # (month index, start, end, clock times)
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        sections.append((MONTHS.index(h.group(1).lower()), h.start(), end, len(_CLOCK.findall(text, h.start(), end))))
    want = [today.month - 1] + ([today.month % 12] if today.day >= 24 else [])
    keep = {}
    for mi in want:
        best = max((s for s in sections if s[0] == mi), key=lambda s: s[3], default=None)
        if best and best[3] >= 40:                  # a real month table (≈28+ rows), not a tab label
            keep[mi] = text[best[1]:best[2]]
    if (today.month - 1) not in keep:
        return text
    keep = list(keep.values())
    top = text[:min(2000, heads[0].start())]          # page title / mosque name / column notes
    return top + "\n…\n" + "\n…\n".join(keep)


# The API account itself can't answer (credit used up, key revoked/disabled). On 12–13 Dec 2026 the credit
# ran out and every AI call failed with "400 Your credit balance is too low": each one counted as a site
# error, so 17 working sites were switched off and the learner parked ~46 as "no times". It is never the
# site's fault, so it is raised as the run-wide "AI call limit" stop every caller already treats as
# "not read this run, try again next run", and the rest of the run makes no more AI calls.
ACCOUNT_ERRORS = ("credit balance is too low", "plans & billing", "invalid x-api-key", "authentication_error",
                  "permission_error", "your api key", "organization has been disabled")


def account_problem(e: Exception) -> bool:
    return any(k in str(e).lower() for k in ACCOUNT_ERRORS)


class _GuardedClient:
    """client.messages.create that turns an API-account failure into the run's AI-limit stop."""

    def __init__(self, client, reader):
        self._client, self._reader = client, reader
        self.messages = self

    def create(self, **kw):
        try:
            return self._client.messages.create(**kw)
        except Exception as e:
            if not account_problem(e):
                raise
            with self._reader._lock:
                self._reader.calls = self._reader.max_calls      # no more AI calls this run
                self._reader.account_error = str(e)[:200]
            raise RuntimeError(f"AI call limit for this run reached — the AI account refused: {str(e)[:120]}") from e


class Reader:
    """Wraps the Claude API; counts calls so a run can't overspend."""
    account_error = None

    def __init__(self, max_calls: int | None = None):
        import threading
        import anthropic
        self.client = _GuardedClient(anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY), self)
        self.calls = 0
        self.max_calls = max_calls or config.MAX_AI_CALLS
        self._lock = threading.Lock()

    def _count(self):
        with self._lock:
            if self.calls >= self.max_calls:
                raise RuntimeError("AI call limit for this run reached"
                                   + (f" — the AI account refused: {self.account_error[:80]}" if self.account_error else ""))
            self.calls += 1

    def ask(self, prompt: str, max_tokens: int = 2000) -> dict:
        """Any question that should come back as JSON (used to learn recipes and read profiles).
        An answer that isn't readable JSON (e.g. cut off at max_tokens) is asked again once with more
        room; if it still can't be read, AIReplyError is raised so the caller retries on a later run
        instead of saving "nothing found" and never asking again."""
        reply, stop = "", None
        for attempt in range(2):
            self._count()
            msg = self.client.messages.create(model=config.CLAUDE_MODEL,
                                              max_tokens=max_tokens if attempt == 0 else max(4 * max_tokens, 4000),
                                              messages=[{"role": "user", "content": prompt}])
            reply = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            stop = getattr(msg, "stop_reason", None)
            out = parse_reply(reply)
            if not out.get(UNREADABLE):
                return out
        raise AIReplyError(f"AI answer could not be read (stop: {stop}): {reply[:80]!r}")

    def read(self, mosque: dict, today: date, *, text: str | None = None,
             data: bytes | None = None, media_type: str | None = None) -> dict:
        self._count()
        prompt = PROMPT.format(name=mosque["name"], where=where(mosque), today=today.isoformat())
        content = []
        if data is not None:
            data, media_type = prepare_media(data, media_type)
            b64 = base64.standard_b64encode(data).decode()
            if media_type == "application/pdf":
                content.append({"type": "document", "source": {"type": "base64", "media_type": media_type, "data": b64}})
            else:
                content.append({"type": "image", "source": {"type": "base64", "media_type": media_type, "data": b64}})
            content.append({"type": "text", "text": prompt})
        else:
            content.append({"type": "text", "text": prompt + "\n\nPAGE TEXT:\n" + focus_month(text or "", today)})
        for attempt in range(2):
            if attempt:
                # The first answer had no readable JSON (Al Medinah Brighton, Makki Manchester, Al Hashim Batley:
                # "no JSON in reply" most nights though the times are plainly on the page): ask once more,
                # reminding it to answer with the JSON only. The answer is checked exactly as before.
                self._count()
                content = content[:-1] + [{"type": "text", "text": content[-1]["text"] + RETRY_JSON}]
            # Al Hashim / Makki: the first answer used all 8000 tokens without writing any text (stop: max_tokens,
            # empty reply), so the second try gets twice the room.
            room = 16000 if attempt and getattr(msg, "stop_reason", None) == "max_tokens" else 8000
            msg = self.client.messages.create(
                model=config.CLAUDE_MODEL, max_tokens=room,
                messages=[{"role": "user", "content": content}],
            )
            reply = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
            out = parse_reply(reply)
            if not out.get(UNREADABLE):
                return out
        out["note"] = f"{out['note']} (twice; stop: {getattr(msg, 'stop_reason', None)}; reply starts {reply.strip()[:60]!r})"
        return out


RETRY_JSON = ("\n\nIMPORTANT: answer with the JSON object only, exactly in the format described above — no other "
              "text before or after it. If there are no jamaat times, still answer with that JSON (has_jamaat false).")


UNREADABLE = "_unreadable"


class AIReplyError(RuntimeError):
    """The AI's answer could not be read as JSON, even after asking again."""


def parse_reply(reply: str) -> dict:
    m = re.search(r"\{.*\}", reply, re.S)
    if not m:
        return {"has_jamaat": False, "days": {}, "note": "no JSON in reply", UNREADABLE: True}
    try:
        out = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"has_jamaat": False, "days": {}, "note": "unreadable JSON", UNREADABLE: True}
    if not isinstance(out, dict):
        return {"has_jamaat": False, "days": {}, "note": "unexpected reply", UNREADABLE: True}
    if not isinstance(out.get("days"), dict):
        out["days"] = {}
    return out


class MediaError(ValueError):
    """The file can't be sent to the AI (not really a PDF/image, or unreadable)."""


MAX_SIDE = 7900          # the API refuses images with a side over 8000 px


def sniff_media_type(data: bytes) -> str | None:
    """The real type from the file's first bytes (sites often label a WebP as .jpg etc.)."""
    head = data[:16]
    if head.startswith(b"%PDF") or b"%PDF-" in data[:1024]:
        return "application/pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def prepare_media(data: bytes, media_type: str) -> tuple[bytes, str]:
    """Fix the label from the real bytes, turn other picture formats into PNG and shrink
    oversized pictures, so one odd file doesn't make the whole AI request fail."""
    real = sniff_media_type(data)
    if real == "application/pdf":
        start = data.find(b"%PDF")
        return data[start:], real            # some servers put junk before the header
    if media_type == "application/pdf" and real is None:
        raise MediaError("timetable file is not a valid PDF")
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        if real:
            return data, real
        raise MediaError("timetable file is not a readable picture")
    if real and max(img.size) <= MAX_SIDE:
        return data, real
    if max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE))
    if img.mode not in ("RGB", "L", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue(), "image/png"


def media_type_for(url: str, ctype: str) -> str | None:
    if ctype in ("application/pdf", "image/png", "image/jpeg", "image/webp", "image/gif"):
        return ctype
    u = url.lower().split("?")[0]
    for ext, mt in ((".pdf", "application/pdf"), (".png", "image/png"), (".jpg", "image/jpeg"),
                    (".jpeg", "image/jpeg"), (".webp", "image/webp")):
        if u.endswith(ext):
            return mt
    return None
