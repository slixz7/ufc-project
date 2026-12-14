#!/usr/bin/env python3
"""
import_saved_pages.py - add new fights to Postgres from ufcstats.com pages you saved yourself (Ctrl+S), while the Kaggle fights dataset is gone.

It writes the same two tables update_from_csv.py wrote (fights, fighter_fights), so fighter statistics, the model features and the site's
"results through" date move again. It never touches the network and never opens ufcstats.com: it only reads the files in a folder.

Usage (run it on your own PC, with DATABASE_URL set in that window)
    py pipeline/import_saved_pages.py --dry-run          # reads the folder saved_pages, shows what it would add, writes nothing
    py pipeline/import_saved_pages.py                    # does it
    py pipeline/import_saved_pages.py --dir D:\\ufc\\pages  # another folder

What to save from your own browser, for each new card (Ctrl+S, "Save as type": Webpage, Complete. NOT "HTML only": Chrome leaves out the line that says which page it is):
    1. the event page, 2. every fight page on it, 3. a fighter page only for a fighter who is not in the database yet (the report lists them).

Rules it keeps, and why
  * An event is imported whole or not at all. The graders void a pick whose bout is missing from a night that has other real rows, and a void is
    permanent, so a half-saved card must never be half-imported. A card that is not complete is reported with the pages still to save.
  * A fight that is already in the database is never changed. If you also saved its page, its numbers are compared with the stored ones, which
    is the way to test this importer against known-good data before trusting it with a new card.
  * Draws and no contests have no rows, as in update_from_csv.py.
  * The saved pages stay out of git: the folder must be outside the project or listed in .gitignore, or the importer stops.
"""
from __future__ import annotations

import argparse
import numbers
import re
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import sqlalchemy as sa

import saved_pages as sp

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = "saved_pages"
SITE = "https://www.ufcstats.com"                       # only used to print the address of a page for you to open in your own browser
FIGHT_COLS = ["fight_url", "event_date", "event_name", "weight_class", "title_fight", "num_rounds", "result", "finish_round", "finish_time"]
FF_COLS = ["fight_url", "fighter_url", "fighter_name", "side", "won", "sig_land", "sig_att", "td_land", "td_att", "sub_att", "kd", "ctrl_sec",
           "dist_att", "clinch_att", "ground_att", "sig_absorbed", "opp_td_land", "opp_td_att", "height_cm", "reach_cm", "stance", "dob"]
COMPARE_FIGHT = ["event_date", "event_name", "weight_class", "title_fight", "num_rounds", "result", "finish_round", "finish_time"]
COMPARE_FF = ["side", "won", "sig_land", "sig_att", "td_land", "td_att", "sub_att", "kd", "ctrl_sec", "dist_att", "clinch_att", "ground_att",
              "sig_absorbed", "opp_td_land", "opp_td_att"]


def make_engine():
    import update_from_csv                                # the same connection rules as the old loader (DATABASE_URL, hosted-provider prefixes)
    return update_from_csv.make_engine()


# ---------------------------------------------------------------------------------------------- the folder
def ignored_by_git(folder: Path, root: Path | None = None) -> bool:
    """True when the folder is outside the project, or the project's .gitignore lists it (or a folder above it)."""
    root = root or ROOT
    try:
        parts = folder.resolve().relative_to(root.resolve()).parts
    except ValueError:
        return True
    if not parts:
        return False
    gi = root / ".gitignore"
    lines = [ln.strip().strip("/") for ln in gi.read_text(encoding="utf-8", errors="replace").splitlines()] if gi.exists() else []
    return any(ln and "/".join(parts[:k]) == ln for ln in lines for k in range(1, len(parts) + 1))


