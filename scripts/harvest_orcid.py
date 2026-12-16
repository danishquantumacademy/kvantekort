#!/usr/bin/env python3
"""ORCID for the members of the research groups.

1. Reads each member's university research profile (Pure: DTU Orbit, KU, AU, SDU, AAU) with a real browser and notes the
   ORCID iD when the researcher has put it on the profile. Only an iD on the profile counts: then the researcher has made
   the link between the two, so nothing is guessed from names.
2. Reads the public works of those ORCID records since 2021 from the ORCID public API (pub.orcid.org, no login needed;
   only works the researcher has made visible to everyone are returned).

Runs in GitHub Actions (workflow "Harvest ORCID"). Output:
  data/groups/orcid/profiles.tsv   group, member, university, profile address, ORCID iD, status, date read
                                   status: orcid (iD on the profile), none (profile without iD), no-profile (no profile found)
  data/groups/orcid/works.tsv      ORCID iD, year, type, title, address (DOI or ORCID record)
AU profile addresses can contain e-mail addresses, so they are not stored.
Usage: python scripts/harvest_orcid.py [--profiles] [--works]   (both when no option is given)
"""
import asyncio, csv, datetime as dt, json, os, pathlib, re, sys, time, unicodedata, urllib.parse, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data/groups/orcid"
BASE = {"DTU": "https://orbit.dtu.dk", "KU": "https://researchprofiles.ku.dk", "AU": "https://pure.au.dk/portal",
        "SDU": "https://portal.findresearcher.sdu.dk", "AAU": "https://vbn.aau.dk"}
FROM = 2021
LIMIT = int(os.environ.get("LIMIT", "0") or 0)
ORCID_RX = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dX])")
TRANS = str.maketrans({"ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae", "å": "a", "Å": "a", "ß": "ss", "ł": "l"})


def norm(s):
    s = unicodedata.normalize("NFKD", s.translate(TRANS)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z ]", " ", s).split()


def same_person(a, b):
    a, b = norm(a), norm(b)
    if not a or not b: return False
    return a == b or (a[-1] == b[-1] and (a[0] == b[0] or a[0][0] == b[0][0] and (len(a[0]) == 1 or len(b[0]) == 1)))


def members():
    """(group key, name, university, known profile address or '') for every member, technical and administrative staff left out."""
    skip = re.compile(r"administrat|secretar|technician|lab(oratory)? (manager|engineer|technician)|coordinator|officer|communication|\bhr\b|finance|project manager|student assistant|it[- ]", re.I)
    out = []
    for g in json.loads((ROOT / "data/groups/groups.json").read_text(encoding="utf-8"))["groups"]:
        slugs = {}
        raw = ROOT / f"data/groups/pubcheck/{g['key']}_raw.txt"
        if raw.exists() and "\nP\n" in raw.read_text(encoding="utf-8"):
            for ln in raw.read_text(encoding="utf-8").split("\nP\n", 1)[1].splitlines():
                f = ln.split("|")
                if len(f) > 1 and f[1]: slugs[f[0]] = f[1]
        for ln in (ROOT / f"data/groups/{g['key']}.txt").read_text(encoding="utf-8").splitlines():
            if not ln.startswith("P||"): continue
            f = ln.split("||") + [""] * 6
            name, role, path = f[1].strip(), f[2].strip(), f[3].strip()
            if skip.search(role): continue
            hm = re.search(r"\((DTU|KU|AU|SDU|AAU)\b", role)
            insts = [hm[1]] if hm else [g["institution"], *g.get("partners", [])]
            url = ""
            if path.startswith("http"): url = path
            elif path: url = BASE[g["institution"]] + path
            elif name in slugs and slugs[name] not in ("", "-"): url = f"{BASE[g['institution']]}/en/persons/{slugs[name]}/"
            out.append((g["key"], name, insts, url))
    return out


async def goto(page, url):
    for attempt in range(3):
        try:
            r = await page.goto(url, wait_until="load", timeout=60000)
            for _ in range(20):  # wait out a bot check ("Just a moment")
                if not re.search(r"moment|øjeblik|attention", await page.title(), re.I): break
                await page.wait_for_timeout(1500)
            await page.wait_for_timeout(800)
            return r.status if r else 0
        except Exception as e:  # noqa: BLE001
            print("  retry", url, type(e).__name__, flush=True); await page.wait_for_timeout(3000)
    return 0


