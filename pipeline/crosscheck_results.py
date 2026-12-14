#!/usr/bin/env python3
"""
crosscheck_results.py - compare the results the daily job read from Wikipedia (the `provisional_results` table) with a second, independent
results file, and say where they differ.

The second file is a plain CSV of fight results (one row per bout) with these columns:
    Date, RedCorner, BlueCorner, Winner, WinnerSide, MethodVictory, Round
(for example the Kaggle file "UFC Events Fight Results 2026"). It is only read from your own computer; nothing is uploaded, stored in the database, or
copied into the repository. It has no fighter ids, so bouts are matched by date and by the two fighters' names, and a match that is not exact is listed
so a person can look at it.

    python pipeline/crosscheck_results.py --csv PATH_TO_CSV

Needs DATABASE_URL (read only). Prints counts and the differences, never a connection string. Exit code 0 when every bout it could compare agrees, 1 otherwise.
"""
from __future__ import annotations

import argparse
import difflib
import itertools
import sys
from datetime import timedelta

import pandas as pd
import sqlalchemy as sa

import upcoming

STRONG = 0.85                  # two names this alike are the same person
LOOSE = 0.70                   # a bout whose two names are this alike is accepted, and listed as a loose match
ONE_EXACT = 0.95               # a fighter whose name is this alike is the same person; with the opponent's name at least HALF_LIKE, the bout is accepted as a loose match
HALF_LIKE = 0.55               # (a card name with extra middle names, such as 'Bruno Gustavo da Silva' for 'Bruno Silva')
FINISHES = ("KO/TKO", "Submission")
REQUIRED = ["Date", "RedCorner", "BlueCorner", "Winner", "WinnerSide", "MethodVictory", "Round"]


def name_sim(x: str, y: str) -> float:
    """How alike two names are, ignoring accents, case, hyphens and the order of the words ('Park Jun-yong' and 'Junyong Park' are close)."""
    a, b = upcoming.norm(x), upcoming.norm(y)
    ta = a.split()
    best = difflib.SequenceMatcher(None, a, b).ratio()
    if 1 < len(ta) <= 3:
        target = b.replace(" ", "")
        for perm in itertools.permutations(ta):
            best = max(best, difflib.SequenceMatcher(None, "".join(perm), target).ratio())
    return best


def method_group(text) -> str:
    """The same four groups the graders use: Decision, KO/TKO (doctor's stoppages and 'could not continue' wins included), Submission, DQ."""
    m = "" if pd.isna(text) else str(text).lower()
    if m.startswith("decision"):
        return "Decision"
    if "submission" in m:
        return "Submission"
    if "dq" in m or "disqualif" in m:
        return "DQ"
    if "ko" in m or "doctor" in m or "retire" in m or "could not continue" in m:
        return "KO/TKO"
    return "Other"


def load_file(path) -> pd.DataFrame:
    df = pd.read_csv(path)
    missing = [c for c in REQUIRED if c not in df.columns]
    if missing:
        raise SystemExit(f"{path} is missing the columns {missing}; this check needs {REQUIRED}.")
    df = df.copy()
    df["Date"] = pd.to_datetime(df.Date, errors="coerce")
    df["void"] = ~df.WinnerSide.isin(["Red", "Blue"])
    df["group"] = df.MethodVictory.map(method_group)
    return df


def our_rows(engine) -> pd.DataFrame:
    """What the daily job stored from Wikipedia, with the card's fighter names."""
    d = pd.read_sql(sa.text("""SELECT p.bout_id, p.event_date, p.winner_side, p.result, p.finish_round, p.voided,
                                      u.fighter_a_name, u.fighter_b_name
                               FROM provisional_results p JOIN upcoming_fights u ON u.bout_id = p.bout_id
                               ORDER BY p.event_date, p.bout_id"""), engine)
    d["event_date"] = pd.to_datetime(d.event_date)
    return d


def _pair_score(x: float, y: float) -> float:
    """How well two fighters' names match as a bout: the weaker name's score, except that one near-exact name with a roughly similar opponent counts as a loose match."""
    lo, hi = min(x, y), max(x, y)
    if lo < LOOSE and hi >= ONE_EXACT and lo >= HALF_LIKE:
        return LOOSE
    return lo