def load_dir(folder: Path) -> dict:
    """Every saved page in the folder, read and sorted by kind. A page that cannot be read is listed in 'errors' with the reason."""
    pages = {"events": {}, "fights": {}, "fighters": {}, "errors": [], "files": 0}
    files = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in (".html", ".htm")
             and not any(part.endswith("_files") for part in p.relative_to(folder).parts[:-1])]      # the browser's "xyz_files" folders hold images and scripts
    for p in sorted(files, key=lambda f: f.stat().st_mtime):                                         # oldest first: a page saved again later replaces the earlier copy
        pages["files"] += 1
        try:
            html = p.read_text(encoding="utf-8", errors="replace")
            kind, ident = sp.page_id(html)
            parse = {"event": sp.parse_event, "fight": sp.parse_fight, "fighter": sp.parse_fighter}[kind]
            pages[kind + "s"][ident] = parse(html)
        except sp.PageError as e:
            pages["errors"].append((p.name, str(e)))
    return pages


# ---------------------------------------------------------------------------------------------- the database, as far as the importer needs it
class DbView:
    """What the importer needs to know about the database: which fights it has, what it calls each known fighter, and the URL style in use."""

    def __init__(self, fight_ids=(), fighters=None, fight_base="http://ufcstats.com", fighter_base="http://ufcstats.com",
                 existing_fights=None, existing_ff=None):
        self.fight_ids = set(fight_ids)
        self.fighters = fighters or {}               # fighter id -> {url, name, height_cm, reach_cm, stance, dob}
        self.fight_base, self.fighter_base = fight_base, fighter_base
        self.existing_fights = existing_fights or {}  # fight id -> its fights row
        self.existing_ff = existing_ff or {}          # (fight id, fighter id) -> its fighter_fights row


def _id(url: str | None) -> str | None:
    m = sp.ID_RE.search(url or "")
    return m.group(2) if m else None


def _base(url: str | None, default: str) -> str:
    m = re.match(r"^(https?://[^/]+)/", url or "")
    return m.group(1) if m else default


def read_db(engine, compare_ids=()) -> DbView:
    """Fight ids, known fighters (with the most recent bio stored for each), the URL style, and the stored rows of the fights listed in compare_ids."""
    with engine.connect() as c:
        urls = [r[0] for r in c.execute(sa.text("SELECT fight_url FROM fights"))]
        latest = c.execute(sa.text("SELECT fight_url FROM fights ORDER BY event_date DESC LIMIT 1")).scalar()
        frows = c.execute(sa.text("""SELECT DISTINCT ON (ff.fighter_url) ff.fighter_url, ff.fighter_name, ff.height_cm, ff.reach_cm, ff.stance, ff.dob
                                     FROM fighter_fights ff JOIN fights f ON f.fight_url = ff.fight_url
                                     ORDER BY ff.fighter_url, f.event_date DESC""")).mappings().all()
        by_id = {_id(u): u for u in urls if _id(u)}
        want = [by_id[i] for i in compare_ids if i in by_id]
        existing_fights, existing_ff = {}, {}
        if want:
            q = sa.text("SELECT * FROM fights WHERE fight_url IN :u").bindparams(sa.bindparam("u", expanding=True))
            for r in c.execute(q, {"u": want}).mappings():
                existing_fights[_id(r["fight_url"])] = dict(r)
            q = sa.text("SELECT * FROM fighter_fights WHERE fight_url IN :u").bindparams(sa.bindparam("u", expanding=True))
            for r in c.execute(q, {"u": want}).mappings():
                existing_ff[(_id(r["fight_url"]), _id(r["fighter_url"]))] = dict(r)
    fighters = {_id(r["fighter_url"]): {"url": r["fighter_url"], "name": r["fighter_name"], "height_cm": r["height_cm"], "reach_cm": r["reach_cm"],
                                        "stance": r["stance"], "dob": r["dob"]} for r in frows if _id(r["fighter_url"])}
    first_fighter = frows[0]["fighter_url"] if frows else None
    return DbView(fight_ids=by_id.keys(), fighters=fighters, fight_base=_base(latest, "http://ufcstats.com"),
                  fighter_base=_base(first_fighter, "http://ufcstats.com"), existing_fights=existing_fights, existing_ff=existing_ff)


