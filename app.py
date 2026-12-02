import re
from datetime import datetime, timedelta
from types import SimpleNamespace

from flask import Flask, render_template, request
from peewee import SQL, ProgrammingError
from pytz import timezone

from models import Buildings, Events, Rooms, database

app = Flask(__name__)

DAYS = [
    ('M', 'Monday'),
    ('T', 'Tuesday'),
    ('W', 'Wednesday'),
    ('Th', 'Thursday'),
    ('F', 'Friday'),
    ('Sa', 'Saturday'),
    ('Su', 'Sunday'),
]
DAY_CODES = [code for code, _ in DAYS]
DAY_NAMES = dict(DAYS)
TERM_NAMES = {'1': 'Winter', '3': 'Spring', '4': 'Summer', '5': 'Fall'}

UTAH_TIMEZONE = timezone('US/Mountain')

# Hours shown on the grids; they stretch if a class falls outside this range.
DEFAULT_START_MIN = 7 * 60
DEFAULT_END_MIN = 22 * 60


# ---------- helpers ----------

def natural(text):
    """Sort key so room 210 comes before room 1170."""
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r'(\d+)', text)]


def parse_time(text):
    for fmt in ('%H:%M', '%I:%M %p'):
        try:
            return datetime.strptime(text.strip(), fmt).time()
        except ValueError:
            pass
    return None


def parse_date(text):
    try:
        return datetime.strptime(text or '', '%Y-%m-%d').date()
    except ValueError:
        return None


def day_code(date):
    return DAY_CODES[date.weekday()]


def day_list(value):
    # psycopg2 hands back custom enum arrays as the string '{M,W,F}'
    return value.strip('{}').split(',') if isinstance(value, str) else list(value)


def minutes(t):
    return t.hour * 60 + t.minute


@app.template_filter('t12')
def format_time(t):
    return f"{t.hour % 12 or 12}:{t.minute:02} {'AM' if t.hour < 12 else 'PM'}"


@app.template_filter('hour_label')
def hour_label(hour):
    return f"{hour % 12 or 12}{'a' if hour < 12 else 'p'}"


def get_meta():
    """Term info written by the scraper (empty if the table doesn't exist yet)."""
    try:
        return dict(database.execute_sql('SELECT key, value FROM meta').fetchall())
    except ProgrammingError:
        database.rollback()
        return {}


@app.context_processor
def inject_term():
    meta = get_meta()
    term = meta.get('term', '')
    if len(term) == 5 and term[4] in TERM_NAMES:
        label = f"{TERM_NAMES[term[4]]} {term[:4]}"
    else:
        label = None
    return dict(term_label=label, scraped_at=meta.get('scraped_at'))


@app.before_request
def _db_connect():
    database.connect()


@app.teardown_request
def _db_close(exc):
    if not database.is_closed():
        database.close()


def classrooms(building_name=None):
    query = Rooms.select(Rooms, Buildings).join(Buildings).where(Rooms.description == 'CLASSROOM')
    if building_name and building_name != '_any':
        query = query.where(Buildings.name == building_name)
    return query


def events_on(days, *columns):
    """Events that meet on any of the given weekday codes (parameterized)."""
    return Events.select(*columns).where(SQL('days && %s::weekday[]', [list(days)]))


def ems_on(date):
    """Non-class EMS bookings that start and end on one date (empty if not scraped)."""
    try:
        rows = database.execute_sql(
            'SELECT building, room, name, starts_at, ends_at FROM ems_events '
            'WHERE starts_at::date = %s AND ends_at::date = %s', (date, date)).fetchall()
    except ProgrammingError:
        database.rollback()
        return []
    return [SimpleNamespace(key=(b, r), name=n, start_time=s.time(), end_time=e.time()) for b, r, n, s, e in rows]


def all_buildings():
    return list(Buildings.select().order_by(Buildings.name))