def find_bout(ours, theirs: pd.DataFrame):
    """(row of the file, 'exact' | 'loose', straight) for the bout in the file on the same night (a day either side) with the same two fighters, or None.
    `straight` is True when our first fighter is the file's red corner."""
    day = theirs[(theirs.Date >= ours.event_date - timedelta(days=1)) & (theirs.Date <= ours.event_date + timedelta(days=1))]
    best = None
    for t in day.itertuples():
        s1 = _pair_score(name_sim(ours.fighter_a_name, t.RedCorner), name_sim(ours.fighter_b_name, t.BlueCorner))
        s2 = _pair_score(name_sim(ours.fighter_a_name, t.BlueCorner), name_sim(ours.fighter_b_name, t.RedCorner))
        score = max(s1, s2)
        if best is None or score > best[0]:
            best = (score, t, s1 >= s2)
    if best is None or best[0] < LOOSE:
        return None
    return best[1], ("exact" if best[0] >= STRONG else "loose"), best[2]


def compare(ours: pd.DataFrame, theirs: pd.DataFrame) -> dict:
    """{'agree': n, 'differ': [text], 'not_found': [text], 'loose': [text]} for every bout we stored."""
    out = {"agree": 0, "differ": [], "not_found": [], "loose": []}
    for o in ours.itertuples():
        label = f"{o.event_date:%Y-%m-%d} {o.fighter_a_name} vs {o.fighter_b_name}"
        hit = find_bout(o, theirs)
        if hit is None:
            out["not_found"].append(label)
            continue
        t, how, straight = hit
        if how == "loose":
            out["loose"].append(f"{label}  <->  {t.RedCorner} vs {t.BlueCorner}")
        problems = []
        if bool(o.voided) != bool(t.void):
            problems.append(f"Wikipedia says {'no winner' if o.voided else 'a winner'}, the file says {'no winner (' + str(t.WinnerSide) + ')' if t.void else 'a winner'}")
        elif not o.voided:
            ours_winner = o.fighter_a_name if o.winner_side == "a" else o.fighter_b_name
            file_side_is_our_a = (t.WinnerSide == "Red") == straight           # the file's winner, as our side 'a' or 'b'
            if file_side_is_our_a != (o.winner_side == "a"):
                problems.append(f"winner: Wikipedia {ours_winner}, file {t.Winner}")
            og = "Decision" if str(o.result).startswith("Decision") else ("KO/TKO" if o.result in ("KO/TKO", "TKO - Doctor's Stoppage") else o.result)
            if og != t.group:
                problems.append(f"method: Wikipedia {o.result}, file {t.MethodVictory}")
            elif og in FINISHES and pd.notna(o.finish_round) and pd.notna(t.Round) and int(o.finish_round) != int(t.Round):
                problems.append(f"round: Wikipedia {int(o.finish_round)}, file {int(t.Round)}")
        if problems:
            out["differ"].append(f"{label}: " + "; ".join(problems))
        else:
            out["agree"] += 1
    return out


def report(res: dict) -> list[str]:
    n = res["agree"] + len(res["differ"]) + len(res["not_found"])
    lines = [f"Compared {n} Wikipedia result(s) with the file: {res['agree']} agree, {len(res['differ'])} differ, {len(res['not_found'])} not found in the file."]
    if res["loose"]:
        lines.append(f"{len(res['loose'])} matched on similar (not identical) names; check these pairs are the same bout:")
        lines += [f"  {x}" for x in res["loose"]]
    if res["differ"]:
        lines.append("Differences:")
        lines += [f"  {x}" for x in res["differ"]]
    if res["not_found"]:
        lines.append("Not found in the file (a different spelling, another date, or not in it):")
        lines += [f"  {x}" for x in res["not_found"]]
    if not res["differ"] and not res["not_found"]:
        lines.append("Every bout agrees.")
    return lines


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Compare the Wikipedia results with a second results file")
    ap.add_argument("--csv", required=True, help="the results file (CSV)")
    args = ap.parse_args(argv)
    import model_v2
    engine = model_v2.make_engine()
    if not sa.inspect(engine).has_table("provisional_results"):
        print("There is no provisional_results table yet: the daily job has not used the Wikipedia fallback.")
        return 0
    ours = our_rows(engine)
    if ours.empty:
        print("No Wikipedia results are stored, so there is nothing to compare.")
        return 0
    res = compare(ours, load_file(args.csv))
    print("\n".join(report(res)))
    return 0 if not res["differ"] and not res["not_found"] else 1


if __name__ == "__main__":
    sys.exit(main())