# ---------------------------------------------------------------------------------------------- building rows
def build_rows(bout: dict, fight: dict, event: dict, db: DbView, fighter_pages: dict) -> tuple[dict, list[dict]]:
    """One fights row and two fighter_fights rows (side 1 is the winner, as in the stored data; the project picks which fighter is "A" later, from a hash of the fight's URL). A fighter already in the database keeps the
    URL, the spelling of the name and the bio stored for them; a new fighter takes them from the fighter page."""
    fid = fight["fight_id"]
    fight_url = f"{db.fight_base}/fight-details/{fid}"
    frow = {"fight_url": fight_url, "event_date": event["date"], "event_name": event["name"], "weight_class": bout["weight_class"],
            "title_fight": bool(bout["title"] or fight["title"]), "num_rounds": float(fight["num_rounds"]), "result": fight["method"],
            "finish_round": fight["round"], "finish_time": fight["time"]}
    persons = sorted(fight["persons"], key=lambda x: x["status"] != "W")      # winner first: in the stored data side 1 is the winner (the raw data lists the winner first)
    rows = []
    for i, person in enumerate(persons):
        mine, theirs = fight["stats"][person["id"]], fight["stats"][persons[1 - i]["id"]]
        known = db.fighters.get(person["id"])
        bio = known or fighter_pages[person["id"]]
        rows.append({"fight_url": fight_url,
                     "fighter_url": known["url"] if known else f"{db.fighter_base}/fighter-details/{person['id']}",
                     "fighter_name": known["name"] if known else person["name"],
                     "side": i + 1, "won": 1 if person["status"] == "W" else 0,
                     "sig_land": mine["sig_land"], "sig_att": mine["sig_att"], "td_land": mine["td_land"], "td_att": mine["td_att"],
                     "sub_att": mine["sub_att"], "kd": mine["kd"], "ctrl_sec": mine["ctrl_sec"],
                     "dist_att": mine["dist_att"], "clinch_att": mine["clinch_att"], "ground_att": mine["ground_att"],
                     "sig_absorbed": theirs["sig_land"], "opp_td_land": theirs["td_land"], "opp_td_att": theirs["td_att"],
                     "height_cm": bio["height_cm"], "reach_cm": bio["reach_cm"], "stance": bio["stance"], "dob": bio["dob"]})
    return frow, rows


def _null(v) -> bool:
    return v is None or (isinstance(v, float) and v != v)


def same(a, b, tol: float = 0.0) -> bool:
    """Equal, with an empty value equal only to another empty value, and numbers allowed to differ by tol."""
    if _null(a) or _null(b):
        return _null(a) and _null(b)
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if isinstance(a, numbers.Real) and isinstance(b, numbers.Real):
        return abs(float(a) - float(b)) <= tol
    return a == b


def compare_existing(bout: dict, fight: dict, event: dict, db: DbView, fighter_pages: dict) -> list[str]:
    """Differences between a fight already stored and the page you saved for it; an empty list means every compared column agrees."""
    fid = fight["fight_id"]
    stored = db.existing_fights.get(fid)
    if stored is None or any(p["id"] not in db.fighters for p in fight["persons"]):
        return ["not compared (the stored rows could not be read)"]
    frow, rows = build_rows(bout, fight, event, db, fighter_pages)
    diffs = [f"{c}: stored {stored.get(c)!r}, page {frow[c]!r}" for c in COMPARE_FIGHT if not same(stored.get(c), frow[c])]
    for row in rows:
        s = db.existing_ff.get((fid, _id(row["fighter_url"])))
        if s is None:
            diffs.append(f"{row['fighter_name']}: no stored fighter row")
            continue
        diffs += [f"{row['fighter_name']} {c}: stored {s.get(c)!r}, page {row[c]!r}" for c in COMPARE_FF if not same(s.get(c), row[c])]
    return diffs


def compare_bios(pages: dict, db: DbView) -> list[str]:
    """For fighter pages you saved of fighters the database already knows: does the stored bio agree (1 cm either way is fine)?"""
    out = []
    for fid, page in pages["fighters"].items():
        known = db.fighters.get(fid)
        if known is None:
            continue
        for c, tol in (("height_cm", 1.0), ("reach_cm", 1.0), ("stance", 0.0), ("dob", 0.0)):
            if not same(known[c], page[c], tol):
                out.append(f"{page['name']} {c}: stored {known[c]!r}, page {page[c]!r}")
    return out


