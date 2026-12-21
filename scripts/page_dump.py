"""Save the readable text (plain and browser-rendered) of the URLs in scripts/dump_urls.txt to exports/pages/."""
import os, re
from collector import fetch
from collector.extract import page_text

os.makedirs("exports/pages", exist_ok=True)
for url in [u.strip() for u in open("scripts/dump_urls.txt") if u.strip()]:
    name = re.sub(r"[^a-z0-9]+", "_", url.lower())[:80]
    out = [f"URL: {url}"]
    if re.search(r"\.pdf(\?|$)", url, re.I):
        from collector.recipes import pdf_tables
        try:
            tables, text = pdf_tables(fetch.get(url)[0])
            out += ["\n===== pdf text =====", text[:20000], "\n===== pdf tables ====="]
            for i, t in enumerate(tables):
                out.append(f"--- table {i} ---")
                out += [" | ".join(f"{j}:{c}" for j, c in enumerate(r) if c) for r in t[:45]]
        except Exception as e:
            out.append(f"\n===== pdf: failed — {e} =====")
        open(f"exports/pages/{name}.txt", "w").write("\n".join(out))
        print(url, "saved")
        continue
    for label, fn in (("plain", lambda: fetch.get(url)[0]), ("rendered", lambda: fetch.render(url))):
        try:
            html = fn()
            text, _ = page_text(html, url)
            hrefs = sorted(set(re.findall(r'href=["\']([^"\'#]+)', html.decode("utf-8", "ignore"))))
            if "my-masjid.com" in url and label == "rendered":      # the raw list: offsets like "+10 min" matter
                from collector.recipes import soup_of
                box = soup_of(html).select_one("#salah")
                out += ["\n--- raw #salah ---", re.sub(r"<!--.*?-->|\s_ng\S+", "", str(box))[:12000]]
            out += [f"\n===== {label} =====", text[:20000], "\n--- links ---", "\n".join(hrefs[:300])]
        except Exception as e:
            out.append(f"\n===== {label}: failed — {e} =====")
    open(f"exports/pages/{name}.txt", "w").write("\n".join(out))
    print(url, "saved")