def pick_room():
    """Shared building + room selection for /room and /calendar."""
    building = request.args.get('building', '')
    number = request.args.get('room', '').strip().upper()
    b = Buildings.get_or_none(Buildings.name == building) if building else None
    rooms = []
    room = None
    events = []
    if b:
        rooms = sorted(Rooms.select().where(Rooms.building == b), key=lambda r: natural(r.number))
        room = next((r for r in rooms if r.number.upper() == number), None)
        if room:
            events = list(Events.select().where(Events.room == room))
            for e in events:
                e.day_list = day_list(e.days)
    return dict(buildings=all_buildings(), building=building, number=number,
                rooms=rooms, room=room, events=events)


def hour_range(events):
    lo, hi = DEFAULT_START_MIN, DEFAULT_END_MIN
    for e in events:
        lo = min(lo, minutes(e.start_time) // 60 * 60)
        hi = max(hi, -(-minutes(e.end_time) // 60) * 60)
    return lo, min(hi, 24 * 60)


def make_block(e, lo, hi):
    span = hi - lo
    start, end = minutes(e.start_time), minutes(e.end_time)
    return dict(name=e.name, start=e.start_time, end=e.end_time,
                pos=(start - lo) / span * 100, size=(end - start) / span * 100)


def hour_ticks(lo, hi):
    return [(h, (h * 60 - lo) / (hi - lo) * 100) for h in range(lo // 60, hi // 60 + 1)]


# ---------- pages ----------

@app.route('/')
def lookup():
    """Find free rooms at a date/time (or a recurring weekly slot)."""
    now = datetime.now(UTAH_TIMEZONE)
    args = request.args
    use_now = args.get('now') == '1'
    submitted = use_now or 'start' in args

    building = args.get('building', '_any')
    date = now.date() if use_now else (parse_date(args.get('date')) or now.date())
    start = now.time().replace(second=0, microsecond=0)
    if not use_now and parse_time(args.get('start', '')):
        start = parse_time(args['start'])
    end = None if use_now else parse_time(args.get('end', ''))
    weekly_days = [d for d in args.getlist('days') if d in DAY_CODES]
    days = weekly_days or [day_code(date)]

    error = None
    groups = {}
    total = 0
    if submitted and end is not None and end <= start:
        error = 'The end time has to be after the start time.'
    elif submitted:
        if end is None:
            overlap = (Events.start_time <= start) & (Events.end_time > start)
        else:
            overlap = (Events.start_time < end) & (Events.end_time > start)
        busy = events_on(days, Events.room).where(overlap)
        free = list(classrooms(building).where(Rooms.id.not_in(busy)))
        ems = [] if weekly_days else ems_on(date)  # one-off bookings only make sense for a real date
        if end is None:
            taken = {e.key for e in ems if e.start_time <= start < e.end_time}
        else:
            taken = {e.key for e in ems if e.start_time < end and e.end_time > start}
        free = [r for r in free if (r.building.name.upper(), r.number.upper()) not in taken]
        free.sort(key=lambda r: (r.building.name, natural(r.number)))

        # When is each free room next taken? Only meaningful for a single day.
        next_class = {}
        if len(days) == 1 and free:
            later = events_on(days, Events.room, Events.start_time) \
                .where(Events.room.in_([r.id for r in free]), Events.start_time >= (end or start)) \
                .order_by(Events.start_time)
            for e in later:
                next_class.setdefault(e.room_id, e.start_time)
            ids = {(r.building.name.upper(), r.number.upper()): r.id for r in free}
            for e in ems:
                rid = ids.get(e.key)
                if rid and e.start_time >= (end or start):
                    next_class[rid] = min(next_class.get(rid, e.start_time), e.start_time)

        for r in free:
            groups.setdefault(r.building.name, []).append(dict(number=r.number, until=next_class.get(r.id)))
        total = len(free)

    link_date = date
    if weekly_days:  # building links need a real date: use the next one that matches
        link_date = date + timedelta((DAY_CODES.index(weekly_days[0]) - date.weekday()) % 7)

    return render_template(
        'index.html', page='find', buildings=all_buildings(), building=building,
        date=date, start=start, end=end, weekly_days=weekly_days, days=days,
        submitted=submitted, error=error, groups=groups, total=total,
        link_date=link_date, single_day=len(days) == 1, day_names=DAY_NAMES, all_days=DAYS,
    )


@app.route('/room')
def room_schedule():
    """List of every class meeting in one room (like the old classRoom.cgi)."""
    ctx = pick_room()
    ctx['events'].sort(key=lambda e: (min(DAY_CODES.index(d) for d in e.day_list), e.start_time))
    return render_template('room.html', page='room', **ctx)


@app.route('/calendar')
def calendar():
    """Weekly grid for one room."""
    ctx = pick_room()
    events = ctx['events']
    lo, hi = hour_range(events)
    shown = DAY_CODES[:6] + (['Su'] if any('Su' in e.day_list for e in events) else [])
    columns = [
        dict(name=DAY_NAMES[d], blocks=[make_block(e, lo, hi) for e in events if d in e.day_list])
        for d in shown
    ]
    return render_template('calendar.html', page='calendar', columns=columns,
                           ticks=hour_ticks(lo, hi), height=(hi - lo) / 60 * 44,
                           per_hour=60 / (hi - lo) * 100, **ctx)


@app.route('/building')
def building_view():
    """Every room in a building on one day, side by side."""
    now = datetime.now(UTAH_TIMEZONE)
    name = request.args.get('building', '')
    date = parse_date(request.args.get('date')) or now.date()
    marker = parse_time(request.args.get('time', ''))
    b = Buildings.get_or_none(Buildings.name == name) if name else None

    rows = []
    ticks = []
    lo, hi = DEFAULT_START_MIN, DEFAULT_END_MIN
    if b:
        rooms = sorted(classrooms(name), key=lambda r: natural(r.number))
        events = list(events_on([day_code(date)], Events, Rooms).join(Rooms).where(Rooms.building == b))
        ems = [e for e in ems_on(date) if e.key[0] == b.name.upper()]
        lo, hi = hour_range(events + ems)
        by_room = {}
        for e in events:
            by_room.setdefault(e.room_id, []).append(make_block(e, lo, hi))
        for r in rooms:
            blocks = by_room.get(r.id, []) + [make_block(e, lo, hi) for e in ems if e.key[1] == r.number.upper()]
            busy = None
            if marker:
                busy = any(x['start'] <= marker < x['end'] for x in blocks)
            rows.append(dict(number=r.number, blocks=blocks, busy=busy))
        ticks = hour_ticks(lo, hi)

    marker_pos = None
    if marker and lo <= minutes(marker) <= hi:
        marker_pos = (minutes(marker) - lo) / (hi - lo) * 100

    return render_template(
        'building.html', page='building', buildings=all_buildings(), building=name,
        building_found=b is not None, date=date, day_name=DAY_NAMES[day_code(date)],
        marker=marker, marker_pos=marker_pos, rows=rows, ticks=ticks,
        per_hour=60 / (hi - lo) * 100,
    )


@app.route('/week')
def week_view():
    """Every room's standard week in one long list, grouped by building."""
    name = request.args.get('building', '_any')
    by_room = {}
    for e in Events.select():
        e.day_list = day_list(e.days)
        by_room.setdefault(e.room_id, []).append(e)
    rooms = sorted(classrooms(name), key=lambda r: (r.building.name, natural(r.number)))
    everything = [e for r in rooms for e in by_room.get(r.id, [])]
    lo, hi = hour_range(everything)
    shown = DAY_CODES[:6] + (['Su'] if any('Su' in e.day_list for e in everything) else [])

    groups = {}
    for r in rooms:
        events = by_room.get(r.id, [])
        bars = [(d, [make_block(e, lo, hi) for e in events if d in e.day_list]) for d in shown]
        groups.setdefault(r.building.name, []).append(dict(number=r.number, bars=bars))

    return render_template('week.html', page='week', buildings=all_buildings(), building=name,
                           groups=groups, ticks=hour_ticks(lo, hi), per_hour=60 / (hi - lo) * 100)
