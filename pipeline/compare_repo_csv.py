#!/usr/bin/env python3
"""
compare_repo_csv.py - READ-ONLY check: do the CSV files of a public ufcstats mirror (Greco1899/scrape_ufc_stats) agree with the fights already in
your database? It writes nothing, anywhere: the database connection is opened read-only, and the CSV files are only read.

Why it exists: before anything downloads those files on a schedule, you need to know whether their numbers match the numbers you already trust
(the fights you imported from pages you saved yourself, and the older rows from the Kaggle dataset). This prints, fight by fight, "agrees on every
compared column" or exactly which column differs.

Usage (on your own PC, DATABASE_URL set in that window; the CSV files in a folder OUTSIDE the project, or one that .gitignore lists)
    py pipeline/compare_repo_csv.py --dir C:\\Users\\Sheld\\ufc_repo_csv
    py pipeline/compare_repo_csv.py --dir C:\\Users\\Sheld\\ufc_repo_csv --since 2026-11-01

The folder needs these four files from the repository, under their own names:
    ufc_event_details.csv   ufc_fight_results.csv   ufc_fight_stats.csv   ufc_fighter_tott.csv

What is compared, per fight already in your database (fights of events from --since, default the last 45 days):
  * the fights row: event date and name, weight class, title bout, number of rounds, method, round, time
  * each fighter's row: side (1 = the winner), won, significant strikes landed/attempted, takedowns, submission attempts, knockdowns, control seconds,
    distance/clinch/ground attempts, strikes absorbed, opponent takedowns
  * each fighter's bio (height, reach, stance, date of birth), reported separately: bios are refreshed less often than fights
The CSV has one row per fighter per round and no fighter ids, so the rounds are added up and each fighter is matched to the stored fighter of the
same fight by name. A fight the CSV has but your database does not is only counted ("not in your database").
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import import_saved_pages as imp
import saved_pages as sp

FILES = {"events": "ufc_event_details.csv", "results": "ufc_fight_results.csv", "stats": "ufc_fight_stats.csv", "bios": "ufc_fighter_tott.csv"}
DEFAULT_DAYS = 45
SKIP_NAME_WORDS = {"jr", "sr", "ii", "iii", "iv"}


class CsvProblem(Exception):
    """The CSV's own numbers for one fight are unusable or do not add up."""


SIDE_NOTE = "side label differs"        # `side` is only which of the two rows is called 1; the project picks fighter A/B from a hash, so it is counted, not a difference

# ---------------------------------------------------------------------------------------------- reading the files
def _read(path: Path) -> list[dict]:
    """Rows as dicts with every header and value trimmed: the mirror's older rows carry trailing spaces ("Stirling ,"), which would
    otherwise stop an event or fighter name from matching the same name written cleanly in another file."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return [{(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()} for row in csv.DictReader(fh)]


def _of(text: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+) of (\d+)\s*", text or "")
    if not m:
        raise CsvProblem(f"expected 'x of y', found {text!r}")
    return int(m.group(1)), int(m.group(2))


def _whole(text: str, what: str) -> int:
    """A whole number. The mirror sometimes writes counts as floats ('0.0'); those are accepted, anything else is a problem with that fight."""
    m = re.fullmatch(r"(\d+)(\.0+)?", (text or "").strip())
    if not m:
        raise CsvProblem(f"expected a whole number for {what}, found {text!r}")
    return int(m.group(1))


def _mmss(text: str) -> int | None:
    text = (text or "").strip()
    if text in ("", "--", "---"):
        return None
    m = re.fullmatch(r"(\d+):(\d{2})", text)
    if not m:
        raise CsvProblem(f"expected m:ss, found {text!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def _event_date(text: str) -> date:
    return datetime.strptime(text.strip(), "%B %d, %Y").date()


def _id(url: str) -> str | None:
    return imp._id(url)


def load_repo(folder: Path) -> dict:
    """The four files, indexed: events by name, results and stats by (event, bout), bios by fighter id."""
    missing = [name for name in FILES.values() if not (folder / name).is_file()]
    if missing:
        raise FileNotFoundError("missing from the folder: " + ", ".join(missing))
    events = {r["EVENT"]: _event_date(r["DATE"]) for r in _read(folder / FILES["events"]) if r.get("DATE")}
    results = {(r["EVENT"], r["BOUT"]): r for r in _read(folder / FILES["results"])}
    stats: dict = {}
    for r in _read(folder / FILES["stats"]):
        stats.setdefault((r["EVENT"], r["BOUT"]), {}).setdefault(r["FIGHTER"], []).append(r)
    bios = {_id(r["URL"]): r for r in _read(folder / FILES["bios"]) if _id(r.get("URL", ""))}
    return {"events": events, "results": results, "stats": stats, "bios": bios}


# ---------------------------------------------------------------------------------------------- one fight, from the CSV
def _inches(text: str) -> float | None:
    m = re.fullmatch(r"""\s*(\d+)' (\d+)"\s*""", text or "")
    return round((int(m.group(1)) * 12 + int(m.group(2))) * 2.54, 2) if m else None


