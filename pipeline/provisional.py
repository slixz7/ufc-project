"""
Provisional results: how a past bout ended, read from Wikipedia, for when the fights dataset (Kaggle) cannot be downloaded.

WHAT IT IS FOR. The daily job grades locked picks against the `fights` table, which only the Kaggle dataset fills. If that dataset
goes away (it did, in December 2026), no pick can be graded and the live record stops. This module keeps grading going from the
event pages on Wikipedia, which already supply the fight cards.

WHAT IT IS NOT. It writes ONLY to its own table, `provisional_results`. It never writes to `fights` or `fighter_fights`, so the
fighter statistics, the model's features and the backtest are untouched; they stay as of the last real data. Strikes, takedowns,
control time and the like are not on Wikipedia, so they are not guessed.

HOW GRADING USES IT. The graders (model_v2 grade, model_distance grade, bout_results record) ask for `extra_rows`, which looks like
two `fights JOIN fighter_fights` rows per bout, and for `void_ids` (draws and no contests). Two safeguards:
  - a provisional night never counts as "the dataset has that night but not this bout" (that rule marks a bout as cancelled, for good),
    so a bout Wikipedia has not listed yet stays waiting instead of being closed by mistake;
  - when the real dataset later includes the bout, `reconcile` compares the two winners and reports any disagreement.

    python pipeline/provisional.py fetch [--today D]
"""
from __future__ import annotations

import argparse
import difflib
import logging
import re
import sys
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import sqlalchemy as sa
from bs4 import BeautifulSoup

import upcoming

log = logging.getLogger("provisional")

LOOKBACK_DAYS = 30                       # only recent nights are read from Wikipedia; older ones are the dataset's business
SOURCE = "wikipedia"
DDL = """CREATE TABLE IF NOT EXISTS provisional_results (
    bout_id TEXT PRIMARY KEY, event_date DATE, event_name TEXT, winner_side TEXT, result TEXT, finish_round INTEGER, finish_time TEXT,
    voided BOOLEAN NOT NULL DEFAULT FALSE, source TEXT, recorded_at TIMESTAMPTZ)"""
WIN_SEPARATORS = {"def.", "def", "defeated"}
DRAW_SEPARATORS = {"vs.", "vs", "v.", "draw"}
MATCH_CUTOFF = 0.85


def ensure_table(engine) -> None:
    with engine.begin() as conn:
        conn.exec_driver_sql(DDL)


