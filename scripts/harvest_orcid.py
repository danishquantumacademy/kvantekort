#!/usr/bin/env python3
"""ORCID for the members of the research groups.

1. The ORCID iD each member has put on their university research profile (Pure: DTU Orbit, KU, AU, SDU, AAU). Only an iD
   on the profile counts: then the researcher has made the link, so nothing is guessed from names. The iDs are read
   together with the profiles' research output in the publication-check harvest (scrapers/pubcheck_browser.js, run in
   a normal browser, because the portals show a bot check to automated browsers) and stored in
   data/groups/pubcheck/<key>_raw.txt; --profiles collects them per member. Later re-reads of a group's profiles
   (ORCID iD only) are kept in data/groups/orcid/reread.tsv and take precedence.
2. The public works of those ORCID records since 2021 from the ORCID public API (pub.orcid.org, no login needed; only
   works the researcher has made visible to everyone are returned): --works, run monthly in GitHub Actions.

Output:
  data/groups/orcid/profiles.tsv   group, member, university, profile address, ORCID iD, status, date read
                                   status: orcid (iD on the profile), none (profile without iD), no-profile (no university
                                   profile found), not-read (the group's profiles have not been read yet)
  data/groups/orcid/works.tsv      ORCID iD, year, type, title, address (DOI or ORCID record)
AU profile addresses can contain e-mail addresses, so they are not stored.
Usage: python scripts/harvest_orcid.py [--profiles] [--works]   (both when no option is given)
"""
import csv, datetime as dt, json, os, pathlib, re, sys, time, unicodedata, urllib.parse, urllib.request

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


def profiles():
    """Per member: the ORCID iD on the university profile, from the publication-check harvest."""
    seen, read = {}, {}
    for raw in sorted((ROOT / "data/groups/pubcheck").glob("*_raw.txt")):
        key = raw.name[:-8]
        txt = raw.read_text(encoding="utf-8")
        if "\nP\n" not in txt: continue
        pt = ROOT / f"data/groups/pubcheck/{key}_portal.txt"
        m = re.search(r"read (\d+ \w+ \d{4})", pt.read_text(encoding="utf-8").split("\n", 1)[0]) if pt.exists() else None
        read[key] = dt.datetime.strptime(m[1], "%d %B %Y").date().isoformat() if m else ""
        for ln in txt.split("\nP\n", 1)[1].splitlines():
            f = ln.split("|") + [""] * 8
            name, slug, oid, src, noprof = f[0], f[1], f[2], f[3], f[6]
            st = "orcid" if oid and src == "p" else ("no-profile" if noprof == "1" or not slug else "none")
            seen[(key, name)] = (slug, oid if st == "orcid" else "", st, read[key])
            if st == "orcid" or (name not in {k[1] for k in seen if k != (key, name)}): seen.setdefault(("*", name), seen[(key, name)])
            if st == "orcid": seen[("*", name)] = seen[(key, name)]
    rows = []
    for key, name, insts, url in members():
        slug, oid, st, rd = seen.get((key, name)) or seen.get(("*", name)) or ("", "", "not-read", "")
        inst = insts[0]
        if not url and slug and slug != "-": url = f"{BASE[inst]}/en/persons/{slug}/"
        rows.append([key, name, inst, "" if inst == "AU" else url, oid, st, rd])
    # Later re-reads of single groups' profiles (only the ORCID iD, in a normal browser): group, profile slug, ORCID iD or '', date
    rr = OUT / "reread.tsv"
    if rr.exists():
        upd = {}
        for r in csv.DictReader(rr.open(encoding="utf-8"), delimiter="\t"): upd[(r["group"], r["slug"])] = r
        for row in rows:
            m = re.search(r"/persons/([^/]+)/?$", row[3])
            r = upd.get((row[0], m[1])) if m else None
            if r: row[4], row[5], row[6] = r["orcid"], "orcid" if r["orcid"] else "none", r["read"]
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "profiles.tsv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["group", "member", "university", "profile", "orcid", "status", "read"]); w.writerows(rows)
    from collections import Counter
    print(Counter(r[5] for r in rows))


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
    if "--profiles" in a: profiles()
    if "--works" in a: orcid_works()