def _reach(text: str) -> float | None:
    m = re.fullmatch(r"""\s*(\d+)"\s*""", text or "")
    return round(int(m.group(1)) * 2.54, 2) if m else None


def _dob(text: str) -> date | None:
    try:
        return datetime.strptime((text or "").strip(), "%b %d, %Y").date()
    except ValueError:
        return None


def fighter_totals(rounds: list[dict], final_round: int) -> dict:
    """A fighter's rounds added up. Refuses a missing round, or a round whose position split does not add up to the significant strikes."""
    got = sorted(_whole(r["ROUND"].split()[-1], "the round") for r in rounds)
    if got != list(range(1, final_round + 1)):
        raise CsvProblem(f"rounds {got} listed, expected 1 to {final_round}")
    t = {"kd": 0, "sig_land": 0, "sig_att": 0, "td_land": 0, "td_att": 0, "sub_att": 0, "dist_att": 0, "clinch_att": 0, "ground_att": 0}
    ctrl = []
    for r in rounds:
        sl, sa_ = _of(r["SIG.STR."])
        tl, ta = _of(r["TD"])
        d, c, g = _of(r["DISTANCE"]), _of(r["CLINCH"]), _of(r["GROUND"])
        if d[1] + c[1] + g[1] != sa_:
            raise CsvProblem("the page's numbers do not add up (distance + clinch + ground attempts differ from significant strike attempts)")
        t["kd"] += _whole(r["KD"], "knockdowns")
        t["sig_land"] += sl
        t["sig_att"] += sa_
        t["td_land"] += tl
        t["td_att"] += ta
        t["sub_att"] += _whole(r["SUB.ATT"], "submission attempts")
        t["dist_att"] += d[1]
        t["clinch_att"] += c[1]
        t["ground_att"] += g[1]
        ctrl.append(_mmss(r["CTRL"]))
    t["ctrl_sec"] = None if all(c is None for c in ctrl) else sum(c or 0 for c in ctrl)
    return t


def csv_fight(result: dict, by_fighter: dict, event_date: date) -> tuple[dict, dict, str | None]:
    """(fights row, {fighter name: stats}, winner name or None) as the CSV describes the fight."""
    a, b = result["BOUT"].split(" vs. ", 1)
    first = result["OUTCOME"].split("/")[0]
    winner = a if first == "W" else (b if first == "L" else None)
    wc, title = sp.clean_weight_class(result["WEIGHTCLASS"])
    nr = re.match(r"(\d+) Rnd", result["TIME FORMAT"] or "")
    frow = {"event_date": event_date, "event_name": result["EVENT"], "weight_class": wc, "title_fight": title,
            "num_rounds": float(nr.group(1)) if nr else None, "result": result["METHOD"], "finish_round": _whole(result["ROUND"], "the finishing round"), "finish_time": result["TIME"]}
    if winner is None:
        return frow, {}, None
    final = frow["finish_round"]
    stats = {}
    for name in (a, b):
        if name not in by_fighter:
            raise CsvProblem(f"no per-round rows for {name}")
        stats[name] = fighter_totals(by_fighter[name], final)
    return frow, stats, winner


# ---------------------------------------------------------------------------------------------- matching names to the stored fighters
def _norm(name: str) -> str:
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    words = [w for w in re.findall(r"[a-z0-9]+", s) if w not in SKIP_NAME_WORDS]
    return " ".join(words)


def match_names(csv_names: list[str], stored: list[dict]) -> tuple[dict, list[str]]:
    """{csv name: stored fighter_fights row}. Exact (accent- and suffix-blind) matches first; when exactly one name is left on each side they are
    paired and the spelling difference is noted. Anything else is left unmatched, never guessed."""
    out, notes = {}, []
    left = list(stored)
    for n in csv_names:
        hit = next((s for s in left if _norm(s["fighter_name"]) == _norm(n)), None)
        if hit:
            out[n] = hit
            left.remove(hit)
    rest = [n for n in csv_names if n not in out]
    if len(rest) == 1 and len(left) == 1:
        out[rest[0]] = left[0]
        notes.append(f"names paired by elimination: CSV {rest[0]!r} = stored {left[0]['fighter_name']!r}")
    return out, notes


