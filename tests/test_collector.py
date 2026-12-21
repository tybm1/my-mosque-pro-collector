"""Run with:  python -m pytest -q"""
from datetime import date

from collector.extract import fingerprint_text, has_times, page_text, parse_reply
from collector.run import drop_empty_days, expand_pattern
from collector.suncalc import sun_times
from collector.validate import check_day, check_timetable, to_minutes

LONDON = (51.5185, -0.0659)        # East London Mosque
GLASGOW = (55.8519, -4.2490)


def test_sun_times_london_october():
    s = sun_times(date(2026, 10, 16), *LONDON)
    assert 7 * 60 + 20 <= s["sunrise"] <= 7 * 60 + 30          # ~07:26 BST
    assert 18 * 60 <= s["sunset"] <= 18 * 60 + 10              # ~18:04 BST
    s = sun_times(date(2026, 12, 21), *LONDON)
    assert 15 * 60 + 50 <= s["sunset"] <= 15 * 60 + 58         # ~15:53 GMT


def test_twelve_hour_times_fixed():
    assert to_minutes("1:30", "dhuhr") == 13 * 60 + 30
    assert to_minutes("12:45", "dhuhr") == 12 * 60 + 45
    assert to_minutes("7.45", "isha") == 19 * 60 + 45
    assert to_minutes("6:15", "fajr") == 6 * 60 + 15
    assert to_minutes("25:00", "fajr") is None


def test_real_finsbury_park_day_passes():
    row = {"fajr": "06:15", "dhuhr": "13:30", "asr": "16:00", "maghrib": "18:15", "isha": "19:45"}
    ok, why = check_day(date(2026, 10, 16), row, 51.5642, -0.1067)
    assert why is None and ok["isha"] == "19:45"


def test_start_times_column_rejected():
    # Someone read Asr start (Shafi) for Maghrib etc. — out of order / wrong for sunset.
    bad = {"fajr": "05:35", "dhuhr": "12:47", "asr": "18:05", "maghrib": "15:30", "isha": "19:49"}
    ok, why = check_day(date(2026, 10, 16), bad, *LONDON)
    assert ok is None


def test_maghrib_far_from_sunset_rejected():
    row = {"fajr": "06:15", "dhuhr": "13:30", "asr": "16:00", "maghrib": "19:30", "isha": "20:45"}
    ok, why = check_day(date(2026, 10, 16), row, *LONDON)
    assert ok is None and "Maghrib" in why


def test_glasgow_summer_late_isha_ok():
    row = {"fajr": "03:00", "dhuhr": "13:30", "asr": "18:00", "maghrib": "22:10", "isha": "23:30"}
    ok, why = check_day(date(2026, 6, 20), row, *GLASGOW)
    assert why is None, why


def test_whole_timetable_rejected_when_mostly_wrong():
    days = {f"2026-10-{d}": {"fajr": "05:35", "dhuhr": "12:47", "asr": "15:30", "maghrib": "12:00", "isha": "19:49"}
            for d in range(16, 26)}
    clean, problems, accepted = check_timetable(days, *LONDON, today=date(2026, 10, 16))
    assert not accepted and clean == {}


def test_reader_prompt_ignores_tomorrow_notices():
    # Morden MICC widget: today's row + "tomorrow 19:15" under Isha → the AI made a one-time row for
    # tomorrow and the page failed the 70% check (1 good day of 2).
    from collector.extract import PROMPT
    assert "tomorrow Isha 19:15" in PROMPT and "give no row for that date" in PROMPT


def test_old_and_far_future_days_ignored():
    good = {"fajr": "06:15", "dhuhr": "13:30", "asr": "16:00", "maghrib": "18:10", "isha": "19:45"}
    days = {"2026-01-05": good, "2026-10-16": good, "2027-06-01": good}
    clean, _, accepted = check_timetable(days, *LONDON, today=date(2026, 10, 16))
    assert accepted and list(clean) == ["2026-10-16"]


def test_jumuah_only_kept_on_fridays():
    row = {"fajr": "06:15", "dhuhr": "13:30", "asr": "16:00", "maghrib": "18:10", "isha": "19:45", "jumuah": "13:15"}
    fri, _ = check_day(date(2026, 10, 16), row, *LONDON)
    sat, _ = check_day(date(2026, 10, 17), {**row, "maghrib": "18:08"}, *LONDON)
    assert fri["jumuah"] == "13:15" and sat["jumuah"] is None


def test_page_text_keeps_table_rows_and_finds_pdf():
    html = b"""<html><body><script>var x=1</script>
      <table><tr><th>Date</th><th>Fajr</th><th>Iqamah</th></tr><tr><td>16</td><td>05:35</td><td>06:15</td></tr></table>
      <a href="/files/Oct-2026-Timetable.pdf">Download prayer timetable</a>
      <a href="/about.pdf">About us</a></body></html>"""
    text, links = page_text(html, "https://example.org/prayer")
    assert "16 | 05:35 | 06:15" in text and "var x" not in text
    assert links == ["https://example.org/files/Oct-2026-Timetable.pdf"]


def test_page_text_reads_inside_aspnet_page_form():
    # ASP.NET pages wrap everything in one <form>; a small contact form is still dropped
    html = b"""<html><body><form id="form1" action="./Timetable.aspx">
      <input type="hidden" name="__VIEWSTATE" value="x"/>
      <h2>Prayer Timetable</h2><a href="doc/DawatulIslam_Dec_2026.pdf">December</a></form></body></html>"""
    text, links = page_text(html, "http://dawatulig.org.uk/Timetable.aspx")
    assert "Prayer Timetable" in text
    assert links == ["http://dawatulig.org.uk/doc/DawatulIslam_Dec_2026.pdf"]
    html2 = b"""<html><body><h1>Our mosque</h1><p>Welcome to the mosque, open daily for all five prayers.</p>
      <form><label>Your email</label><input name="e"/></form></body></html>"""
    assert "Your email" not in page_text(html2, "https://m.org/")[0]


def test_fingerprint_ignores_live_clock():
    assert fingerprint_text("Now 13:20:05 Fajr 06:15") == fingerprint_text("Now 13:20:41 Fajr 06:15")
    assert fingerprint_text("Fajr 06:15") != fingerprint_text("Fajr 06:30")


