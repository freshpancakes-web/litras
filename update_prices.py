#!/usr/bin/env python3
"""Builds prices.js for fuel-calculator.html from the Lithuanian Energy Agency (LEA) daily fuel prices.

The prices come from the API behind LEA's price map (https://degalukainos.ena.lt/). If that fails, the
script falls back to LEA's yearly Excel file, then to a DK-<year>.xlsx file next to this script.

Usage:
    python3 update_prices.py                 get the latest LEA prices, write prices.js next to this script
    python3 update_prices.py FILE.xlsx       use a file you already downloaded
    python3 update_prices.py FILE.xlsx OUT   also choose where prices.js is written
    python3 update_prices.py --check-fresh   exit 1 if prices.js is more than 7 days old
    add --no-geocode to any of the above to skip looking up station positions (cached ones are still used)

Needs only Python 3.8+ (standard library). Source: LEA (Lietuvos energetikos agentūra) and the companies
that operate the stations. Prices are collected every working day around 10:00.
"""
import datetime as dt
import glob
import html.parser
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from collections import defaultdict

import geocode_stations

HERE = os.path.dirname(os.path.abspath(__file__))
API_URL = "https://api-degalukainos.ena.lt/api/v1/public/prices/latest"
API_FUELS = {"benzinas_95": "petrol95", "dyzelinas": "diesel", "snd": "lpg"}
API_TRIES = 8                            # the API allows 60 requests a minute per address and GitHub shares addresses
XLSX_URL = "https://ltenergagen.sharepoint.com/:x:/s/intra/doc/IQBfrNG1U7XYR5LAZBxiytLDARSs2Dah4n5ehD0IaSg0dUs?e=7t6GjA"
LEA_PAGE = "https://www.ena.lt/dk-pr-pr-duomenys/"
LEA_FILE_HOST = "ltenergagen.sharepoint.com"
DEFAULT_OUT = os.path.join(HERE, "prices.js")
COORDS_FILE = os.path.join(HERE, "station-coords.json")

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
FUELS = {"95 benzinas": "petrol95", "Dyzelinas": "diesel", "SND": "lpg"}
MIN_PRICE, MAX_PRICE = 0.3, 5.0          # EUR/l, anything outside is treated as a typing error
MIN_STATIONS_PER_NETWORK = 5
HISTORY_DAYS = 270                       # working days, a little over a year for the 1Y chart
MAX_AGE_DAYS = 7                         # long enough for Christmas and New Year without new prices


def log(msg):
    print("[%s] %s" % (dt.datetime.now().strftime("%Y-%m-%d %H:%M"), msg), flush=True)


# ---------- Getting the prices from LEA's price map API ----------

def fetch_api(url=API_URL, tries=API_TRIES, sleep=time.sleep):
    """The station list from LEA's price map. Waits and tries again when the API says too many requests."""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rows = data.get("data") if isinstance(data, dict) else None
            if not isinstance(rows, list) or not rows:
                raise RuntimeError("the price API returned no stations")
            return rows
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries:
                raise
            try:
                wait = min(max(int(e.headers.get("Retry-After") or 0), 1), 60)
            except ValueError:
                wait = 10
            wait = max(wait, 5 * attempt)
            log("Price API answered %d, trying again in %d s..." % (e.code, wait))
            sleep(wait)


def _api_day(entry):
    try:
        return dt.date.fromisoformat(str(entry.get("submitted_at") or "")[:10])
    except ValueError:
        return None


