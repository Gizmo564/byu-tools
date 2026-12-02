## byu-tools

A little tool to find open rooms on BYU campus.

Pages: **Find free rooms** (`/`, by date and time, or a weekly pattern), **Building day view** (`/building`),
**Room calendar** (`/calendar`) and **Room lookup** (`/room`).

Only regular class meeting times are included. Finals, holidays, and room reservations/events are not.

### Setup

1. Install the required packages (`pip install -r requirements.txt`)
2. Create the database and tables: `createdb byu_tools && psql byu_tools -f schema.sql`
3. Load a term (Winter=1, Spring=3, Summer=4, Fall=5), e.g. Fall 2026:
   `python scraper/scrape.py 20265 postgresql://localhost/byu_tools`
4. Run the app: `DATABASE_URL=postgresql://localhost/byu_tools flask run`

### Updating the data later

Re-run step 3 with the new term code. It replaces the old schedule and the site footer shows which term is loaded.

## Room reservations (EMS)

Class data alone can't see reservations. To also hide rooms booked for non-class events, run this after the class scraper (needs `ems_events`, created by `schema.sql` or by the script itself):

    python scraper/scrape_ems.py postgresql://localhost/byu_tools 14

It fetches the next 14 days from BYU's public Virtual EMS (one polite request per day) and replaces those dates. Dates outside the range only use class data. Re-run it whenever you want fresh data.