def test_has_times():
    assert has_times("Fajr 06:15 Dhuhr 13:30 Asr 16:00 Maghrib 18:15 Isha 19:45")
    assert not has_times("Welcome to our mosque")


def test_parse_reply_tolerates_prose():
    out = parse_reply('Here you go:\n{"has_jamaat": true, "days": {"2026-10-16": {"fajr": "06:15"}}}\nThanks')
    assert out["has_jamaat"] and out["days"]["2026-10-16"]["fajr"] == "06:15"
    assert parse_reply("no json")["days"] == {}


def test_monthly_pattern():
    urls = expand_pattern("https://x.org/uploads/{YYYY}/{MM}/Timetable-{MONTH}-{YYYY}.pdf", date(2026, 12, 3))
    assert urls == ["https://x.org/uploads/2026/12/Timetable-December-2026.pdf",
                    "https://x.org/uploads/2027/01/Timetable-January-2027.pdf"]


def test_relearn_miss_keeps_working_recipe_then_gives_up():
    from collector.learn import keep_working_recipe
    old = {"kind": "fields", "fields": {"fajr": {"sel": "x"}}}
    none = {"kind": "none"}
    r, st, _ = keep_working_recipe(old, none, "no times on page")
    assert st == "broken" and r["kind"] == "fields" and r["relearn_misses"] == 1
    r, st, _ = keep_working_recipe(r, none, "no times on page")
    assert st == "broken" and r["relearn_misses"] == 2
    r, st, _ = keep_working_recipe(r, none, "no times on page")
    assert st == "none" and r == none
    # a site that never had a recipe is marked 'none' straight away; a new recipe always wins
    assert keep_working_recipe({"kind": "none"}, none, "")[1] == "none"
    assert keep_working_recipe(None, none, "")[1] == "none"
    new = {"kind": "table", "table": {}}
    assert keep_working_recipe(old, new, "ok") == (new, "ok", "ok")


def test_relearn_miss_more_patient_in_first_week_of_month():
    from collector.learn import keep_working_recipe
    old = {"kind": "fields", "fields": {"fajr": {"sel": "x"}}}
    none = {"kind": "none"}
    r = old
    for n in range(1, 14):
        r, st, _ = keep_working_recipe(r, none, "no times on page", today=date(2026, 11, n))
        assert st == "broken" and r["relearn_misses"] == n and r["kind"] == "fields"
        # extra learning batches on the same day don't count again
        r, st, _ = keep_working_recipe(r, none, "no times on page", today=date(2026, 11, n))
        assert st == "broken" and r["relearn_misses"] == n
    r, st, _ = keep_working_recipe(r, none, "no times on page", today=date(2026, 11, 14))
    assert st == "none"
    # later in the month the usual limit applies
    r, st, _ = keep_working_recipe({**old, "relearn_misses": 2}, none, "x", today=date(2026, 11, 15))
    assert st == "none"


def test_relearn_miss_retried_when_source_gave_times_recently():
    from datetime import datetime, timedelta, timezone
    from collector.learn import keep_working_recipe, worked_recently
    none = {"kind": "none"}
    r, st, _ = keep_working_recipe(none, none, "no times on page", recent=True)
    assert st == "broken" and r["kind"] == "none" and r["relearn_misses"] == 1
    r, st, _ = keep_working_recipe(r, none, "", recent=True)
    r, st, _ = keep_working_recipe(r, none, "", recent=True)
    assert st == "none"
    now = datetime.now(timezone.utc)
    assert worked_recently({"last_changed": (now - timedelta(days=1)).isoformat()})
    assert not worked_recently({"last_changed": (now - timedelta(days=30)).isoformat()})
    assert not worked_recently({"last_changed": None})


def test_jumuah_only_friday_does_not_sink_todays_page_read():
    # Bournemouth / Chatham Hill style: today's times plus a "next Friday" box with only Jumu'ah.
    days = {"2026-10-24": {"fajr": "6:45", "dhuhr": "1:20", "asr": "4:45", "maghrib": "5:59", "isha": "8:15"},
            "2026-10-30": {"fajr": None, "dhuhr": None, "asr": None, "maghrib": None, "isha": None, "jumuah": "1:30"}}
    _, _, accepted = check_timetable(days, 50.74266, -1.87662, date(2026, 10, 24))
    assert not accepted                      # the safety check itself is unchanged
    clean, problems, accepted = check_timetable(drop_empty_days(days), 50.74266, -1.87662, date(2026, 10, 24))
    assert accepted and list(clean) == ["2026-10-24"] and not problems
    # A day with even one time is still counted (and still fails if it is wrong).
    assert "2026-10-25" in drop_empty_days({"2026-10-25": {"isha": "8:00"}})
    assert drop_empty_days({"2026-10-30": {"fajr": "--", "isha": "", "jumuah": "1:30"}}) == {}


def test_jumuah_from_timetable_cell():
    from collector.profile import jumuah_from_cell
    slot = lambda t: jumuah_from_cell(t)["slots"][0]["jamaat"]
    assert slot("13:15") == "13:15"
    assert slot("1:00 PM") == "13:00" and slot("1:30pm") == "13:30" and slot("1:00") == "13:00"
    assert slot("Time: 12:30 PM") == "12:30" and slot("12:00pm (Brothers only)") == "12:00"
    # ambiguous cells are not used: two times could be khutbah + jamaat or two Jumu'ahs
    assert jumuah_from_cell("12:30, 13:15") is None
    assert jumuah_from_cell("Bayaan 12:40, Azaan 13:00, Khutbah 13:10") is None
    assert jumuah_from_cell("1st 1:30 -  2nd 2:10") is None
    assert jumuah_from_cell("Iqamah: 1:30 PM & 2:30 PM") is None
    assert jumuah_from_cell("") is None and jumuah_from_cell(None) is None
    assert jumuah_from_cell("09:30") is None and jumuah_from_cell("16:45") is None
    # Mawaqit lists separate Jumu'ahs
    j = jumuah_from_cell("12:45, 01:30", separate_slots=True)
    assert [s["jamaat"] for s in j["slots"]] == ["12:45", "13:30"] and j["slots"][0]["name"] == "1st Jumu'ah"
    assert jumuah_from_cell("12:30, 17:00", separate_slots=True) is None