def parse_api(stations):
    """Turns the API's stations into the same rows parse() reads from the Excel file, plus the map positions
    the API gives for each address. The price date is the day most prices were sent on. A price sent before
    that day counts as not reported, like "nepateikė" in the Excel file."""
    days = defaultdict(int)
    for st in stations:
        for entry in (st.get("prices") or {}).values():
            day = _api_day(entry or {})
            if day:
                days[day] += 1
    if not days:
        raise RuntimeError("the price API returned no price dates")
    day = max(days, key=lambda d: (days[d], d))

    rows, positions = [], {}
    for st in stations:
        company = clean((st.get("company") or {}).get("name") or st.get("gas_station_name"))
        muni, addr = clean(st.get("municipality")), clean(st.get("address"))
        if not company or not addr:
            continue
        prices = st.get("prices") or {}
        for key, fuel in API_FUELS.items():
            entry = prices.get(key)
            if not isinstance(entry, dict):
                continue
            sent = _api_day(entry)
            try:
                price = float(entry.get("price"))
                if not (MIN_PRICE <= price <= MAX_PRICE) or sent is None or sent < day:
                    price = None
            except (TypeError, ValueError):
                price = None
            rows.append((day, company, muni, addr, fuel, price))
        try:
            lat, lon = float(st["latitude"]), float(st["longitude"])
            if 53.8 <= lat <= 56.5 and 20.9 <= lon <= 26.9:        # inside Lithuania
                positions[addr] = [round(lat, 5), round(lon, 5)]
        except (KeyError, TypeError, ValueError):
            pass
    return rows, positions


# ---------- Getting the Excel file (fallback) ----------

def download(url, dest):
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(url + sep + "download=1", headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=180) as resp, open(dest, "wb") as out:
        head = resp.read(4)
        if head != b"PK\x03\x04":
            raise RuntimeError("the server did not return an Excel file (link expired or needs sign-in)")
        out.write(head)
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)


class _Links(html.parser.HTMLParser):
    """Collects (href, title and link text) for every link on a page."""

    def __init__(self):
        super().__init__()
        self.links = []
        self._open = None

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            attrs = dict(attrs)
            self._open = [attrs.get("href") or "", attrs.get("title") or ""]
            self.links.append(self._open)

    def handle_data(self, data):
        if self._open:
            self._open[1] += " " + data

    def handle_endtag(self, tag):
        if tag == "a":
            self._open = None


def find_xlsx_url(page_html):
    """The link to LEA's newest "YYYY m. degalų kainos" file on LEA's own file host, or None."""
    parser = _Links()
    parser.feed(page_html)
    best_year, best_url = 0, None
    for href, label in parser.links:
        match = re.search(r"(\d{4})\s*m\.?\s*degal\w*\s+kain", label, re.IGNORECASE)
        url = urllib.parse.urlparse(href)
        if match and url.scheme == "https" and url.hostname == LEA_FILE_HOST and int(match.group(1)) > best_year:
            best_year, best_url = int(match.group(1)), href
    return best_url