# ---------------------------------------------------------------------------------------------- planning
def plan(pages: dict, db: DbView, today: date) -> list[dict]:
    """One entry per saved event page: status 'ready' (rows built), 'blocked' (what is missing or wrong), 'nothing new', or 'future'."""
    out = []
    fighter_pages = pages["fighters"]
    for ev in sorted(pages["events"].values(), key=lambda e: (e["date"], e["name"])):
        pl = {"event": ev, "status": "", "rows": ([], []), "problems": [], "need_fights": [], "need_fighters": [], "no_winner": [], "compare": [], "new": 0}
        out.append(pl)
        if ev["date"] > today:
            pl["status"] = "future"
            continue
        ready, seen_fighters = [], set()
        for b in ev["bouts"]:
            label = " vs ".join(n for _, n in b["fighters"])
            if b["flag"] in ("draw", "nc"):
                pl["no_winner"].append(label)
                continue
            if b["flag"] != "win":
                pl["problems"].append(f"{label}: the event page flags the first-listed fighter as '{b['flag']}', which I did not expect (the winner is listed first)")
                continue
            fid, f = b["fight_id"], pages["fights"].get(b["fight_id"])
            if fid in db.fight_ids:
                if f is not None:
                    pl["compare"].append((label, compare_existing(b, f, ev, db, fighter_pages)))
                continue
            for i, name in b["fighters"]:                              # the event page names both fighters, so every missing page is listed in one pass
                if i not in db.fighters and i not in fighter_pages and i not in seen_fighters:
                    seen_fighters.add(i)
                    pl["need_fighters"].append((name, f"{SITE}/fighter-details/{i}"))
            if f is None:
                pl["need_fights"].append((label, f"{SITE}/fight-details/{fid}"))
                continue
            ids = [i for i, _ in b["fighters"]]
            statuses = sorted(p["status"] for p in f["persons"])
            if f["event_id"] != ev["event_id"]:
                pl["problems"].append(f"{label}: the fight page belongs to a different event ({f['event_name']})")
            elif sorted(p["id"] for p in f["persons"]) != sorted(ids):
                pl["problems"].append(f"{label}: the fight page is for different fighters than the event page row")
            elif statuses != ["L", "W"]:
                pl["problems"].append(f"{label}: the fight page does not show one winner and one loser ({', '.join(statuses)})")
            elif next(p["id"] for p in f["persons"] if p["status"] == "W") != ids[0]:
                pl["problems"].append(f"{label}: the event page and the fight page disagree about who won")
            elif (f["round"], f["time"]) != (b["round"], b["time"]):
                pl["problems"].append(f"{label}: the event page says round {b['round']} at {b['time']}, the fight page says round {f['round']} at {f['time']}")
            else:
                ready.append((b, f))
        if pl["problems"] or pl["need_fights"] or pl["need_fighters"]:
            pl["status"] = "blocked"
        elif ready:
            pl["status"] = "ready"
            pl["new"] = len(ready)
            for b, f in ready:
                frow, rows = build_rows(b, f, ev, db, fighter_pages)
                pl["rows"][0].append(frow)
                pl["rows"][1].extend(rows)
        else:
            pl["status"] = "nothing new"
    return out


# ---------------------------------------------------------------------------------------------- writing
def write_rows(engine, fights_rows: list[dict], ff_rows: list[dict]) -> None:
    """All-or-nothing, in one transaction, the same way update_from_csv.py writes."""
    fights, ff = pd.DataFrame(fights_rows, columns=FIGHT_COLS), pd.DataFrame(ff_rows, columns=FF_COLS)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE UNIQUE INDEX IF NOT EXISTS ux_ff_fight_fighter ON fighter_fights (fight_url, fighter_url)"))
        fights.to_sql("fights", conn, if_exists="append", index=False, method="multi", chunksize=500)
        ff.to_sql("fighter_fights", conn, if_exists="append", index=False, method="multi", chunksize=500)