def test_ambiguous_friday_cell_is_read_from_the_timetable_file(monkeypatch):
    """Friday cell '12:30, 13:30' from a timetable PDF/picture: the file is read once by the AI (labels say which
    is khutbah and which is jamaat); a file showing no Jumu'ah is not read again; pages are left alone."""
    from datetime import date
    import collector.profile as P
    friday = "https://x.org/uploads/2026/11/November-2026.pdf"
    rows = [{"mosque_id": 1, "day": "2026-11-20", "jumuah": "12:30, 13:30", "source_id": 9, "source_url": friday},
            {"mosque_id": 2, "day": "2026-11-20", "jumuah": "12:30, 13:30", "source_id": 8, "source_url": friday.replace("x.org", "y.org")},
            {"mosque_id": 3, "day": "2026-11-20", "jumuah": "12:15, 13:15", "source_id": 7, "source_url": "https://z.org/"}]
    mosques = {1: {"id": 1, "name": "A", "jumuah": None, "jumuah_hash": None, "profile_at": "x"},
               2: {"id": 2, "name": "B", "jumuah": None, "jumuah_hash": None, "profile_at": "x"},
               3: {"id": 3, "name": "C", "jumuah": None, "jumuah_hash": None, "profile_at": "x"}}

    class FakeStore:
        def _req(self, method, path, headers=None, json=None):
            if method == "GET" and path.startswith("jamaat_times"):
                return rows
            if method == "GET" and path.startswith("mosques"):
                return [dict(m) for m in mosques.values()]
            if method == "GET":
                return []
            mosques[int(path.split("eq.")[1])].update(json)
    reads = []

    def fake_poster(m, url, reader, today, why=None):
        reads.append(url)
        if "x.org" in url:
            return {"slots": [{"name": "1st Jumu'ah", "khutbah": None, "jamaat": "12:30"},
                              {"name": "2nd Jumu'ah", "khutbah": None, "jamaat": "13:30"}]}
        why.append('AI: {"slots": []}')
        return None
    monkeypatch.setattr(P, "read_poster", fake_poster)
    log = P.fill_from_timetables(FakeStore(), date(2026, 11, 19), reader=object())
    assert [s["jamaat"] for s in mosques[1]["jumuah"]["slots"]] == ["12:30", "13:30"]
    assert mosques[1]["jumuah_hash"] == P.TIMETABLE_FILE and len(log) == 1
    assert mosques[2]["jumuah"] is None and mosques[2]["jumuah_hash"].startswith(P.TRIED)
    assert mosques[3]["jumuah"] is None and len(reads) == 2          # a web page cell is not sent to the AI
    P.fill_from_timetables(FakeStore(), date(2026, 11, 19), reader=object())
    assert len(reads) == 2                                            # each file is read only once
    assert P.fill_from_timetables(FakeStore(), date(2026, 11, 19)) == []   # no AI reader: unchanged behaviour


def test_file_named_after_a_month_is_a_timetable_candidate():
    """usmanimosque.com/namaz-timetable/ links only uploads/2026/11/November.pdf (no 'timetable' in link or name)."""
    html = (b'<html><body><h1>Namaz Timetable</h1><a href="/wp-content/uploads/2026/11/November.pdf"></a>'
            b'<a href="/wp-content/uploads/2026/11/Timetable.pdf">Timetable</a>'
            b'<a href="/wp-content/uploads/2026/11/11-Nov-2026.jpg">x</a>'
            b'<a href="/wp-content/uploads/2026/11/logo.png">logo</a><a href="/wp-content/uploads/menu.pdf">Menu</a></body></html>')
    _, links = page_text(html, "https://usmanimosque.com/namaz-timetable/")
    assert links == ["https://usmanimosque.com/wp-content/uploads/2026/11/Timetable.pdf",
                     "https://usmanimosque.com/wp-content/uploads/2026/11/November.pdf",
                     "https://usmanimosque.com/wp-content/uploads/2026/11/11-Nov-2026.jpg"]


def test_year_long_timetable_is_cut_to_this_month():
    from datetime import date
    from collector.extract import focus_month
    months = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
              "October", "November", "December"]
    tabs = "\n".join(months) + "\n"
    body = "".join(f"{m}\nDay | Fajr | Zuhr\n" + "".join(f"{d} | 06:{d:02d} AM | 07:00 AM | 12:10 PM | 01:00 PM | 02:15 PM | 02:45 PM\n" for d in range(1, 31))
                   for m in months)
    text = "Prayer Timetable – Test Masjid\n" + tabs + body
    out = focus_month(text, date(2026, 11, 5))
    assert "November\nDay" in out and "October\nDay" not in out and "December\nDay" not in out
    assert "Test Masjid" in out
    late = focus_month(text, date(2026, 11, 26))
    assert "November\nDay" in late and "December\nDay" in late
    assert focus_month("short page Fajr 05:00", date(2026, 11, 5)) == "short page Fajr 05:00"
    no_heads = "x" * 20000
    assert focus_month(no_heads, date(2026, 11, 5)) == no_heads


def test_prayer_screen_with_hours_and_minutes_in_separate_boxes():
    from collector.extract import page_text, has_times
    boxes = "".join(f"<div>{p}</div><div>{h}</div><div>{m}</div><div>Iqamah</div><div>{ih}</div><div>{im}</div>"
                    for p, h, m, ih, im in [("Fajr", 5, 22, 5, 45), ("Dhuhr", 11, 44, 12, 15), ("Asr", 13, 52, 14, 15),
                                            ("Maghrib", 16, 20, 16, 25), ("Isha", 17, 51, 19, 30)])
    html = ("<html><body><div>is in</div><div>01</div><div>Hours</div>" + boxes + "</body></html>").encode()
    text, _ = page_text(html, "https://masjidbox.com/prayer-times/x")
    assert "Fajr\n5:22\nIqamah\n5:45" in text and "Isha\n17:51\nIqamah\n19:30" in text and has_times(text)
    assert "01\nHours" in text
    # a page with one stray pair of numbers is left alone
    assert page_text(b"<html><body><div>Room</div><div>5</div><div>22</div></body></html>", "https://m.org/")[0] == "Room\n5\n22"