# ----------------------------------------------------------------------------------------------
# reading a Wikipedia event page
# ----------------------------------------------------------------------------------------------
def _clean(t: str) -> str:
    import unicodedata
    t = unicodedata.normalize("NFKC", str(t)).replace("\xa0", " ")
    t = re.sub(r"\[[^\]]{0,12}\]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _fighter(text: str) -> str:
    return re.sub(r"\s*\((?:c|ic)\)", "", text, flags=re.I).strip()


def normalize_method(raw: str):
    """Wikipedia's method text -> (result, voided). `result` uses the same words as fights.result; None when the method is not understood.
    A draw or a no contest has no winner and is voided, as the dataset leaves those fights out."""
    m = _clean(raw).lower()
    if not m:
        return None, False
    if m.startswith("draw") or "no contest" in m or m.startswith("nc") or "overturned" in m:
        return None, True
    if "decision" in m:
        kind = next((k for k in ("unanimous", "split", "majority") if k in m), None)
        return ("Decision - " + kind.capitalize()) if kind else "Decision", False
    if "disqualif" in m or m.startswith("dq"):
        return "DQ", False
    if "submission" in m or m.startswith("sub"):
        return "Submission", False
    if "doctor" in m:
        return "TKO - Doctor's Stoppage", False
    if "ko" in m or "tko" in m or "retire" in m or "corner" in m:
        return "KO/TKO", False
    return None, False


WIKI_API = "https://en.wikipedia.org/w/api.php"


def wiki_html(title: str, session) -> str:
    """The rendered HTML of a Wikipedia page (redirects followed). Raises if the page is missing or the request fails."""
    from auto_common import UA
    r = session.get(WIKI_API, params={"action": "parse", "page": title, "prop": "text", "format": "json", "formatversion": 2,
                                      "redirects": 1, "disableeditsection": 1}, headers={"User-Agent": UA}, timeout=30)
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(f"Wikipedia: {j['error'].get('info', 'unknown error')} ({title})")
    return j["parse"]["text"]


def parse_results(html: str) -> list[dict]:
    """Result rows of an event page: [{'winner', 'loser', 'method_raw', 'round', 'time', 'draw'}]. For a draw or no contest 'winner' and 'loser' are just
    the two fighters in listed order. A row counts only if it has a separator cell ('def.' or 'vs.') and a method after the second fighter."""
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            texts = [_clean(c.get_text(" ", strip=True)) for c in tr.find_all(["td", "th"])]
            if len(texts) < 5:
                continue
            sep = next((i for i, t in enumerate(texts) if t.lower() in WIN_SEPARATORS | DRAW_SEPARATORS), None)
            if sep is None or sep < 1 or sep + 2 >= len(texts):
                continue
            a, b = _fighter(texts[sep - 1]), _fighter(texts[sep + 1])
            if not a or not b or a.lower() in {"tba", "tbd"} or b.lower() in {"tba", "tbd"}:
                continue
            rest = [t for t in texts[sep + 2:] if t]
            if not rest:
                continue
            method_raw = rest[0]
            rnd = next((int(t) for t in rest[1:] if re.fullmatch(r"\d", t)), None)
            tm = next((t for t in rest[1:] if re.fullmatch(r"\d{1,2}:\d{2}", t)), None)
            is_win_sep = texts[sep].lower() in WIN_SEPARATORS
            result, void = normalize_method(method_raw)
            if is_win_sep and void is False and result is None:
                continue                                           # a winner row whose method we cannot read: left for the dataset
            if not is_win_sep and not void:
                continue                                           # a 'vs.' row that is not a draw or no contest is an upcoming bout, not a result
            key = frozenset([a.lower(), b.lower()])
            if key in seen:
                continue
            seen.add(key)
            out.append({"winner": a, "loser": b, "method_raw": method_raw, "result": result, "round": rnd, "time": tm, "draw": void})
    return out


# ----------------------------------------------------------------------------------------------
# putting the rows on the card's bouts
# ----------------------------------------------------------------------------------------------
def _sim(x: str, y: str) -> float:
    return difflib.SequenceMatcher(None, upcoming.norm(x), upcoming.norm(y)).ratio()


def match_bout(row: dict, bouts: pd.DataFrame):
    """(bout, winner_side) for the card bout whose two fighters are this row's two fighters, or None. winner_side is 'a'/'b', or None for a draw."""
    best = None
    for b in bouts.itertuples():
        straight = min(_sim(row["winner"], b.fighter_a_name), _sim(row["loser"], b.fighter_b_name))
        crossed = min(_sim(row["winner"], b.fighter_b_name), _sim(row["loser"], b.fighter_a_name))
        score, side = (straight, "a") if straight >= crossed else (crossed, "b")
        if score >= MATCH_CUTOFF and (best is None or score > best[0]):
            best = (score, b, side)
    if best is None:
        return None
    return best[1], (None if row["draw"] else best[2])


def rows_for_event(parsed: list[dict], bouts: pd.DataFrame, event_name: str, event_date) -> tuple[list[dict], int]:
    """The provisional_results rows for one night, and how many parsed rows matched no bout on the card."""
    now = datetime.now(timezone.utc)
    rows, used, unmatched = [], set(), 0
    for p in parsed:
        hit = match_bout(p, bouts[~bouts.bout_id.isin(used)])
        if hit is None:
            unmatched += 1
            continue
        b, side = hit
        used.add(b.bout_id)
        rows.append({"bout_id": b.bout_id, "event_date": event_date, "event_name": event_name, "winner_side": side, "result": p["result"],
                     "finish_round": p["round"] if p["result"] in ("KO/TKO", "Submission", "TKO - Doctor's Stoppage") else None,
                     "finish_time": p["time"], "voided": bool(p["draw"]), "source": SOURCE, "recorded_at": now})
    return rows, unmatched


def pending_events(engine, today: date) -> pd.DataFrame:
    """Recent past nights with at least one scheduled bout that has no provisional result and no recorded outcome yet."""
    ensure_table(engine)
    has_bout_results = sa.inspect(engine).has_table("bout_results")
    recorded = "AND NOT EXISTS (SELECT 1 FROM bout_results r WHERE r.bout_id = u.bout_id)" if has_bout_results else ""
    return pd.read_sql(sa.text(f"""SELECT u.bout_id, u.event_name, u.event_date, u.fighter_a_name, u.fighter_b_name, u.fighter_a_url, u.fighter_b_url
                                   FROM upcoming_fights u
                                   WHERE u.status = 'scheduled' AND u.event_date < :t AND u.event_date >= :since
                                     AND NOT EXISTS (SELECT 1 FROM provisional_results p WHERE p.bout_id = u.bout_id) {recorded}
                                   ORDER BY u.event_date, u.bout_id"""), engine,
                       params={"t": today, "since": today - timedelta(days=LOOKBACK_DAYS)})


def fetch_and_store(engine, today: date, fetch_html) -> dict:
    """Read each pending night's Wikipedia page and store what it lists. `fetch_html(title)` returns the page's HTML (raises if it cannot).
    Returns {'events': n_read, 'stored': n_bouts, 'voided': n, 'unreadable': [names], 'nothing_yet': [names], 'unmatched': n}."""
    pend = pending_events(engine, today)
    summary = {"events": 0, "stored": 0, "voided": 0, "unreadable": [], "nothing_yet": [], "unmatched": 0}
    for (name, when), bouts in pend.groupby(["event_name", "event_date"], sort=True):
        try:
            html = fetch_html(name)
        except Exception as exc:                                    # one unreadable page must not stop the others
            log.warning("Could not read the Wikipedia page for %s: %s: %s", name, type(exc).__name__, exc)
            summary["unreadable"].append(name)
            continue
        summary["events"] += 1
        rows, unmatched = rows_for_event(parse_results(html), bouts.reset_index(drop=True), name, when)
        summary["unmatched"] += unmatched
        if not rows:
            summary["nothing_yet"].append(name)
            continue
        with engine.begin() as conn:
            pd.DataFrame(rows).to_sql("provisional_results", conn, if_exists="append", index=False, method="multi", chunksize=200)
        summary["stored"] += len(rows)
        summary["voided"] += sum(r["voided"] for r in rows)
    return summary


# ----------------------------------------------------------------------------------------------
# what the graders read
# ----------------------------------------------------------------------------------------------
COLUMNS = ["fight_url", "event_date", "result", "finish_round", "fighter_url", "fighter_name", "won"]


def extra_rows(conn) -> pd.DataFrame:
    """Two rows per decided bout in the shape of `fights JOIN fighter_fights` (the card's own fighter ids and names), for the graders to append
    to the real rows. Empty when the table does not exist or holds nothing."""
    empty = pd.DataFrame({c: pd.Series(dtype="object") for c in COLUMNS})
    if not sa.inspect(conn).has_table("provisional_results"):
        return empty
    d = pd.read_sql(sa.text("""SELECT p.bout_id, p.event_date, p.winner_side, p.result, p.finish_round,
                                      u.fighter_a_url, u.fighter_a_name, u.fighter_b_url, u.fighter_b_name
                               FROM provisional_results p JOIN upcoming_fights u ON u.bout_id = p.bout_id
                               WHERE NOT p.voided AND p.winner_side IN ('a', 'b')"""), conn)
    if d.empty:
        return empty
    rows = []
    for r in d.itertuples():
        for side, url, name in (("a", r.fighter_a_url, r.fighter_a_name), ("b", r.fighter_b_url, r.fighter_b_name)):
            rows.append({"fight_url": f"wiki:{r.bout_id}", "event_date": pd.Timestamp(r.event_date), "result": r.result,
                         "finish_round": r.finish_round, "fighter_url": url, "fighter_name": name, "won": int(r.winner_side == side)})
    return pd.DataFrame(rows, columns=COLUMNS)


def void_ids(conn) -> set:
    """Bouts Wikipedia lists as a draw or no contest."""
    if not sa.inspect(conn).has_table("provisional_results"):
        return set()
    return {r[0] for r in conn.execute(sa.text("SELECT bout_id FROM provisional_results WHERE voided"))}


# ----------------------------------------------------------------------------------------------
# checking Wikipedia's answers against the real dataset once it has the fights
# ----------------------------------------------------------------------------------------------
def reconcile(engine) -> dict:
    """For provisional bouts the real dataset now also has: {'confirmed': n, 'disagree': [text], 'waiting': n}. A disagreement is a real problem
    (a pick may have been graded on the wrong winner)."""
    out = {"confirmed": 0, "disagree": [], "waiting": 0}
    if not sa.inspect(engine).has_table("provisional_results"):
        return out
    import model_distance                                           # match_fight lives with the goes-the-distance grader
    prov = pd.read_sql(sa.text("""SELECT p.bout_id, p.event_date, p.winner_side, p.voided, u.fighter_a_name, u.fighter_a_url, u.fighter_b_name, u.fighter_b_url
                                  FROM provisional_results p JOIN upcoming_fights u ON u.bout_id = p.bout_id"""), engine)
    if prov.empty:
        return out
    fights = pd.read_sql(sa.text("""SELECT f.fight_url, f.event_date, ff.fighter_url, ff.fighter_name, ff.won
                                    FROM fights f JOIN fighter_fights ff ON ff.fight_url = f.fight_url"""), engine)
    fights["event_date"] = pd.to_datetime(fights.event_date)
    for r in prov.itertuples():
        d = pd.Timestamp(r.event_date)
        win = fights[(fights.event_date >= d - pd.Timedelta(days=1)) & (fights.event_date <= d + pd.Timedelta(days=1))]
        fu = model_distance.match_fight(win, r.fighter_a_url, r.fighter_b_url, r.fighter_a_name, r.fighter_b_name)
        if fu is None:
            out["waiting"] += 1
            continue
        g = win[win.fight_url == fu]
        won = g[g.won == 1]
        if r.voided:
            if len(won):
                out["disagree"].append(f"{r.fighter_a_name} vs {r.fighter_b_name}: Wikipedia said draw or no contest, the dataset has a winner ({won.fighter_name.iloc[0]})")
            else:
                out["confirmed"] += 1
            continue
        real_a = bool(len(won)) and (str(won.fighter_url.iloc[0]) == str(r.fighter_a_url) or (str(r.fighter_a_url).startswith("new:") and _sim(won.fighter_name.iloc[0], r.fighter_a_name) >= MATCH_CUTOFF))
        real_b = bool(len(won)) and (str(won.fighter_url.iloc[0]) == str(r.fighter_b_url) or (str(r.fighter_b_url).startswith("new:") and _sim(won.fighter_name.iloc[0], r.fighter_b_name) >= MATCH_CUTOFF))
        real_side = "a" if real_a else ("b" if real_b else None)
        if real_side == r.winner_side:
            out["confirmed"] += 1
        else:
            who = r.fighter_a_name if r.winner_side == "a" else r.fighter_b_name
            out["disagree"].append(f"{r.fighter_a_name} vs {r.fighter_b_name}: Wikipedia said {who} won, the dataset says {won.fighter_name.iloc[0] if len(won) else 'no winner'}")
    return out


def summary_line(s: dict) -> str:
    """One report line for a fetch summary."""
    bits = [f"{s['stored']} bout result(s) stored from {s['events']} Wikipedia event page(s)"]
    if s["voided"]:
        bits.append(f"{s['voided']} of them a draw or no contest")
    if s["nothing_yet"]:
        bits.append("no results listed yet for: " + ", ".join(s["nothing_yet"]))
    if s["unreadable"]:
        bits.append("could not read: " + ", ".join(s["unreadable"]))
    if s["unmatched"]:
        bits.append(f"{s['unmatched']} listed result(s) matched no bout on the saved card")
    return "; ".join(bits)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read recent results from Wikipedia into provisional_results")
    ap.add_argument("command", choices=["fetch"])
    ap.add_argument("--today", help="(testing only) pretend today is YYYY-MM-DD")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    import requests
    import model_v2
    session = requests.Session()
    s = fetch_and_store(model_v2.make_engine(), date.fromisoformat(args.today) if args.today else date.today(), lambda title: wiki_html(title, session))
    print(summary_line(s))
    return 0


if __name__ == "__main__":
    sys.exit(main())