def fetch_page(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", "replace")


def current_xlsx_url():
    """Asks LEA's page for the current file, so a new year's link is picked up without a code change."""
    try:
        url = find_xlsx_url(fetch_page(LEA_PAGE))
        if url:
            return url
        log("No price file link found on %s, using the known link." % LEA_PAGE)
    except Exception as e:
        log("Could not read %s (%s), using the known link." % (LEA_PAGE, e))
    return XLSX_URL


def newest_local_xlsx(folder=HERE):
    files = sorted(glob.glob(os.path.join(folder, "DK-*.xlsx")))
    return files[-1] if files else None


# ---------- History and freshness ----------

def read_prices_js(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def read_history(path):
    try:
        history = read_prices_js(path).get("history")
    except (OSError, ValueError):
        return []
    return history if isinstance(history, list) else []


def merge_history(new, old, latest):
    """New days win over old ones. Old days keep the trend going when LEA starts a new file in January."""
    days = {p["date"]: p for p in old if p.get("date") and p["date"] <= latest}
    days.update((p["date"], p) for p in new)
    return [days[d] for d in sorted(days)][-HISTORY_DAYS:]


def check_fresh(path, today=None):
    """Returns 1 when prices.js is stale, so the GitHub job fails and GitHub sends an email."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    try:
        date = dt.date.fromisoformat(read_prices_js(path)["date"])
    except (OSError, ValueError, KeyError):
        log("Could not read the price date from %s." % path)
        return 1
    age = (today - date).days
    if age > MAX_AGE_DAYS:
        log("Prices are %d days old (%s). LEA may have moved to a new file: check %s." % (age, date, LEA_PAGE))
        return 1
    log("Prices are %d days old (%s)." % (age, date))
    return 0


# ---------- Reading the Excel file (standard library only) ----------

def read_shared_strings(z):
    strings = []
    with z.open("xl/sharedStrings.xml") as f:
        for _, el in ET.iterparse(f, events=("end",)):
            if el.tag == NS + "si":
                strings.append("".join(t.text or "" for t in el.iter(NS + "t")))
                el.clear()
    return strings


def column_of(ref):
    return re.match(r"[A-Z]+", ref).group(0)


def read_rows(z, strings):
    sheet = "xl/worksheets/sheet1.xml"
    if sheet not in z.namelist():
        sheet = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))[0]
    with z.open(sheet) as f:
        for _, row in ET.iterparse(f, events=("end",)):
            if row.tag != NS + "row":
                continue
            if int(row.get("r")) > 7:          # rows 1-7 are title, notes and the column headers
                cells = {}
                for c in row.findall(NS + "c"):
                    v = c.find(NS + "v")
                    if v is None or v.text is None:
                        continue
                    cells[column_of(c.get("r"))] = strings[int(v.text)] if c.get("t") == "s" else v.text
                yield cells
            row.clear()


def parse(xlsx_path):
    rows = []
    with zipfile.ZipFile(xlsx_path) as z:
        strings = read_shared_strings(z)
        for cells in read_rows(z, strings):
            fuel = FUELS.get((cells.get("D") or "").strip())
            if not fuel:
                continue
            try:
                day = dt.date(1899, 12, 30) + dt.timedelta(days=int(float(cells["F"])))
            except (KeyError, ValueError):
                continue
            try:
                price = float(cells["E"])
                if not (MIN_PRICE <= price <= MAX_PRICE):
                    price = None
            except (KeyError, ValueError):
                price = None                    # "neprekiauja" (not sold) or "nepateikė" (not reported)
            rows.append((day, clean(cells.get("A")), clean(cells.get("B")), clean(cells.get("C")), fuel, price))
    return rows


# ---------- Numbers ----------

def clean(text):
    return " ".join((text or "").split())      # also turns non-breaking spaces into normal ones


def short_name(company):
    return re.sub(r"^(UAB|AB|MB|IĮ|VšĮ|ŽŪB|KB)\s+", "", company).strip()


def stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {"avg": round(sum(values) / len(values), 3), "min": min(values), "max": max(values), "n": len(values)}


def build(rows):
    if not rows:
        raise RuntimeError("no price rows found in the file")
    latest = max(r[0] for r in rows)

    stations = {}
    for day, company, muni, addr, fuel, price in rows:
        if day != latest:
            continue
        s = stations.setdefault((company, addr), {"c": short_name(company), "m": muni, "a": addr,
                                                  "petrol95": None, "diesel": None, "lpg": None})
        if price is not None:
            s[fuel] = price
    station_list = sorted(stations.values(), key=lambda s: (s["c"], s["a"]))

    national = {f: stats(s[f] for s in station_list) for f in FUELS.values()}

    by_network = defaultdict(list)
    for s in station_list:
        by_network[s["c"]].append(s)
    networks = []
    for name, group in sorted(by_network.items(), key=lambda kv: -len(kv[1])):
        if len(group) < MIN_STATIONS_PER_NETWORK:
            continue
        entry = {"name": name, "stations": len(group)}
        for f in FUELS.values():
            entry[f] = stats(s[f] for s in group)
        networks.append(entry)

    per_day = defaultdict(lambda: defaultdict(list))
    for day, _, _, _, fuel, price in rows:
        if price is not None:
            per_day[day][fuel].append(price)
    history = []
    for day in sorted(per_day)[-HISTORY_DAYS:]:
        point = {"date": day.isoformat()}
        for f in FUELS.values():
            vals = per_day[day][f]
            point[f] = round(sum(vals) / len(vals), 3) if vals else None
        history.append(point)
    # The newest point uses the same de-duplicated station average the page shows as "Average".
    for f in FUELS.values():
        history[-1][f] = national[f]["avg"] if national[f] else None

    return {
        "date": latest.isoformat(),
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "Lietuvos energetikos agentūra (LEA), prices from the companies operating the stations",
        "national": national,
        "networks": networks,
        "stations": [{"c": s["c"], "m": s["m"], "a": s["a"], "p": s["petrol95"], "d": s["diesel"], "l": s["lpg"]}
                     for s in station_list],
        "history": history,
    }


def write_js(data, out_path):
    text = "window.FUEL_PRICES = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n"
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, out_path)


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    no_geocode = "--no-geocode" in argv
    argv = [a for a in argv if a != "--no-geocode"]
    if argv[1:] == ["--check-fresh"]:
        return check_fresh(DEFAULT_OUT)
    xlsx = argv[1] if len(argv) > 1 else None
    out = argv[2] if len(argv) > 2 else DEFAULT_OUT
    tmp_file = None
    positions = {}
    try:
        rows = None
        if xlsx is None:
            try:
                log("Getting the latest prices from %s ..." % API_URL)
                rows, positions = parse_api(fetch_api())
            except Exception as e:
                log("Price API failed: %s. Trying the Excel file instead." % e)
        if rows is None and xlsx is None:
            tmp_file = os.path.join(tempfile.gettempdir(), "lea-fuel-prices.xlsx")
            try:
                log("Downloading the LEA price file...")
                download(current_xlsx_url(), tmp_file)
                xlsx = tmp_file
            except Exception as e:
                log("Download failed: %s" % e)
                local = newest_local_xlsx()
                if local:
                    log("Using the file next to this script instead: %s" % local)
                    xlsx = local
                else:
                    log("Download the Excel file by hand from %s, save it as DK-<year>.xlsx next to this script "
                        "and run it again." % LEA_PAGE)
                    return 1
        if rows is None:
            log("Reading %s ..." % xlsx)
            rows = parse(xlsx)
        data = build(rows)
        data["history"] = merge_history(data["history"], read_history(out), data["date"])
        for st in data["stations"]:
            if st["a"] in positions:
                st["g"] = positions[st["a"]]
        unplaced = [st for st in data["stations"] if "g" not in st]   # only these need the address lookup
        cache = geocode_stations.load_cache(COORDS_FILE)
        if not no_geocode and unplaced:
            result = geocode_stations.update_cache(unplaced, cache, dt.date.today(),
                                                   geocode_stations.http_get,
                                                   save=lambda: geocode_stations.save_cache(COORDS_FILE, cache))
            note = " Stopped early (%s)." % result["stopped"] if result["stopped"] else ""
            log("Positions: %(found)d found, %(looked_up)d looked up, %(skipped)d skipped." % result + note)
        geocode_stations.apply_positions(unplaced, cache)
        write_js(data, out)
        n = data["national"]
        log("Wrote %s" % out)
        log("Prices for %s, %d stations." % (data["date"], len(data["stations"])))
        for key, label in (("petrol95", "Petrol 95"), ("diesel", "Diesel"), ("lpg", "LPG")):
            s = n[key]
            if s:
                log("  %-10s average %.3f, cheapest %.3f, highest %.3f (%d stations)" % (label, s["avg"], s["min"], s["max"], s["n"]))
        return 0
    finally:
        if tmp_file and os.path.exists(tmp_file):
            try:
                os.remove(tmp_file)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