def test_prayer_screen_with_colon_and_am_pm_in_separate_boxes():
    """MasjidBox (Nov 2026) prints '7', ':', '00', 'AM' in four boxes — 71 mosques read 'no times' for a day."""
    from collector.extract import page_text, has_times
    rows = [("Fajr", 7, "00", "AM"), ("Dhuhr", 1, "00", "PM"), ("Asr", 2, "45", "PM"), ("Maghrib", 4, "04", "PM"),
            ("Isha", 7, "30", "PM"), ("Jumuah\n1", 12, "00", "PM")]
    html = ("<html><body><div>The Iqamah of</div><div>Maghrib</div><div>is in</div><div>01</div><div>Hours</div>"
            + "".join(f"<div>{p}</div><div>{h}</div><div>:</div><div>{m}</div><div>{ap}</div>" for p, h, m, ap in rows)
            + "</body></html>").encode()
    text, _ = page_text(html, "https://masjidbox.com/prayer-times/x")
    assert "Fajr\n7:00 AM" in text and "Asr\n2:45 PM" in text and "Isha\n7:30 PM" in text and has_times(text)
    assert "01\nHours" in text and "Jumuah\n1\n12:00 PM" in text
    # 24-hour screens with the colon box, no AM/PM
    html = "".join(f"<div>{p}</div><div>{h}</div><div>:</div><div>{m}</div>" for p, h, m in
                   [("Fajr", 5, 35), ("Dhuhr", 11, 48), ("Asr", 13, 39), ("Maghrib", 16, "00"), ("Isha", 17, 54)])
    text, _ = page_text(f"<html><body>{html}</body></html>".encode(), "https://masjidbox.com/prayer-times/y")
    assert "Asr\n13:39\nMaghrib\n16:00" in text


def test_jumuah_minutes_accepts_am_pm_suffix():
    from collector.profile import clean_jumuah, jumuah_minutes
    assert jumuah_minutes("13:15") == 13 * 60 + 15
    assert jumuah_minutes("13:15pm") == 13 * 60 + 15          # 'Starts at 13:15pm' (Muslim Welfare House)
    assert jumuah_minutes("1:15 pm") == 13 * 60 + 15
    assert jumuah_minutes("1.30 p.m.") == 13 * 60 + 30
    assert jumuah_minutes("12:30PM") == 12 * 60 + 30
    assert jumuah_minutes("11:45 am") == 11 * 60 + 45
    assert jumuah_minutes("1:15 am") is None
    assert jumuah_minutes("6:30") is None                      # 18:30 is no Jumu'ah time
    j = clean_jumuah({"slots": [{"name": "Friday Khutbah", "khutbah": "13:15pm", "jamaat": None}]})
    assert j["slots"][0]["khutbah"] == "13:15"


def test_prepare_media_fixes_wrong_labels_and_huge_pictures():
    import io
    import pytest
    from PIL import Image
    from collector.extract import MediaError, prepare_media, sniff_media_type

    def pic(fmt, size=(40, 30)):
        b = io.BytesIO()
        Image.new("RGB", size, "white").save(b, fmt)
        return b.getvalue()

    webp = pic("WEBP")
    assert sniff_media_type(webp) == "image/webp"
    assert prepare_media(webp, "image/jpeg") == (webp, "image/webp")       # site labelled a WebP as .jpg
    png = pic("PNG")
    assert prepare_media(png, "image/webp")[1] == "image/png"
    data, mt = prepare_media(pic("PNG", (9000, 100)), "image/png")           # over the API's 8000 px limit
    assert mt == "image/png" and max(Image.open(io.BytesIO(data)).size) <= 8000
    bmp = pic("BMP")
    data, mt = prepare_media(bmp, "image/jpeg")                              # other formats become PNG
    assert mt == "image/png" and sniff_media_type(data) == "image/png"
    assert prepare_media(b"\n\n%PDF-1.4 rest", "application/pdf") == (b"%PDF-1.4 rest", "application/pdf")
    with pytest.raises(MediaError):
        prepare_media(b"<html>not found</html>", "application/pdf")
    with pytest.raises(MediaError):
        prepare_media(b"<html>not found</html>", "image/jpeg")


def test_ask_retries_cut_off_answer_then_raises():
    import threading
    import pytest
    from types import SimpleNamespace
    from collector.extract import AIReplyError, Reader

    def fake_reader(replies):
        r = Reader.__new__(Reader)
        r.calls, r.max_calls, r._lock, r.sizes = 0, 10, threading.Lock(), []

        def create(**kw):
            r.sizes.append(kw["max_tokens"])
            text = replies.pop(0)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn")
        r.client = SimpleNamespace(messages=SimpleNamespace(create=create))
        return r

    r = fake_reader(['{"jumuah": {"slots": [{"name": "1st", "jam', '{"jumuah": null, "sisters": "yes"}'])
    assert r.ask("q", max_tokens=800) == {"jumuah": None, "sisters": "yes", "days": {}}
    assert r.sizes == [800, 4000] and r.calls == 2
    r = fake_reader(["sorry", "still no json"])
    with pytest.raises(AIReplyError):            # never saved as "nothing found"
        r.ask("q", max_tokens=800)


def test_page_text_adds_address_from_map_link_and_footer_without_changing_hash():
    # slmcel.org.uk ("SLMCEL Masjid Darul Ilm") shows its address only in a map link and the footer;
    # without it the reader refused the page as not clearly the Sri Lankan Muslim Centre.
    body = ("<html><body><h1>SLMCEL Masjid Darul Ilm</h1><p>Fajr 05:21</p>"
            "<a href='https://maps.google.com/?q=16-18%20Pilgrims%20Way%2C%20East%20Ham%2C%20London%20E6%201HW'>Visit</a>"
            "<a href='https://www.google.com/maps/@51.5,0.05,15z'>map</a>"
            "<footer><p>Contact us</p><p>16-18 Pilgrims Way, London E6 1HW</p></footer></body></html>")
    text, _ = page_text(body.encode(), "https://www.slmcel.org.uk/")
    assert "[Address shown on this site: 16-18 Pilgrims Way, East Ham, London E6 1HW]" in text
    assert "[Address shown on this site: 16-18 Pilgrims Way, London E6 1HW]" in text
    assert "Contact us" not in text                       # footer itself still left out
    no_addr = body.replace("maps.google.com", "example.org").replace("E6 1HW</p></footer>", "</p></footer>")
    t2, _ = page_text(no_addr.encode(), "https://www.slmcel.org.uk/")
    assert "Address shown" not in t2
    assert fingerprint_text(text) == fingerprint_text(text.split("\n[Address")[0])


