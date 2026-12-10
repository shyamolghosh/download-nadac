"""Download the newest week of NADAC drug prices and save it as a clean CSV.

GitHub Actions runs this every Thursday (see .github/workflows/weekly-nadac.yml).
It writes two files, which GitHub then serves at a fixed public URL:

  data/nadac-latest.csv   one row per NDC, ~30,000 rows, columns match the nadac_latest table
  data/version.json       {"as_of_date": "2026-12-09", "rows": 30136, "sha256": "...", ...}

Your server reads version.json first and downloads the CSV only when as_of_date has changed.
Uses only the Python standard library, so nothing needs to be installed.
"""

import csv
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone

API = "https://data.medicaid.gov/api/1"
OUT_DIR = os.environ.get("OUT_DIR", "data")
MIN_ROWS = 20000   # a normal week has ~30,000 rows; fewer means a bad download
COLUMNS = ["ndc", "description", "per_unit", "pricing_unit", "is_brand", "otc", "effective_date", "as_of_date"]


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def get(path, params=None, tries=4):
    url = f"{API}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nadac-weekly-fetch/1.0"})
            with urllib.request.urlopen(req, timeout=300) as r:
                return r.read()
        except Exception as e:
            log(f"{e} from {url}, retrying")
            time.sleep(10 * (i + 1))
    raise RuntimeError(f"Could not fetch {url}")


def pick_dataset():
    """Find this year's 'NADAC (National Average Drug Acquisition Cost) YYYY' dataset and its newest week.
    CMS makes a new dataset each January; if the new one is missing or empty, use last year's."""
    items = json.loads(get("metastore/schemas/dataset/items", {"show-reference-ids": "false"}))
    sets = {}
    for it in items:
        m = re.fullmatch(r"NADAC \(National Average Drug Acquisition Cost\) (\d{4})", it.get("title", "").strip())
        if m:
            sets[int(m.group(1))] = it["identifier"]
    this_year = date.today().year
    for year in (this_year, this_year - 1):
        if year in sets:
            res = json.loads(get(f"datastore/query/{sets[year]}/0", {
                "limit": 1, "count": "false", "schema": "false",
                "sorts[0][property]": "as_of_date", "sorts[0][order]": "desc"})).get("results") or []
            if res:
                return year, sets[year], res[0]["as_of_date"]
    raise RuntimeError(f"No NADAC data for {this_year} or {this_year - 1}. Found years: {sorted(sets)}")


def iso(s):
    s = (s or "").strip()
    if not s:
        return ""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Unknown date format: {s!r}")


def main():
    year, dataset_id, as_of = pick_dataset()
    log(f"NADAC {year} dataset {dataset_id}, newest week {as_of}")

    version_path = os.path.join(OUT_DIR, "version.json")
    if os.path.exists(version_path) and "--force" not in sys.argv:
        with open(version_path) as f:
            if json.load(f).get("as_of_date") == as_of:
                log("Already have this week. Nothing to do.")
                return

    raw = get(f"datastore/query/{dataset_id}/0/download", {
        "format": "csv",
        "conditions[0][property]": "as_of_date",
        "conditions[0][value]": as_of,
        "conditions[0][operator]": "="})

    rows = {}
    for rec in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        ndc = re.sub(r"\D", "", rec["NDC"]).zfill(11)
        row = [
            ndc,
            rec["NDC Description"].strip(),
            rec["NADAC Per Unit"].strip(),
            rec["Pricing Unit"].strip(),
            "1" if rec["Classification for Rate Setting"].strip().upper().startswith("B") else "0",
            "1" if rec["OTC"].strip().upper() == "Y" else "0",
            iso(rec["Effective Date"]),
            iso(rec["As of Date"]),
        ]
        old = rows.get(ndc)  # keep the newest row per NDC
        if old is None or (row[7], row[6]) > (old[7], old[6]):
            rows[ndc] = row

    if len(rows) < MIN_ROWS:
        raise RuntimeError(f"Only {len(rows)} rows (expected 20,000+). Not publishing, to protect the old file.")

    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(COLUMNS)
    w.writerows(sorted(rows.values()))
    data = buf.getvalue().encode("utf-8")

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, "nadac-latest.csv"), "wb") as f:
        f.write(data)
    version = {
        "as_of_date": as_of,
        "rows": len(rows),
        "sha256": hashlib.sha256(data).hexdigest(),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": f"CMS NADAC {year}, data.medicaid.gov dataset {dataset_id} (public domain)",
    }
    with open(version_path, "w") as f:
        json.dump(version, f, indent=2)
        f.write("\n")
    log(f"Saved {len(rows)} rows for week {as_of}")


if __name__ == "__main__":
    main()
