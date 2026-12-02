# USAGE: python scraper/scrape.py <YYYYT> <postgres url>
# e.g.   python scraper/scrape.py 20265 postgresql://localhost/byu_tools
# Term digit T: Winter=1, Spring=3, Summer=4, Fall=5. The tables must already
# exist (psql <db> -f schema.sql). Re-running replaces all schedule data.
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
import json
import re
import sys
import psycopg2
import requests

YEAR_TERM = sys.argv[1]
DB_URL = sys.argv[2]
HOST = "https://commtech." + "byu.edu/noauth/classSchedule/"

DAY_COLS = [
    ("mon", "M"),
    ("tue", "T"),
    ("wed", "W"),
    ("thu", "Th"),
    ("fri", "F"),
    ("sat", "Sa"),
    ("sun", "Su"),
]


def fmt_time(hhmm):
    if not hhmm or len(hhmm) < 4:
        return None
    return f"{hhmm[:2]}:{hhmm[2:4]}:00"


def fetch_sections(session_id, course_id):
    resp = requests.post(
        HOST + "ajax/getSections.php",
        data={"courseId": course_id, "sessionId": session_id, "yearterm": YEAR_TERM},
        timeout=20,
    )
    return resp.json().get("sections", [])


def main():
    print(f"Fetching building list for term {YEAR_TERM}...")
    index_html = requests.get(HOST + "index.php", timeout=20).text
    sid = re.search(r"_session_id\s*=\s*['\"]([^'\"]+)", index_html).group(1)
    bldg_json = re.search(r"_building_list\s*=\s*(\[.*?\]);", index_html).group(1)
    buildings = [b["building"] for b in json.loads(bldg_json) if b.get("building")]

    course_ids = set()
    for bldg in buildings:
        res = requests.post(
            HOST + "ajax/getClasses.php",
            data={
                "searchObject[yearterm]": YEAR_TERM,
                "searchObject[building]": bldg,
                "sessionId": sid,
            },
            timeout=20,
        ).json()
        courses = res.values() if isinstance(res, dict) else res
        for c in courses:
            cid = f"{c['curriculum_id']}-{c['title_code']}"
            course_ids.add(cid)

    print(f"Found {len(course_ids)} courses across {len(buildings)} buildings. Fetching sections...")

    building_rooms = {}
    events_by_room = {}

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_sections, sid, cid): cid for cid in course_ids}
        for idx, fut in enumerate(as_completed(futures), 1):
            if idx % 250 == 0 or idx == len(course_ids):
                print(f"  Processed {idx}/{len(course_ids)} courses...")
            for sec in fut.result():
                course_name = f"{sec.get('dept_name', '')} {sec.get('catalog_number', '')}{sec.get('catalog_suffix') or ''} -{sec.get('section_number', '')}"[:32]
                for t in sec.get("times") or []:
                    bldg = (t.get("building") or "").strip()
                    room = (t.get("room") or "").strip()
                    start = fmt_time(t.get("begin_time"))
                    end = fmt_time(t.get("end_time"))
                    days = [code for col, code in DAY_COLS if t.get(col)]
                    if not (bldg and room and start and end and days):
                        continue
                    building_rooms.setdefault(bldg, set()).add(room)
                    events_by_room.setdefault((bldg, room), []).append(
                        (course_name, days, start, end)
                    )

    print("Saving to PostgreSQL...")
    conn = psycopg2.connect(DB_URL)
    cur = conn.cursor()
    cur.execute("TRUNCATE buildings CASCADE")

    total_events = 0
    for bldg in sorted(building_rooms):
        cur.execute("INSERT INTO buildings (name) VALUES (%s) RETURNING id", (bldg,))
        bldg_id = cur.fetchone()[0]
        for room in sorted(building_rooms[bldg]):
            cur.execute(
                "INSERT INTO rooms (building_id, number, description) VALUES (%s, %s, %s) RETURNING id",
                (bldg_id, room, "CLASSROOM"),
            )
            room_id = cur.fetchone()[0]
            for name, days, start, end in events_by_room.get((bldg, room), []):
                cur.execute(
                    """INSERT INTO events (room_id, name, days, start_time, end_time)
                       VALUES (%s, %s, %s::weekday[], %s, %s)""",
                    (room_id, name, days, start, end),
                )
                total_events += 1

    # Remember which term this is so the site can show it
    cur.execute("CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL)")
    cur.execute(
        "INSERT INTO meta VALUES ('term', %s), ('scraped_at', %s) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (YEAR_TERM, date.today().isoformat()),
    )

    conn.commit()
    print(f"Done! Loaded {len(building_rooms)} buildings and {total_events} class meetings.")


if __name__ == "__main__":
    main()