def test_ai_prompt_says_a_time_printed_once_covers_the_days_it_spans():
    # Central Mosque Rochdale's Hijri-month PDF prints Fajr/Zuhr/Asr iqamah once a week in merged cells;
    # the AI returned Isha only for the days between, so every such day failed "fewer than two times".
    from collector.extract import PROMPT
    text = PROMPT.format(name="M", where="W", today="2026-11-18")
    assert "merged cell" in text and "next printed time" in text
    assert "applies to those dates only" in text          # a Fridays-only box is not spread over the week


def test_poster_reply_cut_off_is_asked_again_with_more_room(monkeypatch):
    """read_poster used max_tokens=500: answers came back empty or cut off, so no poster ever gave Jumu'ah."""
    from datetime import date
    import collector.profile as P
    import collector.extract as E
    monkeypatch.setattr(P.fetch, "get", lambda url: (b"%PDF-1.4 x", "application/pdf", url))
    monkeypatch.setattr(E, "prepare_media", lambda data, mt: (data, mt))
    calls = []

    class Msg:
        def __init__(self, t):
            self.content = [type("B", (), {"type": "text", "text": t})()]

    class Client:
        class messages:
            @staticmethod
            def create(model, max_tokens, messages):
                calls.append(max_tokens)
                return Msg('{"slots": [{"name": "1st Jum' if len(calls) == 1 else
                           '{"slots": [{"name": "1st Jumu\'ah", "khutbah": null, "jamaat": "12:45"},'
                           ' {"name": "2nd Jumu\'ah", "khutbah": null, "jamaat": "13:10"}], "note": null}')

    class R:
        client = Client()
        def _count(self):
            pass
    why = []
    j = P.read_poster({"name": "Test"}, "https://x.org/Nov-Timetable.pdf", R(), date(2026, 11, 19), why)
    assert [s["jamaat"] for s in j["slots"]] == ["12:45", "13:10"]
    assert calls[0] >= 2000 and calls[1] > calls[0]


def test_fiveprayers_screen_is_followed():
    # Southport Mosque's homepage links its FivePrayers screen (iqama + Jumu'ah 12:45)
    from collector.learn import screen_host
    assert screen_host("http://fiveprayers.org/display/index.php?id=mohammad")
    assert not screen_host("https://fiveprayersonline.example.com/")


def test_weekly_jumuah_refresh_does_not_lock_in_old_times(monkeypatch):
    """Swindon Shah Jalal: page changed to winter times, the weekly read found nothing, the new page hash was
    saved anyway, so the summer times stayed unchecked for weeks. Now: hash not saved, full website read queued."""
    from datetime import date
    import collector.profile as P
    page = b"<html><body><p>Jumu'ah times have changed. 1st Jumu'ah 12:30PM &amp; 2nd Jumu'ah 1:30.</p></body></html>"
    monkeypatch.setattr(P.fetch, "get", lambda url: (page, "text/html", url))

    class R:
        def ask(self, prompt, max_tokens=400):
            return {"slots": []}
    m = {"name": "M", "jumuah_hash": "oldhash", "profile_at": "2026-11-03",
         "jumuah": {"slots": [{"name": "1st Jumu'ah", "khutbah": "13:30", "jamaat": None}],
                    "url": "https://x.org", "at": "2026-10-01"}}
    f = P.refresh_jumuah(m, R(), date(2026, 11, 27))
    assert "jumuah_hash" not in f and "jumuah" not in f
    assert f["profile_checked_at"] is None and f["profile_hash"] is None


def test_describe_answer_names_holding_pages():
    from collector import fetch
    body = b"<html><head><title>Robot Challenge\n Screen</title></head><body>wait</body></html>"
    note = fetch.describe_answer(202, body, {"Server": "nginx"})
    assert note == "HTTP 202, 1 KB, server nginx, title 'Robot Challenge Screen'"
    fetch.answered["https://x.example/"] = note
    assert fetch.answer_note("https://x.example/") == " [site sent: " + note + "]"
    assert fetch.answer_note("https://never.example/") == ""


def test_http_401_is_an_ordinary_error_not_a_block(monkeypatch):
    """A burst of 401s from many unrelated sites (22 Nov, 1 Dec) must not hide them for a week."""
    import pytest
    from collector import fetch

    class R:
        def __init__(self, code):
            self.status_code, self.url = code, "https://m.org/"

    monkeypatch.setattr(fetch, "allowed", lambda url: True)
    monkeypatch.setattr(fetch, "_wait_turn", lambda url: None)
    monkeypatch.setattr(fetch._session, "get", lambda *a, **k: R(401))
    with pytest.raises(fetch.FetchError):
        fetch.get("https://m.org/")
    monkeypatch.setattr(fetch._session, "get", lambda *a, **k: R(403))
    with pytest.raises(fetch.Blocked):
        fetch.get("https://m.org/")


def test_limit_zero_reads_nothing(monkeypatch, capsys):
    # "--limit 0" (profile_limit=0 / learn_limit=0 on a dispatched run) must mean none:
    # as a database row range "0--1" it returned every due row.
    import sys
    from collector import learn, profile

    assert learn.due(None, 0) == []           # never touches the database
    monkeypatch.setattr(sys, "argv", ["profile", "--limit", "0"])
    profile.main()                            # returns before connecting to the database
    assert "nothing read" in capsys.readouterr().out


