#!/usr/bin/env python3
"""
Fetch weekly export sales data from USDA FAS ESR API.
Stores weekly totals (all countries) + per-country data for recent MYs.

API: https://api.fas.usda.gov/api/esr/exports/commodityCode/{code}/allCountries/marketYear/{my}
Auth: x-api-key header
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from urllib.request import urlopen, Request
from urllib.error import HTTPError, URLError

API_KEY = os.environ.get("FAS_ESR_API_KEY", "")
OUTPUT_DIR = "commodity-markets-deploy_2/data"
BASE = "https://api.fas.usda.gov"

COMMODITIES = {
    "corn": {"code": 401, "myStart": 9},      # Sep
    "soybeans": {"code": 801, "myStart": 9},   # Sep
    "soymeal": {"code": 901, "myStart": 10},   # Oct (Soybean Cake & Meal)
    "wheat": {"code": 107, "myStart": 6},      # Jun (All Wheat)
    "sorghum": {"code": 701, "myStart": 9},    # Sep
}

# How many MYs back to fetch
TOTAL_HISTORY = 11  # current + 10 prior
COUNTRY_HISTORY = 11  # store per-country data for all fetched MYs


# Retry policy for transient FAS server errors (5xx / 429 / network).
# Other 4xx (bad key, bad path) fail immediately since retrying won't help.
RETRY_DELAYS = [10, 30, 60]   # seconds between attempts (4 attempts total)
BREAKER_LIMIT = 3             # consecutive failed calls before giving up on the API


class ApiDown(Exception):
    """Raised once the circuit breaker trips, so a full outage doesn't burn
    ~55 calls x 100s of retries before the job ends."""


_consecutive_failures = 0


def _is_retryable(e):
    if isinstance(e, HTTPError):
        return e.code >= 500 or e.code == 429
    return isinstance(e, (URLError, TimeoutError, ConnectionError))


def api_get(url):
    global _consecutive_failures
    if _consecutive_failures >= BREAKER_LIMIT:
        raise ApiDown(f"skipped after {BREAKER_LIMIT} consecutive failures")
    last = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            req = Request(url)
            req.add_header("x-api-key", API_KEY)
            req.add_header("User-Agent", "HowardsHeuristics/1.0")
            req.add_header("Accept", "application/json")
            resp = urlopen(req, timeout=60)
            data = json.loads(resp.read().decode("utf-8"))
            _consecutive_failures = 0
            return data
        except Exception as e:
            last = e
            if not _is_retryable(e) or attempt == len(RETRY_DELAYS):
                break
            wait = RETRY_DELAYS[attempt]
            label = f"HTTP {e.code}" if isinstance(e, HTTPError) else type(e).__name__
            print(f"\n      {label} on {url.replace(BASE, '')} - retry {attempt + 1}/{len(RETRY_DELAYS)} in {wait}s",
                  flush=True)
            time.sleep(wait)
    _consecutive_failures += 1
    raise last


def warn(msg):
    """Print a GitHub Actions warning annotation (shows on the run summary page)."""
    print(f"::warning::{msg}", flush=True)


def load_previous(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def fallback_my(my_start):
    """Current marketing year (ESR convention: labelled by the year it ends)
    derived from today's date, used only if datareleasedates omits a commodity."""
    today = datetime.now(timezone.utc)
    return today.year + 1 if today.month >= my_start else today.year


def get_current_mys():
    """Get current marketing year for each commodity from datareleasedates.
    On failure returns {} so each commodity falls back to fallback_my()."""
    try:
        data = api_get(f"{BASE}/api/esr/datareleasedates")
    except Exception as e:
        warn(f"datareleasedates failed ({e}); deriving marketing years from today's date")
        return {}
    my_map = {}
    for item in data:
        code = item["commodityCode"]
        my = item["marketYear"]
        my_map[code] = my
    return my_map