async def orcid_on(page):
    """The ORCID iD on a profile page: a link to orcid.org, or the iD written next to the word ORCID."""
    hrefs = await page.eval_on_selector_all("a[href*='orcid']", "as => as.map(a => a.href + ' ' + a.innerText)")
    for h in hrefs:
        m = ORCID_RX.search(h)
        if m: return m[1]
    html = await page.content()
    m = re.search(r"orcid[^<>]{0,80}?(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", html, re.I | re.S) or re.search(r"orcid\.org/(\d{4}-\d{4}-\d{4}-\d{3}[\dX])", html)
    if m: return m[1]
    if os.environ.get("DEBUG"):
        i = html.lower().find("orcid")
        print("  DEBUG", await page.title(), len(html), repr(html[max(0, i - 300):i + 300]) if i >= 0 else "no 'orcid' in page", flush=True)
    return ""


async def find_profile(page, inst, name):
    """Search the portal for the name; the first person whose name matches."""
    await goto(page, f"{BASE[inst]}/en/persons/?search={urllib.parse.quote(chr(34) + name + chr(34))}")
    links = await page.eval_on_selector_all("a[href*='/persons/']", "as => as.map(a => [a.href, a.innerText.trim()])")
    for href, txt in links:
        if re.search(r"/persons/[^/?#]+/?$", href) and txt and same_person(name, txt.split("\n")[0]):
            return href
    return ""


async def profiles():
    from playwright.async_api import async_playwright
    rows, today = [], dt.date.today().isoformat()
    todo = members()
    if LIMIT: todo = todo[:LIMIT]
    async with async_playwright() as p:
        b = await p.chromium.launch()
        page = await b.new_page(user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0 Safari/537.36 DQA-map")
        for key, name, insts, url in todo:
            inst, orcid = insts[0], ""
            if url:
                inst = next((i for i in BASE if url.startswith(BASE[i])), inst)
                await goto(page, url); orcid = await orcid_on(page)
            else:
                for i in insts:
                    url = await find_profile(page, i, name)
                    if url:
                        inst = i; await goto(page, url); orcid = await orcid_on(page); break
            status = "orcid" if orcid else ("none" if url else "no-profile")
            rows.append([key, name, inst, "" if inst == "AU" else url, orcid, status, today])
            print(key, name, inst, status, orcid, flush=True)
        await b.close()
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "profiles.tsv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["group", "member", "university", "profile", "orcid", "status", "read"]); w.writerows(rows)


def orcid_works():
    ids = sorted({r["orcid"] for r in csv.DictReader((OUT / "profiles.tsv").open(encoding="utf-8"), delimiter="\t") if r["orcid"]})
    rows = []
    for oid in ids:
        req = urllib.request.Request(f"https://pub.orcid.org/v3.0/{oid}/works", headers={"Accept": "application/json", "User-Agent": "DQA-map/1.0 (+https://map.danishquantumacademy.dk)"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r: d = json.load(r)
        except Exception as e:  # noqa: BLE001
            print("ORCID not read", oid, e, flush=True); continue
        n = 0
        for grp in d.get("group", []):
            ws = (grp.get("work-summary") or [{}])[0]
            title = (((ws.get("title") or {}).get("title") or {}).get("value") or "").strip()
            year = (((ws.get("publication-date") or {}).get("year") or {}).get("value") or "")
            if not title or not year.isdigit() or int(year) < FROM: continue
            doi = next((x.get("external-id-value") for x in ((ws.get("external-ids") or {}).get("external-id") or []) if x.get("external-id-type") == "doi"), "")
            rows.append([oid, year, ws.get("type") or "", re.sub(r"\s+", " ", title), f"https://doi.org/{doi}" if doi else f"https://orcid.org/{oid}"])
            n += 1
        print(oid, n, "works since", FROM, flush=True)
        time.sleep(0.2)
    with (OUT / "works.tsv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t"); w.writerow(["orcid", "year", "type", "title", "url"]); w.writerows(rows)


if __name__ == "__main__":
    a = set(sys.argv[1:]) or {"--profiles", "--works"}
    if "--profiles" in a: asyncio.run(profiles())
    if "--works" in a: orcid_works()