def test_jumuah_page_gone_uses_timetable_friday_and_queues_reread(monkeypatch):
    # Leeds Grand's /services/friday-prayer went 404; Harrogate's website went down while its Mawaqit timetable
    # still gives Friday 12:45. Neither should stay "unchecked" forever.
    from datetime import date
    from collector import fetch, profile
    def boom(url):
        raise fetch.FetchError("HTTP 404")
    monkeypatch.setattr(fetch, "get", boom)
    m = {"name": "X", "jumuah": {"url": "https://x.org/friday", "slots": [{"name": "Jumu'ah", "jamaat": "13:00"}]},
         "jumuah_hash": "abc"}
    f = profile.refresh_jumuah(m, None, date(2026, 12, 3))
    assert f["profile_checked_at"] is None and "jumuah" not in f and "jumuah_checked_at" not in f
    f = profile.refresh_jumuah(m, None, date(2026, 12, 3), friday=("12:45", True, "https://mawaqit.net/en/x"))
    assert f["jumuah"]["slots"][0]["jamaat"] == "12:45" and f["jumuah_hash"] == profile.TIMETABLE
    assert f["jumuah"]["src"] == "mawaqit.net" and f["profile_checked_at"] is None
    # an ambiguous Friday cell is not used
    f = profile.refresh_jumuah(m, None, date(2026, 12, 3), friday=("12:30, 13:15", False, "https://x.org/t"))
    assert "jumuah" not in f
    # a refusal is never worked around
    def refuse(url):
        raise fetch.Blocked("site refused access (HTTP 403)")
    monkeypatch.setattr(fetch, "get", refuse)
    import pytest
    with pytest.raises(fetch.Blocked):
        profile.refresh_jumuah(m, None, date(2026, 12, 3), friday=("12:45", True, "u"))


def test_daily_read_asks_again_when_reply_has_no_json():
    # Al Medinah Brighton / Makki Manchester: "no JSON in reply" most nights though the times are on the page.
    import threading
    from datetime import date
    from types import SimpleNamespace
    from collector.extract import Reader, UNREADABLE

    def fake_reader(replies):
        r = Reader.__new__(Reader)
        r.calls, r.max_calls, r._lock, r.prompts, r.sizes = 0, 10, threading.Lock(), [], []

        def create(**kw):
            r.prompts.append(kw["messages"][0]["content"][-1]["text"])
            r.sizes.append(kw["max_tokens"])
            text = replies.pop(0)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                                   stop_reason="max_tokens" if text == "" else "end_turn")
        r.client = SimpleNamespace(messages=SimpleNamespace(create=create))
        return r

    m = {"name": "Al Medinah", "town": "Brighton"}
    r = fake_reader(["Here are the times I found.", '{"has_jamaat": true, "days": {"2026-12-03": {"fajr": "06:30"}}}'])
    out = r.read(m, date(2026, 12, 3), text="Fajr 6:03am 6:30am")
    assert out["has_jamaat"] and r.calls == 2 and "JSON object only" in r.prompts[1]
    r = fake_reader(["no", "still no"])
    out = r.read(m, date(2026, 12, 3), text="x")
    assert r.sizes == [8000, 8000]
    assert out[UNREADABLE] and "still no" in out["note"] and r.calls == 2
    r = fake_reader(['{"has_jamaat": false, "days": {}}'])
    assert r.read(m, date(2026, 12, 3), text="x")["has_jamaat"] is False and r.calls == 1
    r = fake_reader(["", '{"has_jamaat": false, "days": {}}'])      # ran out of room: more room next time
    r.read(m, date(2026, 12, 3), text="x")
    assert r.sizes == [8000, 16000]


def test_relearn_placeholder_keeps_counting_after_times_stop():
    # a monthly-file site whose recipe was lost keeps being looked at daily until the new month's file appears
    from collector.learn import keep_working_recipe
    none = {"kind": "none"}
    r, st, _ = keep_working_recipe({"kind": "none", "relearn_misses": 1, "relearn_day": "2026-12-03"}, none, "x",
                                   recent=False, today=date(2026, 12, 4))
    assert st == "broken" and r["relearn_misses"] == 2


def test_profile_asks_again_when_no_jumuah_stored_but_page_shows_one(monkeypatch):
    """Mitcham 439: homepage "Jumma Salah: / First Salah: 12:15 PM" but one empty answer on 2 Dec plus an
    unchanged page hash kept Jumu'ah empty for good."""
    import hashlib, re
    from datetime import date
    import collector.profile as P
    text = "[page /]\nWelcome\nJumma Salah:\nFirst Salah: 12:15 PM\nSecond Salah: 1:00 PM"
    monkeypatch.setattr(P, "site_pages", lambda *a, **k: ([("https://m.org/", text)], text, []))
    h = hashlib.sha256((re.sub(r"\b\d{1,2}:\d{2}:\d{2}\b", "", text)).encode()).hexdigest()
    asked = []

    class R:
        def ask(self, prompt, max_tokens=400):
            asked.append(prompt)
            return {"jumuah": {"slots": [{"name": "1st Jumu'ah", "jamaat": "12:15"}]}}
    m = {"name": "Mitcham", "jumuah": None}
    f = P.read_profile(m, "https://m.org/", R(), h, date(2026, 12, 7))
    assert asked and f["jumuah"]["slots"][0]["jamaat"] == "12:15"
    # a Jumu'ah already stored, or a page with no Jumu'ah time: same hash still means no AI call
    asked.clear()
    assert P.read_profile({"name": "M", "jumuah": {"slots": []}}, "https://m.org/", R(), h, date(2026, 12, 7)).keys() == {"profile_checked_at"}
    t2 = "Give £5 every Friday with Jumu'ah Pay. Fajr 6:30"
    monkeypatch.setattr(P, "site_pages", lambda *a, **k: ([("https://m.org/", t2)], t2, []))
    h2 = hashlib.sha256(t2.encode()).hexdigest()
    assert P.read_profile({"name": "M", "jumuah": None}, "https://m.org/", R(), h2, date(2026, 12, 7)).keys() == {"profile_checked_at"}
    assert not asked