# ---------------------------------------------------------------------------------------------- comparing
def compare_fight(result: dict, by_fighter: dict, event_date: date, fid: str, db: imp.DbView) -> tuple[list[str], list[str]]:
    """(differences, notes) between the CSV's fight and the stored one. Raises CsvProblem when the CSV's own numbers are unusable."""
    frow, stats, winner = csv_fight(result, by_fighter, event_date)
    stored = db.existing_fights.get(fid)
    stored_ffs = [row for (f, _), row in db.existing_ff.items() if f == fid]
    if stored is None or not stored_ffs:
        return ["not compared (the stored rows could not be read)"], []
    notes = []
    if winner is None:
        return [f"the CSV says no winner, but your database has {len(stored_ffs)} fighter row(s) for this fight"], notes
    diffs = []
    for c in imp.COMPARE_FIGHT:
        if c == "weight_class" and frow[c] == "BMF":
            notes.append(f"weight class not compared: the CSV only says a BMF title bout (your database has {stored.get(c)!r})")
            continue
        if not imp.same(stored.get(c), frow[c]):
            diffs.append(f"{c}: stored {stored.get(c)!r}, CSV {frow[c]!r}")
    matched, name_notes = match_names(list(stats), stored_ffs)
    notes += name_notes
    for name in stats:
        if name not in matched:
            diffs.append(f"{name}: no stored fighter with this name in this fight")
    loser = next(n for n in stats if n != winner)
    for name, s in stats.items():
        if name not in matched:
            continue
        opp = stats[loser if name == winner else winner]
        row = {**s, "side": 1 if name == winner else 2, "won": 1 if name == winner else 0,
               "sig_absorbed": opp["sig_land"], "opp_td_land": opp["td_land"], "opp_td_att": opp["td_att"]}
        st = matched[name]
        diffs += [f"{st['fighter_name']} {c}: stored {st.get(c)!r}, CSV {row[c]!r}" for c in imp.COMPARE_FF if c != "side" and not imp.same(st.get(c), row[c])]
        if not imp.same(st.get("side"), row["side"]) and SIDE_NOTE not in notes:
            notes.append(SIDE_NOTE)
    return diffs, notes


def compare_bio(stored: dict, bio: dict) -> list[str]:
    want = {"height_cm": _inches(bio["HEIGHT"]), "reach_cm": _reach(bio["REACH"]), "stance": (bio["STANCE"] or "").strip() or None, "dob": _dob(bio["DOB"])}
    tol = {"height_cm": 1.0, "reach_cm": 1.0, "stance": 0.0, "dob": 0.0}
    return [f"{c}: stored {stored[c]!r}, CSV {want[c]!r}" for c in want if not imp.same(stored[c], want[c], tol[c])]


# ---------------------------------------------------------------------------------------------- the command
def read_only(engine):
    """The same engine, with every transaction opened read-only, so nothing in here could write even by mistake."""
    return engine.execution_options(postgresql_readonly=True)


