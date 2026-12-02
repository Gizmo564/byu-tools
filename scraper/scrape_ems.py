# USAGE: python scraper/scrape_ems.py <postgres url> [days=14] [start YYYY-MM-DD=today]
# e.g.   python scraper/scrape_ems.py postgresql://localhost/byu_tools 14
# Pulls non-class room bookings from BYU's public Virtual EMS "Browse for
# Space" page into the ems_events table, one request per day (EMS ignores the
# end date). Class meetings (group "Registrar (Academic Download)") are skipped
# since the class scraper already covers them. Re-running replaces the dates
# it fetches.
from datetime import date, datetime, timedelta
import html
import json
import re
import sys
import time
import psycopg2
import requests

DB_URL = sys.argv[1]
DAYS = int(sys.argv[2]) if len(sys.argv) > 2 else 14
START = datetime.strptime(sys.argv[3], "%Y-%m-%d").date() if len(sys.argv) > 3 else date.today()

BASE = "https://emsweb.byu.edu/VirtualEMS/"
# EMS's default "(all)" only covers 16 buildings, so ask for every building id
# (copied from the page's Add/Remove Locations > select all). EMS also caps each
# response at 100 rooms, so these get fetched in batches.
BUILDING_IDS = [235, 115, 65, 77, 8, 10, 15, 182, 19, 9, 22, 24, 27, 128, 29, 93,
                92, 30, 162, 38, 33, 35, 234, 20, 44, 45, 46, 48, 50, 52, 53, 18]
SKIP_GROUPS = {"Registrar (Academic Download)"}
DELAY = 1.5  # seconds between requests, to be polite

CREATE = """
CREATE TABLE IF NOT EXISTS ems_events (
  id        serial PRIMARY KEY,
  building  varchar(32) NOT NULL,
  room      varchar(32) NOT NULL,
  name      varchar(128) NOT NULL,
  group_name varchar(128),
  starts_at timestamp NOT NULL,
  ends_at   timestamp NOT NULL
)"""


def day_str(d, end=False):
    return f"{d.year}-{d.month}-{d.day} " + ("11:59:00" if end else "12:00:00")


def start_session():
    s = requests.Session()
    # EMS sends requests without normal browser Accept headers to an error page.
    s.headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    s.headers["Accept-Language"] = "en-US,en;q=0.9"
    s.headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    r = s.get(BASE + "BrowseForSpace.aspx", timeout=30)
    # The token sits in a hidden input; allow either attribute order and quote style.
    m = re.search(r"<input[^>]*deaCSRFToken[^>]*>", r.text, re.I)
    token = re.search(r"value=[\"']([^\"']*)[\"']", m.group(0)).group(1) if m else None
    if not token:
        print(f"HTTP {r.status_code}, {len(r.text)} chars, final URL {r.url}")
        sys.exit("Couldn't find the CSRF token on the EMS page.")
    s.headers.update({
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "dea-CSRFToken": token,
        "X-Requested-With": "XMLHttpRequest",
    })
    return s


def call(s, endpoint, building_ids, d):
    filters = [
        {"filterName": "StartDate", "value": day_str(d), "displayValue": 3, "filterType": 3},
        {"filterName": "EndDate", "value": day_str(d + timedelta(days=1), True), "filterType": 3, "displayValue": ""},
        {"filterName": "Locations", "value": ",".join(map(str, building_ids)), "displayValue": "", "filterType": 8},
        {"filterName": "TimeZone", "value": "68", "displayValue": "", "filterType": 2},
    ]
    resp = s.post(BASE + "ServerApi.aspx/" + endpoint, data=json.dumps({"filterData": {"filters": filters}}), timeout=60)
    resp.raise_for_status()
    time.sleep(DELAY)
    return json.loads(resp.json()["d"])


def make_batches(s):
    """EMS returns at most 100 rooms per request, so ask for each building once
    to learn its rooms, then pack buildings into batches of <= 100 rooms."""
    names, batches, current, count = {}, [], [], 0
    for bid in BUILDING_IDS:
        rooms = [r for b in call(s, "GetBrowseLocationsRooms", [bid], START)["Buildings"] for r in b["Rooms"]]
        if len(rooms) >= 100:
            print(f"Warning: building {bid} has 100+ rooms, some may be missing.")
        for r in rooms:
            names[r["Id"]] = r["Description"]
        if current and count + len(rooms) > 100:
            batches.append(current)
            current, count = [], 0
        current.append(bid)
        count += len(rooms)
    if current:
        batches.append(current)
    return names, batches


def fetch_all():
    s = start_session()
    names, batches = make_batches(s)
    print(f"{len(names)} rooms in {len(BUILDING_IDS)} buildings, fetched in {len(batches)} batches per day")
    rows, seen = [], set()
    for i in range(DAYS):
        d = START + timedelta(days=i)
        total = kept = 0
        for batch in batches:
            for b in call(s, "GetBrowseLocationsBookings", batch, d)["Bookings"]:
                total += 1
                seen.add(b["BuildingId"])
                if b["GroupName"] in SKIP_GROUPS:
                    continue
                kept += 1
                rows.append((b["RoomId"], b["EventName"] if b["DisplayDetails"] else "Private",
                             html.unescape(b["GroupName"] or "").strip(), b["EventStart"], b["EventEnd"]))
        print(f"{d}: {total} bookings, {kept} non-class")
    return names, rows, seen


def main():
    names, rows, seen = fetch_all()

    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute(CREATE)
    cur.execute("DELETE FROM ems_events WHERE starts_at >= %s AND starts_at < %s",
                (START, START + timedelta(days=DAYS)))
    saved = skipped = 0
    for room_id, name, group, start, end in rows:
        full = names.get(room_id)
        if not full or " " not in full:
            skipped += 1
            continue
        building, room = full.split(" ", 1)
        cur.execute(
            "INSERT INTO ems_events (building, room, name, group_name, starts_at, ends_at) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (building.upper(), room.upper(), name[:128], group[:128], start, end))
        saved += 1
    cur.execute("INSERT INTO meta VALUES ('ems_scraped_at', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (date.today().isoformat(),))
    conn.commit()
    print(f"Saved {saved} events ({skipped} had no usable room name). "
          f"Saw {len(seen)} distinct buildings with bookings; EMS has 32.")


if __name__ == "__main__":
    main()