def test_page_text_puts_this_months_file_first():
    # blackpool-mosque.co.uk/prayer-times lists a year of two-month PDFs oldest first; only 3 files are tried
    names = ["January February 2026", "March April 2026", "May June 2026", "July August 2026",
             "September October 2026", "November December 2026"]
    html = ("<html><body><h1>Salah Times</h1>" + "".join(
        f'<p>{n}</p><a href="/namaz-timings/{n}.pdf">Download</a>' for n in names) + "</body></html>").encode()
    from datetime import date
    _, links = page_text(html, "https://www.blackpool-mosque.co.uk/prayer-times", today=date(2026, 12, 11))
    assert links[0].endswith("November%20December%202026.pdf") or links[0].endswith("November December 2026.pdf")
    _, links = page_text(html, "https://www.blackpool-mosque.co.uk/prayer-times", today=date(2026, 6, 3))
    assert "May June 2026" in links[0]
    # nothing names this month: page order kept
    _, links = page_text(html.replace(b"November December", b"Winter"), "https://x.org/p", today=date(2026, 12, 1))
    assert "January" in links[0]


def test_ai_account_error_stops_ai_and_is_not_a_site_failure(monkeypatch):
    """12-13 Dec 2026: the API credit ran out; every call failed with 400 "credit balance is too low",
    counted as a site error, switched 17 working sites off and parked ~46. It must be the run's AI stop."""
    import threading
    import pytest
    from types import SimpleNamespace
    from collector import run
    from collector.extract import Reader, _GuardedClient

    class BadRequestError(Exception):
        pass

    calls = []

    def create(**kw):
        calls.append(1)
        raise BadRequestError("Error code: 400 - Your credit balance is too low to access the Anthropic API. "
                              "Please go to Plans & Billing to upgrade or purchase credits.")
    r = Reader.__new__(Reader)
    r.calls, r.max_calls, r._lock = 0, 10, threading.Lock()
    r.client = _GuardedClient(SimpleNamespace(messages=SimpleNamespace(create=create)), r)
    with pytest.raises(RuntimeError, match="AI call limit"):
        r.ask("q")
    with pytest.raises(RuntimeError, match="AI call limit"):     # no further calls are made this run
        r.ask("q")
    assert len(calls) == 1

    PAGE = (b"<html><body><h1>Prayer times December 2026</h1><table><tr><th>Date</th><th>Fajr</th><th>Dhuhr</th>"
            b"<th>Asr</th><th>Maghrib</th><th>Isha</th></tr><tr><td>13 Dec</td><td>06:45</td><td>12:30</td>"
            b"<td>14:00</td><td>15:52</td><td>19:00</td></tr></table></body></html>")

    class Store:
        updates = None

        def update_source(self, sid, f):
            Store.updates = f
    src = {"id": 5, "url": "https://m.org/", "recipe": {"kind": "page_ai"}, "recipe_status": "ok", "fail_count": 13,
           "last_status": "error", "last_hash": None, "enabled": True,
           "mosques": {"id": 1, "name": "M", "town": "T", "lat": 51.5, "lng": -0.1}}
    monkeypatch.setattr(run.fetch, "get", lambda url, **kw: (PAGE, "text/html", "h"))
    line = run.process(src, date(2026, 12, 13), r, Store(), run._Counter(run.Stats()))
    assert "AI call limit" in line
    assert "enabled" not in Store.updates and "fail_count" not in Store.updates


def test_other_api_errors_still_raise_unchanged():
    import threading
    import pytest
    from types import SimpleNamespace
    from collector.extract import Reader, _GuardedClient

    def create(**kw):
        raise ValueError("Error code: 400 - messages: image too large")
    r = Reader.__new__(Reader)
    r.calls, r.max_calls, r._lock = 0, 10, threading.Lock()
    r.client = _GuardedClient(SimpleNamespace(messages=SimpleNamespace(create=create)), r)
    with pytest.raises(ValueError):
        r.ask("q")
    assert r.calls == 1


def test_prompts_accept_a_site_with_another_name_at_our_street_and_postcode():
    # shrewsburymuslimcentre.org (2 Preston Street, SY2 5NY) is our "Shropshire Bangladeshi Welfare Society"
    # (Column Lodge, Preston Street, SY2 5NY), but the AI kept answering "this page is for another mosque".
    from collector.extract import PROMPT
    from collector.learn import RECIPE_PROMPT
    for p in (PROMPT, RECIPE_PROMPT):
        assert "on the same street as ours, it IS this mosque even under another name" in p
        # 20 Dec: "same street and postcode" made the AI refuse sites over a postcode/address difference
        # (Whitehaven Mosque 2 College St CA28 7BW vs ours CA28 7EG; Faiz-e-Raza Academy; Markaz Al-Rahma).
        assert "postcode may differ slightly" in p
        assert "never replaces it" in p   # a name match still counts on its own
        assert "several mosques" in p      # the multi-mosque rule is still there
    PROMPT.format(name="x", where="y", today="2026-12-19")
    RECIPE_PROMPT.format(name="x", where="y", today="2026-12-19", what="", outline="")


def test_plain_download_pdf_on_a_prayer_times_page_counts_as_the_timetable():
    # samrcentre.org/salah-times: "December 2026 / Download PDF" with a random file name was never opened
    html = (b'<html><body><h2>Salah Time Table</h2><p>December 2026</p>'
            b'<a href="/_files/ugd/fd4320_700a7cbc.pdf">Download PDF</a>'
            b'<a href="/files/x91.pdf">Safeguarding policy</a></body></html>')
    _, links = page_text(html, "https://m.org/salah-times")
    assert links == ["https://m.org/_files/ugd/fd4320_700a7cbc.pdf"]
    # the same link on any other page says nothing about prayer times
    assert page_text(html, "https://m.org/policies")[1] == []


def test_monthly_download_pdf_link_is_found_again():
    from bs4 import BeautifulSoup
    from datetime import date
    from collector.recipes import link_words, pick_file_link
    words = link_words("https://m.org/_files/ugd/fd4320_700a7cbc.pdf", "Download PDF")
    soup = BeautifulSoup('<a href="/_files/ugd/fd4320_99be01.pdf">Download PDF</a>', "html.parser")
    assert pick_file_link(soup, "https://m.org/salah-times", words, date(2027, 1, 4))[0].endswith("fd4320_99be01.pdf")