def main(argv=None, engine=None, today: date | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only: compare a ufcstats CSV mirror with the fights stored in your database")
    ap.add_argument("--dir", required=True, help="folder holding the four CSV files (outside the project, or listed in .gitignore)")
    ap.add_argument("--since", help="only events on or after this date, YYYY-MM-DD (default: the last %d days)" % DEFAULT_DAYS)
    args = ap.parse_args(argv)
    folder = Path(args.dir)
    if not folder.is_dir():
        print(f"There is no folder {folder}.")
        return 1
    if not imp.ignored_by_git(folder):
        print(f"The folder {folder} is inside the project but .gitignore does not list it, so 'git add .' would publish the CSV files.")
        print("Move it outside the project, or add it first (PowerShell, one line):")
        print(f'    Add-Content .gitignore "`n{folder.name}/"')
        return 1
    today = today or date.today()
    try:
        since = date.fromisoformat(args.since) if args.since else today - timedelta(days=DEFAULT_DAYS)
    except ValueError:
        print(f"--since must look like 2026-11-01, not {args.since!r}")
        return 1
    try:
        repo = load_repo(folder)
    except FileNotFoundError as e:
        print(f"{e}. Download them from the repository into {folder} and run again.")
        return 1
    except (KeyError, ValueError) as e:
        print(f"One of the files does not look like the repository's file (problem: {e}).")
        return 1

    bouts = [(ev, r) for (ev, _), r in repo["results"].items() if ev in repo["events"] and since <= repo["events"][ev] <= today]
    with_results = {ev for ev, _ in bouts}
    no_results = sorted((e for e, d in repo["events"].items() if since <= d <= today and e not in with_results), key=lambda e: repo["events"][e])
    unknown_event = sorted({ev for (ev, _) in repo["results"] if ev not in repo["events"]})
    if not bouts:
        print(f"The CSV files have no fights from {since} to {today}. Is the download older than that, or is --since too late?")
        return 1
    ids = [_id(r["URL"]) for _, r in bouts if _id(r["URL"])]
    engine = read_only(engine or imp.make_engine())
    db = imp.read_db(engine, compare_ids=ids)

    agree = differ = absent = no_winner = broken = side_labels = 0
    compared: set[str] = set()
    by_event: dict[str, list] = {}
    for ev, r in bouts:
        by_event.setdefault(ev, []).append(r)
    print(f"Read {len(repo['results'])} fight results from {folder}; comparing the {len(bouts)} fight(s) from {since} to {today} with your database (read-only).")
    for ev in sorted(by_event, key=lambda e: (repo["events"][e], e)):
        print(f"\n{ev}  ({repo['events'][ev]})  -  {len(by_event[ev])} bout(s) in the CSV")
        for r in by_event[ev]:
            label = r["BOUT"]
            fid = _id(r["URL"])
            by_fighter = repo["stats"].get((ev, label), {})
            if r["OUTCOME"].split("/")[0] not in ("W", "L"):
                if fid in db.fight_ids:
                    differ += 1
                    print(f"   DIFFERS: {label}: the CSV says no winner, but your database has this fight")
                else:
                    no_winner += 1
                    print(f"   no winner (draw or no contest), no rows in your database, as expected: {label}")
                continue
            if fid not in db.fight_ids:
                absent += 1
                print(f"   not in your database: {label}")
                continue
            try:
                diffs, notes = compare_fight(r, by_fighter, repo["events"][ev], fid, db)
            except (CsvProblem, KeyError, ValueError, TypeError) as e:       # one unreadable fight must not stop the whole run
                broken += 1
                why = e if isinstance(e, CsvProblem) else f"could not read this fight's rows ({type(e).__name__}: {e})"
                print(f"   CSV PROBLEM (not compared): {label}: {why}")
                continue
            if diffs:
                differ += 1
                print(f"   DIFFERS: {label}")
                for d in diffs[:14]:
                    print(f"       {d}")
            else:
                agree += 1
                print(f"   agrees on every compared column: {label}")
            if SIDE_NOTE in notes:
                side_labels += 1
            for n in notes:
                if n != SIDE_NOTE:
                    print(f"       note: {n}")
            compared.add(fid)

    if no_results:
        print("\nIn the CSV's event list, but the CSV has NO fight results for them (so nothing here was compared):")
        for e in no_results:
            print(f"   {repo['events'][e]}  {e}")
    if unknown_event:
        print(f"\n{len(unknown_event)} event name(s) in the results file are missing from the event list, so their fights were not compared, for example: {unknown_event[0]}")
    seen_fighters = {fighter: row for (f, fighter), row in db.existing_ff.items() if f in compared}
    bio_diffs = []
    for fid_, row in seen_fighters.items():
        bio, known = repo["bios"].get(fid_), db.fighters.get(fid_)
        if bio is None:
            bio_diffs.append(f"{row['fighter_name']}: not in the CSV's fighter file")
        elif known is not None:
            bio_diffs += [f"{row['fighter_name']} {d}" for d in compare_bio(known, bio)]
    print(f"\nFighter bios: {len(seen_fighters)} fighter(s) checked, {len(bio_diffs)} difference(s)" + (" (bios are refreshed less often than fights)" if bio_diffs else ""))
    for d in bio_diffs[:20]:
        print(f"   {d}")
    if side_labels:
        print(f"\nIn {side_labels} of those fight(s) the stored 'side' (which fighter is row 1) is the other way round from the CSV's winner-first order. Not counted as a difference: "
              "everything else in those fights agrees, and the project chooses fighter A/B from a hash, not from side.")
    print(f"\nSummary: {agree} agree on every compared column, {differ} differ, {broken} unusable in the CSV, {absent} not in your database, {no_winner} with no winner, "
          f"{len(no_results)} event(s) with no results in the CSV.")
    print("Nothing was written to your database.")
    return 1 if (differ or broken or no_results) else 0


if __name__ == "__main__":
    sys.exit(main())