# ---------------------------------------------------------------------------------------------- the command
def main(argv=None, engine=None, today: date | None = None) -> int:
    ap = argparse.ArgumentParser(description="Add new fights to Postgres from ufcstats.com pages you saved from your own browser")
    ap.add_argument("--dir", default=DEFAULT_DIR, help=f"folder with the saved pages (default {DEFAULT_DIR})")
    ap.add_argument("--dry-run", action="store_true", help="show what would be added; write nothing")
    args = ap.parse_args(argv)
    folder = Path(args.dir)
    if not folder.is_dir():
        print(f"There is no folder {folder}. Create it, save the pages into it (see the top of this file), and run again.")
        return 1
    if not ignored_by_git(folder):
        print(f"The folder {folder} is inside the project but .gitignore does not list it, so 'git add .' would publish the saved pages.")
        print("Add it first (PowerShell, one line):")
        print(f'    Add-Content .gitignore "`n{folder.name}/"')
        return 1

    pages = load_dir(folder)
    kinds = f"{len(pages['events'])} event, {len(pages['fights'])} fight, {len(pages['fighters'])} fighter"
    print(f"Read {pages['files']} saved page(s) from {folder}: {kinds}; {len(pages['errors'])} could not be read.")
    for name, why in pages["errors"]:
        print(f"   NOT READ  {name}: {why}")
    if not pages["events"]:
        print("No event page was found. Save the event page first (it lists every fight on the card), then each fight.")
        return 1

    engine = engine or make_engine()
    db = read_db(engine, compare_ids=pages["fights"].keys())
    plans = plan(pages, db, today or date.today())

    problems = bool(pages["errors"])
    to_write_f, to_write_ff = [], []
    attached = {b["fight_id"] for p in plans for b in p["event"]["bouts"]}
    for pl in plans:
        ev = pl["event"]
        print(f"\n{ev['name']}  ({ev['date']}, {ev['location']})  -  {len(ev['bouts'])} bout(s) on the page")
        if pl["no_winner"]:
            print(f"   no winner (draw or no contest), no rows: {'; '.join(pl['no_winner'])}")
        for label, diffs in pl["compare"]:
            if diffs:
                print(f"   already stored, DIFFERS from your page: {label}")
                for d in diffs[:12]:
                    print(f"       {d}")
            else:
                print(f"   already stored, every compared column agrees with your page: {label}")
        if pl["status"] == "future":
            print("   this event has not happened yet; nothing to import")
        elif pl["status"] == "nothing new":
            print("   nothing new: every decided bout is already in the database")
        elif pl["status"] == "ready":
            print(f"   READY: {pl['new']} new fight(s), {2 * pl['new']} fighter row(s)")
            to_write_f += pl["rows"][0]
            to_write_ff += pl["rows"][1]
        else:
            problems = True
            print("   BLOCKED: nothing from this event is imported until it is complete")
            for label, url in pl["need_fights"]:
                print(f"       save the fight page for {label}:  {url}")
            for name, url in pl["need_fighters"]:
                print(f"       save the fighter page for {name} (new to the database):  {url}")
            for p in pl["problems"]:
                print(f"       {p}")
    loose = [fid for fid in pages["fights"] if fid not in attached]
    if loose:
        print(f"\n{len(loose)} saved fight page(s) belong to no saved event page and were ignored; save their event page too.")
    for line in compare_bios(pages, db):
        print(f"   fighter bio differs from the database: {line}")

    if not to_write_f:
        print("\nNothing to add.")
        return 1 if problems else 0
    if args.dry_run:
        print(f"\n[dry run] would add {len(to_write_f)} fight(s) ({len(to_write_ff)} fighter rows). Nothing was written.")
        return 1 if problems else 0
    write_rows(engine, to_write_f, to_write_ff)
    print(f"\nAdded {len(to_write_f)} fight(s) ({len(to_write_ff)} fighter rows).")
    import provisional                                                    # the same check the daily job runs when the dataset comes back
    rec = provisional.reconcile(engine)
    print(f"Check against the Wikipedia results used meanwhile: {rec['confirmed']} confirmed, {len(rec['disagree'])} disagree, {rec['waiting']} still waiting.")
    for d in rec["disagree"]:
        print(f"   DISAGREE: {d}")
    return 1 if (problems or rec["disagree"]) else 0


if __name__ == "__main__":
    sys.exit(main())