def test_profile_opens_the_salah_times_page(monkeypatch):
    # its Jumu'ah times are on /salah-times, which was never among the pages read for the profile
    from collector import fetch, profile as P
    home = b'<html><body>' + b'Welcome to our masjid and community centre. ' * 12 + \
        b'<a href="/salah-times">Salah Times</a>' + b''.join(b'<a href="/services-%d">Services</a>' % i for i in range(8)) + b'</body></html>'
    times = b'<html><body>' + b'<p>Salah Time Table December 2026</p>' * 15 + b'<p>Jummah Khutbah: 13:00</p><p>Jummah Salah: 13:30</p></body></html>'
    monkeypatch.setattr(fetch, "get", lambda u: (times if "salah-times" in u else home, "text/html", ""))
    monkeypatch.setattr(fetch, "render", lambda u: times if "salah-times" in u else home)
    _, combined, _ = P.site_pages({"name": "Samr Centre", "town": "Ilford"}, "https://m.org/")
    assert "Jummah Salah: 13:30" in combined


MYMASJID = (b'<html><body><div id="salah"><ul><li>Fajr</li><li><div>6:32</div></li><li><div>+20 min</div></li><li class="hg">6:32</li></ul>'
            b'<ul><li>Dhuhr</li><li><div>12:53</div></li><li><div> +10 min </div></li><li class="hg">12:53</li></ul>'
            b'<ul><li>Maghrib</li><li><div>16:13</div></li><li><div>+0 min</div></li><li class="hg">16:13</li></ul>'
            b'<ul><li>Isha</li><li><div>17:54</div></li><li><div>19:00</div></li><li class="hg">17:55</li></ul></div>'
            b'<p>Iqamah is +10 min after adhan</p><p>+5 min</p></body></html>')


def test_iqamah_shown_as_minutes_after_adhan_becomes_a_real_time():
    # Torbay's My-Masjid screen: the only clock times on it were start times, nearly saved as jamaat
    from collector.recipes import soup_of
    text, _ = page_text(MYMASJID, "https://time.my-masjid.com/timingscreen/x")
    assert "Fajr\n6:32\n6:52\n6:32" in text and "12:53\n13:03\n12:53" in text and "16:13\n16:13\n16:13" in text
    assert "17:54\n19:00\n17:55" in text                      # fixed iqamah times are left alone
    assert "+5 min" in text and "Iqamah is +10 min" in text    # not in a prayer row: untouched
    assert soup_of(MYMASJID).select("ul")[1].select("li")[2].get_text(strip=True) == "13:03"


def test_jumuah_printed_on_the_timetable_pdf(monkeypatch):
    # abuzahra.org: the site never says when Jumu'ah is; its December timetable PDF does
    from datetime import date
    from collector import fetch, profile as P
    today = date(2026, 12, 21)
    for t in ("www.m.org\nJUMU’AH PRAYERS: 1PM\nFajr", "Jummah Khutbah: 13:00", "First Khutbah First Salah\n12:15 PM 12:45 PM"):
        assert P.PDF_JUMUAH.search(t), t
    for t in ("21 Fri 6.11 8.24", "Jumu'ah is held here every week", "Friday 25 Dec 6:45"):
        assert not P.PDF_JUMUAH.search(t), t
    pdf = "https://m.org/files/Prayer_Times_December_2026.pdf"

    def pages(m, start, extra=None, render=None, timetable_pdfs=None):
        timetable_pdfs.append(pdf)
        return [], "", []
    monkeypatch.setattr(P, "site_pages", pages)
    monkeypatch.setattr(fetch, "get", lambda u: (b"%PDF", "application/pdf", ""))
    monkeypatch.setattr(P, "pdf_tables", lambda d: ([], "JUMU’AH PRAYERS: 1PM"))
    read = []
    monkeypatch.setattr(P, "read_poster", lambda m, u, r, t, why=None: read.append(u) or {"slots": [{"name": "Jumu'ah", "jamaat": "13:00", "khutbah": None}]})
    f = P.read_profile({"name": "M", "jumuah": None}, "https://m.org/", None, None, today)
    assert read == [pdf] and f["jumuah"]["url"] == pdf and f["jumuah"]["slots"][0]["jamaat"] == "13:00"
    # nothing about Jumu'ah in the file: no AI call
    monkeypatch.setattr(P, "pdf_tables", lambda d: ([], "1 Tue 5.53 8.02 11.57"))
    read.clear()
    assert P.read_profile({"name": "M", "jumuah": None}, "https://m.org/", None, None, today)["jumuah"] is None and not read


def test_big_timetable_pdf_is_still_read_for_jumuah(monkeypatch):
    from datetime import date
    from types import SimpleNamespace as NS
    from collector import extract, fetch, profile as P
    monkeypatch.setattr(extract, "prepare_media", lambda d, mt: (d, mt))
    reader = NS(_count=lambda: None, client=NS(messages=NS(create=lambda **k: NS(content=[
        NS(type="text", text='{"slots": [{"name": "Jumu\'ah", "khutbah": null, "jamaat": "13:00"}], "note": null}')]))))
    monkeypatch.setattr(fetch, "get", lambda u: (b"%PDF" + b"x" * 7_000_000, "application/pdf", ""))
    assert P.read_poster({"name": "M"}, "https://m.org/a.pdf", reader, date(2026, 12, 21))["slots"][0]["jamaat"] == "13:00"
    monkeypatch.setattr(fetch, "get", lambda u: (b"x" * 7_000_000, "image/png", ""))
    assert P.read_poster({"name": "M"}, "https://m.org/a.png", reader, date(2026, 12, 21)) is None


def test_jumuah_not_taken_from_another_months_pdf():
    from datetime import date
    from collector.profile import other_month_file
    d = date(2026, 12, 21)
    assert other_month_file("https://m.org/wp-content/uploads/2026/04/May-2026.pdf", d)
    for ok in ("https://m.org/uploads/2026/11/prayers-dec-2026.pdf", "https://m.org/a/November%20December%202026.pdf",
               "https://m.org/Prayer_Times_-_December_2026.pdf?v=1", "https://m.org/2026/05/timetable.pdf"):
        assert not other_month_file(ok, d), ok