def fetch_commodity(name, code, current_my):
    """Fetch all MYs for a commodity, return totals + country data."""
    print(f"\n  {name} (code={code}, currentMY={current_my})")
    totals = []  # [{d, my, we, ae, ns, os, tc, nns, nos}, ...]
    by_country = {}  # {countryCode: [{d, my, ...}, ...]}
    failed_mys = []  # MYs that errored (empty responses are NOT failures)

    for offset in range(TOTAL_HISTORY):
        my = current_my - offset
        url = f"{BASE}/api/esr/exports/commodityCode/{code}/allCountries/marketYear/{my}"
        print(f"    MY {my}...", end=" ", flush=True)
        try:
            rows = api_get(url)
            if not rows:
                print("empty")
                continue

            # Group by weekEndingDate, sum across countries
            weekly = {}  # {date: {we, ae, ns, os, tc, nns, nos}}
            for row in rows:
                d = row["weekEndingDate"][:10]
                if d not in weekly:
                    weekly[d] = {"we": 0, "ae": 0, "ns": 0, "os": 0, "tc": 0, "nns": 0, "nos": 0}
                w = weekly[d]
                w["we"] += row.get("weeklyExports", 0) or 0
                w["ae"] += row.get("accumulatedExports", 0) or 0
                w["ns"] += row.get("currentMYNetSales", 0) or 0
                w["os"] += row.get("outstandingSales", 0) or 0
                w["tc"] += row.get("currentMYTotalCommitment", 0) or 0
                w["nns"] += row.get("nextMYNetSales", 0) or 0
                w["nos"] += row.get("nextMYOutstandingSales", 0) or 0

                # Store per-country data for recent MYs
                if offset < COUNTRY_HISTORY:  # now matches TOTAL_HISTORY
                    cc = str(row["countryCode"])
                    if cc not in by_country:
                        by_country[cc] = []
                    by_country[cc].append({
                        "d": d, "my": my,
                        "we": row.get("weeklyExports", 0) or 0,
                        "ae": row.get("accumulatedExports", 0) or 0,
                        "ns": row.get("currentMYNetSales", 0) or 0,
                        "os": row.get("outstandingSales", 0) or 0,
                        "tc": row.get("currentMYTotalCommitment", 0) or 0,
                        "nns": row.get("nextMYNetSales", 0) or 0,
                        "nos": row.get("nextMYOutstandingSales", 0) or 0,
                    })

            # Add to totals
            for d in sorted(weekly.keys()):
                w = weekly[d]
                totals.append({"d": d, "my": my, **w})

            weeks = len(weekly)
            print(f"{len(rows)} rows -> {weeks} weeks")

        except HTTPError as e:
            print(f"HTTP {e.code}")
            failed_mys.append(my)
        except Exception as e:
            print(f"ERR: {e}")
            failed_mys.append(my)
        time.sleep(0.3)

    # Sort totals by date
    totals.sort(key=lambda x: x["d"])
    print(f"    Total: {len(totals)} weekly points, {len(by_country)} countries")
    return totals, by_country, failed_mys


def main():
    if not API_KEY:
        print("ERROR: FAS_ESR_API_KEY not set")
        sys.exit(1)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    output_file = os.path.join(OUTPUT_DIR, "export_sales.json")

    print("=" * 60)
    print("FAS Export Sales Fetch")
    print(f"Time: {datetime.now(timezone.utc).isoformat()}")
    print("=" * 60)

    # Get current MYs
    previous = load_previous(output_file)

    print("  Fetching current marketing years...")
    my_map = get_current_mys()

    # Get country list (fall back to the list already on disk)
    print("  Fetching country list...")
    try:
        countries_raw = api_get(f"{BASE}/api/esr/countries")
        countries = [{"c": c["countryCode"], "n": c["countryDescription"].strip()} for c in countries_raw]
    except Exception as e:
        countries = previous.get("countries") or []
        warn(f"countries endpoint failed ({e}); reusing {len(countries)} countries from existing file")
    print(f"    {len(countries)} countries")

    result = {
        "updated": datetime.now(timezone.utc).isoformat(),
        "countries": countries,
    }

    # A commodity whose fetch hit any errors keeps its previous data intact,
    # so a flaky API can never overwrite good history with holes.
    fresh, kept = [], []
    for name, cfg in COMMODITIES.items():
        code = cfg["code"]
        current_my = my_map.get(code) or fallback_my(cfg["myStart"])
        totals, by_country, failed_mys = fetch_commodity(name, code, current_my)
        prev_block = previous.get(name)
        if failed_mys and prev_block and prev_block.get("totals"):
            warn(f"{name}: MY {failed_mys} failed; keeping previous data "
                 f"({len(prev_block['totals'])} weeks)")
            result[name] = prev_block
            kept.append(name)
        else:
            if failed_mys:
                warn(f"{name}: MY {failed_mys} failed and no previous data to fall back on")
            result[name] = {"totals": totals, "byCountry": by_country}
            fresh.append(name)

    if not fresh:
        print("\nERROR: no commodity fetched cleanly; existing export_sales.json left untouched.")
        sys.exit(1)

    # Write output
    with open(output_file, "w") as f:
        json.dump(result, f, separators=(",", ":"))

    size = os.path.getsize(output_file)
    print(f"\nWriting {output_file}")
    print(f"  {size:,} bytes ({size/1024/1024:.1f} MB)")
    for name in COMMODITIES:
        d = result[name]
        print(f"  {name}: {len(d['totals'])} weeks, {len(d['byCountry'])} countries")


if __name__ == "__main__":
    main()
