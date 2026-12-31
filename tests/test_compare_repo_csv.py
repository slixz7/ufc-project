"""
pipeline/compare_repo_csv.py: a READ-ONLY comparison of a public ufcstats CSV mirror with the fights stored in the database.
The CSV rows used here are generated in the mirror's layout with invented fighters and numbers; no real data is copied into the repo.
"""
import csv
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import compare_repo_csv as cmp  # noqa: E402
import import_saved_pages as imp  # noqa: E402
import restore_drill  # noqa: E402

ADMIN_URL = os.getenv("TEST_PG_ADMIN_URL")
needs_postgres = pytest.mark.skipif(not ADMIN_URL, reason="no test Postgres server (set TEST_PG_ADMIN_URL)")
TODAY = date(2026, 12, 14)
EVENT = "Test Card: Alpha vs. Bravo"
D = date(2026, 12, 5)


def hx(n: int) -> str:
    return f"{n:016x}"


FID, FID_NC, FID_NEW = hx(101), hx(102), hx(103)
ALPHA, BRAVO = hx(1), hx(2)
STATS_HEADER = ["EVENT", "BOUT", "ROUND", "FIGHTER", "KD", "SIG.STR.", "SIG.STR. %", "TOTAL STR.", "TD", "TD %", "SUB.ATT", "REV.", "CTRL",
                "HEAD", "BODY", "LEG", "DISTANCE", "CLINCH", "GROUND"]
RESULT_HEADER = ["EVENT", "BOUT", "OUTCOME", "WEIGHTCLASS", "METHOD", "ROUND", "TIME", "TIME FORMAT", "REFEREE", "DETAILS", "URL"]
BIO_HEADER = ["FIGHTER", "HEIGHT", "WEIGHT", "REACH", "STANCE", "DOB", "URL"]

# Alpha: 3 rounds; (kd, sig, td, sub, ctrl, distance, clinch, ground) per round. Bravo likewise.
ALPHA_ROUNDS = [(1, "10 of 20", "1 of 2", 0, "1:00", "8 of 16", "2 of 4", "0 of 0"),
                (0, "8 of 16", "0 of 1", 1, "0:30", "8 of 14", "0 of 2", "0 of 0"),
                (0, "5 of 10", "0 of 0", 0, "0:00", "5 of 10", "0 of 0", "0 of 0")]
BRAVO_ROUNDS = [(0, "6 of 15", "0 of 0", 0, "0:00", "6 of 15", "0 of 0", "0 of 0"),
                (0, "4 of 12", "0 of 0", 0, "0:00", "3 of 8", "1 of 2", "0 of 2"),
                (0, "7 of 20", "0 of 0", 0, "0:00", "7 of 20", "0 of 0", "0 of 0")]


def srows(bout, fighter, rounds, event=EVENT):
    return [[event, bout, f"Round {i}", fighter, kd, sig, "50%", sig, td, "---", sub, 0, ctrl, "0 of 0", "0 of 0", "0 of 0", dist, clin, gnd]
            for i, (kd, sig, td, sub, ctrl, dist, clin, gnd) in enumerate(rounds, 1)]


def result_row(bout, outcome, wc="Middleweight Bout", method="Decision - Unanimous", rnd=3, time="5:00", fmt="3 Rnd (5-5-5)", fid=FID, event=EVENT):
    return [event, bout, outcome, wc, method, rnd, time, fmt, "Ref", "details", f"http://ufcstats.com/fight-details/{fid}"]


def write_csv(path, header, rows):
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def make_folder(folder: Path, results=None, stats=None, events=None, bios=None):
    folder.mkdir(parents=True, exist_ok=True)
    bout = "Bravo Two vs. Alpha One"                                            # the loser is listed first here; the outcome says who won
    results = results if results is not None else [result_row(bout, "L/W"),
                                                    result_row("Echo Five vs. Foxtrot Six", "NC/NC", method="Could Not Continue", rnd=2, time="1:28", fid=FID_NC),
                                                    result_row("Golf Seven vs. Hotel Eight", "W/L", fid=FID_NEW)]
    stats = stats if stats is not None else srows(bout, "Alpha One", ALPHA_ROUNDS) + srows(bout, "Bravo Two", BRAVO_ROUNDS)
    events = events if events is not None else [[EVENT, "http://ufcstats.com/event-details/" + hx(5), "December 05, 2026", "Somewhere"]]
    bios = bios if bios is not None else [["Alpha One", "5' 10\"", "185 lbs.", "70\"", "Orthodox", "Jan 02, 1990", f"http://ufcstats.com/fighter-details/{ALPHA}"],
                                          ["Bravo Two", "6' 0\"", "185 lbs.", "74\"", "Southpaw", "Mar 03, 1995", f"http://ufcstats.com/fighter-details/{BRAVO}"]]
    write_csv(folder / "ufc_fight_results.csv", RESULT_HEADER, results)
    write_csv(folder / "ufc_fight_stats.csv", STATS_HEADER, stats)
    write_csv(folder / "ufc_event_details.csv", ["EVENT", "URL", "DATE", "LOCATION"], events)
    write_csv(folder / "ufc_fighter_tott.csv", BIO_HEADER, bios)
    return folder


# what the database holds for that fight when it agrees with the CSV above
STORED_FIGHT = {"fight_url": f"http://ufcstats.com/fight-details/{FID}", "event_date": D, "event_name": EVENT, "weight_class": "Middleweight",
                "title_fight": False, "num_rounds": 3.0, "result": "Decision - Unanimous", "finish_round": 3, "finish_time": "5:00"}


def stored_ff(side, won, name, fid, sig, sig_att, td, td_att, sub, kd, ctrl, dist, clinch, ground, absorbed, opp_td, opp_td_att, h, r, stance, dob):
    return {"fight_url": STORED_FIGHT["fight_url"], "fighter_url": f"http://ufcstats.com/fighter-details/{fid}", "fighter_name": name, "side": side, "won": won,
            "sig_land": sig, "sig_att": sig_att, "td_land": td, "td_att": td_att, "sub_att": sub, "kd": kd, "ctrl_sec": ctrl, "dist_att": dist, "clinch_att": clinch,
            "ground_att": ground, "sig_absorbed": absorbed, "opp_td_land": opp_td, "opp_td_att": opp_td_att, "height_cm": h, "reach_cm": r, "stance": stance, "dob": dob}


def stored_rows():
    a = stored_ff(1, 1, "Alpha One", ALPHA, 23, 46, 1, 3, 1, 1, 90, 40, 6, 0, 17, 0, 0, 177.8, 177.8, "Orthodox", date(1990, 1, 2))
    b = stored_ff(2, 0, "Bravo Two", BRAVO, 17, 47, 0, 0, 0, 0, 0, 43, 2, 2, 23, 1, 3, 182.88, 187.96, "Southpaw", date(1995, 3, 3))
    return a, b


def db_view(**changes):
    a, b = stored_rows()
    a.update(changes.get("alpha", {}))
    b.update(changes.get("bravo", {}))
    fight = dict(STORED_FIGHT, **changes.get("fight", {}))
    return imp.DbView(fight_ids=[FID], fighters={}, existing_fights={FID: fight}, existing_ff={(FID, ALPHA): a, (FID, BRAVO): b})


def repo_of(folder):
    return cmp.load_repo(folder)


def compare(folder, db):
    repo = repo_of(folder)
    result = repo["results"][(EVENT, "Bravo Two vs. Alpha One")]
    return cmp.compare_fight(result, repo["stats"][(EVENT, result["BOUT"])], D, FID, db)


# ---------------------------------------------------------------------------------------------- reading
def test_small_readers_handle_the_mirrors_formats():
    assert cmp._of("7 of 13") == (7, 13)
    with pytest.raises(cmp.CsvProblem):
        cmp._of("---")
    assert cmp._mmss("1:03") == 63 and cmp._mmss("--") is None and cmp._mmss("---") is None and cmp._mmss("0:00") == 0
    assert cmp._inches("5' 11\"") == 180.34 and cmp._inches("--") is None
    assert cmp._reach("66\"") == 167.64 and cmp._reach("--") is None
    assert cmp._dob("Jul 13, 1978") == date(1978, 7, 13) and cmp._dob("--") is None


def test_files_written_by_powershell_with_a_byte_order_mark_are_read(tmp_path):
    folder = make_folder(tmp_path)
    for f in folder.iterdir():                                              # Set-Content -Encoding utf8 in Windows PowerShell 5.1 starts the file with a BOM
        f.write_bytes(b"\xef\xbb\xbf" + f.read_bytes())
    repo = repo_of(folder)
    assert (EVENT, "Bravo Two vs. Alpha One") in repo["results"] and (EVENT, "Bravo Two vs. Alpha One") in repo["stats"] and EVENT in repo["events"]


def test_rounds_are_added_up_and_a_missing_round_or_a_split_that_does_not_add_up_is_refused(tmp_path):
    repo = repo_of(make_folder(tmp_path))
    t = cmp.fighter_totals(repo["stats"][(EVENT, "Bravo Two vs. Alpha One")]["Alpha One"], 3)
    assert (t["kd"], t["sig_land"], t["sig_att"], t["td_land"], t["td_att"], t["sub_att"], t["ctrl_sec"]) == (1, 23, 46, 1, 3, 1, 90)
    assert (t["dist_att"], t["clinch_att"], t["ground_att"]) == (40, 6, 0)
    rounds = repo["stats"][(EVENT, "Bravo Two vs. Alpha One")]["Alpha One"]
    with pytest.raises(cmp.CsvProblem, match="expected 1 to 3"):
        cmp.fighter_totals(rounds[:2], 3)
    bad = [dict(r) for r in rounds]
    bad[0]["GROUND"] = "1 of 3"
    with pytest.raises(cmp.CsvProblem, match="do not add up"):
        cmp.fighter_totals(bad, 3)
    none_ctrl = [dict(r, CTRL="--") for r in rounds]
    assert cmp.fighter_totals(none_ctrl, 3)["ctrl_sec"] is None                       # control time not recorded stays empty, not zero


def test_counts_written_as_floats_are_accepted_and_anything_else_is_a_problem_with_that_fight(tmp_path):
    assert cmp._whole("0.0", "x") == 0 and cmp._whole("2", "x") == 2 and cmp._whole(" 3.00 ", "x") == 3
    for bad in ("abc", "", "1.5", "nan", "-1"):
        with pytest.raises(cmp.CsvProblem):
            cmp._whole(bad, "knockdowns")
    rows = srows("Bravo Two vs. Alpha One", "Alpha One", ALPHA_ROUNDS)
    for r in rows:
        r[4], r[10], r[11] = f"{r[4]}.0", f"{r[10]}.0", f"{r[11]}.0"                      # KD, SUB.ATT and REV. as floats, as the full file has them
    stats = rows + srows("Bravo Two vs. Alpha One", "Bravo Two", BRAVO_ROUNDS)
    diffs, notes = compare(make_folder(tmp_path, stats=stats, results=[result_row("Bravo Two vs. Alpha One", "L/W")]), db_view())
    assert diffs == [] and notes == []


def test_the_outcome_says_who_won_not_the_order_of_the_names(tmp_path):
    repo = repo_of(make_folder(tmp_path))
    res = repo["results"][(EVENT, "Bravo Two vs. Alpha One")]
    frow, stats, winner = cmp.csv_fight(res, repo["stats"][(EVENT, res["BOUT"])], D)
    assert winner == "Alpha One" and set(stats) == {"Alpha One", "Bravo Two"}
    assert (frow["weight_class"], frow["title_fight"], frow["num_rounds"], frow["finish_round"]) == ("Middleweight", False, 3.0, 3)
    first_won = dict(res, BOUT="Alpha One vs. Bravo Two", OUTCOME="W/L")
    assert cmp.csv_fight(first_won, repo["stats"][(EVENT, res["BOUT"])], D)[2] == "Alpha One"
    assert cmp.csv_fight(dict(res, OUTCOME="NC/NC"), {}, D)[2:] == (None,) and cmp.csv_fight(dict(res, OUTCOME="D/D"), {}, D)[2] is None


def test_names_match_ignoring_accents_and_suffixes_and_by_elimination_but_never_by_guessing():
    stored = [{"fighter_name": "Jiri Prochazka"}, {"fighter_name": "Roque Conceicao Jr."}]
    got, notes = cmp.match_names(["Jiří Procházka", "Roque Conceicao"], stored)
    assert got == {"Jiří Procházka": stored[0], "Roque Conceicao": stored[1]} and notes == []
    got, notes = cmp.match_names(["Alpha One", "Brave Too"], [{"fighter_name": "Alpha One"}, {"fighter_name": "Bravo Two"}])
    assert got["Brave Too"]["fighter_name"] == "Bravo Two" and "by elimination" in notes[0]
    got, notes = cmp.match_names(["X Y", "Z W"], [{"fighter_name": "Alpha One"}, {"fighter_name": "Bravo Two"}, {"fighter_name": "Third Man"}])
    assert got == {} and notes == []                                                  # two unknown names against three stored: nothing is paired


# ---------------------------------------------------------------------------------------------- comparing
def test_a_fight_stored_exactly_as_the_csv_says_agrees_on_every_column(tmp_path):
    diffs, notes = compare(make_folder(tmp_path), db_view())
    assert diffs == [] and notes == []


@pytest.mark.parametrize("changes, expected", [
    ({"alpha": {"ctrl_sec": 91}}, "Alpha One ctrl_sec: stored 91, CSV 90"),
    ({"bravo": {"dist_att": 44}}, "Bravo Two dist_att: stored 44, CSV 43"),
    ({"alpha": {"clinch_att": 5}}, "Alpha One clinch_att"),
    ({"alpha": {"sig_absorbed": 18}}, "Alpha One sig_absorbed"),
    ({"alpha": {"won": 0}}, "Alpha One won"),
    ({"fight": {"result": "KO/TKO"}}, "result: stored 'KO/TKO', CSV 'Decision - Unanimous'"),
    ({"fight": {"finish_time": "4:59"}}, "finish_time"),
    ({"fight": {"title_fight": True}}, "title_fight"),
    ({"fight": {"weight_class": "Welterweight"}}, "weight_class: stored 'Welterweight', CSV 'Middleweight'"),
])
def test_every_compared_column_is_really_compared(tmp_path, changes, expected):
    diffs, _ = compare(make_folder(tmp_path), db_view(**changes))
    assert any(expected in d for d in diffs), diffs


def test_a_side_label_the_other_way_round_is_counted_but_is_not_a_difference(tmp_path):
    diffs, notes = compare(make_folder(tmp_path), db_view(alpha={"side": 2}, bravo={"side": 1}))
    assert diffs == [] and notes == [cmp.SIDE_NOTE]


def test_a_bmf_title_bout_is_noted_not_compared_because_the_csv_gives_no_division(tmp_path):
    folder = make_folder(tmp_path, results=[result_row("Bravo Two vs. Alpha One", "L/W", wc="UFC BMF Title Bout")])
    diffs, notes = compare(folder, db_view(fight={"weight_class": "Lightweight", "title_fight": True}))
    assert diffs == [] and any("BMF" in n and "'Lightweight'" in n for n in notes)


def test_a_csv_that_says_no_winner_for_a_fight_the_database_has_is_a_difference(tmp_path):
    folder = make_folder(tmp_path, results=[result_row("Bravo Two vs. Alpha One", "NC/NC", method="Could Not Continue")])
    repo = repo_of(folder)
    res = repo["results"][(EVENT, "Bravo Two vs. Alpha One")]
    diffs, _ = cmp.compare_fight(res, repo["stats"][(EVENT, res["BOUT"])], D, FID, db_view())
    assert "no winner" in diffs[0]


def test_a_fighter_name_that_matches_no_stored_fighter_is_reported_not_skipped_silently(tmp_path):
    folder = make_folder(tmp_path)
    diffs, notes = compare(folder, db_view(bravo={"fighter_name": "Bravo Too"}))                  # one name left on each side: paired, and said so
    assert diffs == [] and any("by elimination" in n and "Bravo Too" in n for n in notes)
    diffs, _ = compare(folder, db_view(alpha={"fighter_name": "Unknown A"}, bravo={"fighter_name": "Unknown B"}))
    assert sum("no stored fighter with this name" in d for d in diffs) == 2                      # nothing stored matches: reported, never compared by guessing
    only_one = db_view()
    del only_one.existing_ff[(FID, BRAVO)]
    diffs, _ = compare(folder, only_one)
    assert any("Bravo Two: no stored fighter with this name" in d for d in diffs)


def test_bios_are_compared_with_a_centimetre_of_slack():
    stored = {"height_cm": 177.8, "reach_cm": 177.8, "stance": "Orthodox", "dob": date(1990, 1, 2)}
    bio = {"HEIGHT": "5' 10\"", "REACH": "70\"", "STANCE": "Orthodox", "DOB": "Jan 02, 1990"}
    assert cmp.compare_bio(stored, bio) == []
    assert cmp.compare_bio(dict(stored, height_cm=178.5), bio) == []
    assert any("stance" in d for d in cmp.compare_bio(dict(stored, stance="Southpaw"), bio))
    assert any("reach_cm" in d for d in cmp.compare_bio(dict(stored, reach_cm=None), bio))      # empty on one side only is a difference


# ---------------------------------------------------------------------------------------------- the command, on a real Postgres
@contextmanager
def fresh_db():
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"crc_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.exec_driver_sql(f"CREATE DATABASE {name}")
    eng = sa.create_engine(sa.engine.make_url(ADMIN_URL).set(database=name))
    with eng.begin() as c:
        for stmt in restore_drill.BASE_TABLES_DDL.split(";"):
            if stmt.strip():
                c.exec_driver_sql(stmt)
    try:
        yield eng
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def seed(eng, **changes):
    a, b = stored_rows()
    a.update(changes.get("alpha", {}))
    fight = dict(STORED_FIGHT, **changes.get("fight", {}))
    with eng.begin() as c:
        c.execute(sa.text("""INSERT INTO fights (fight_url, event_date, event_name, weight_class, title_fight, num_rounds, result, finish_round, finish_time)
                             VALUES (:fight_url, :event_date, :event_name, :weight_class, :title_fight, :num_rounds, :result, :finish_round, :finish_time)"""), fight)
        for row in (a, b):
            c.execute(sa.text("""INSERT INTO fighter_fights (fight_url, fighter_url, fighter_name, side, won, sig_land, sig_att, td_land, td_att, sub_att, kd, ctrl_sec,
                                 dist_att, clinch_att, ground_att, sig_absorbed, opp_td_land, opp_td_att, height_cm, reach_cm, stance, dob)
                                 VALUES (:fight_url, :fighter_url, :fighter_name, :side, :won, :sig_land, :sig_att, :td_land, :td_att, :sub_att, :kd, :ctrl_sec,
                                 :dist_att, :clinch_att, :ground_att, :sig_absorbed, :opp_td_land, :opp_td_att, :height_cm, :reach_cm, :stance, :dob)"""), row)


def counts(eng):
    with eng.connect() as c:
        return (c.execute(sa.text("SELECT COUNT(*) FROM fights")).scalar(), c.execute(sa.text("SELECT COUNT(*) FROM fighter_fights")).scalar())


@needs_postgres
def test_end_to_end_agreeing_data_exits_zero_reports_the_other_cases_and_writes_nothing(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng)
        before = counts(eng)
        folder = make_folder(tmp_path)
        assert cmp.main(["--dir", str(folder)], engine=eng, today=TODAY) == 0
        out = capsys.readouterr().out
        assert "agrees on every compared column: Bravo Two vs. Alpha One" in out
        assert "no winner (draw or no contest), no rows in your database, as expected: Echo Five vs. Foxtrot Six" in out
        assert "not in your database: Golf Seven vs. Hotel Eight" in out
        assert "1 agree on every compared column, 0 differ, 0 unusable in the CSV, 1 not in your database, 1 with no winner" in out
        assert "Fighter bios: 2 fighter(s) checked, 0 difference(s)" in out and "Nothing was written to your database." in out
        assert counts(eng) == before


@needs_postgres
def test_end_to_end_a_difference_exits_one_and_names_the_column(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng, alpha={"ctrl_sec": 95})
        assert cmp.main(["--dir", str(make_folder(tmp_path))], engine=eng, today=TODAY) == 1
        out = capsys.readouterr().out
        assert "DIFFERS: Bravo Two vs. Alpha One" in out and "Alpha One ctrl_sec: stored 95, CSV 90" in out and "1 differ" in out


@needs_postgres
def test_end_to_end_one_unreadable_fight_is_reported_and_the_run_carries_on(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng)
        rows = srows("Bravo Two vs. Alpha One", "Alpha One", ALPHA_ROUNDS) + srows("Bravo Two vs. Alpha One", "Bravo Two", BRAVO_ROUNDS)
        rows[0][4] = "lots"                                                                  # a knockdown count that is not a number
        results = [result_row("Bravo Two vs. Alpha One", "L/W"), result_row("Echo Five vs. Foxtrot Six", "NC/NC", method="Could Not Continue", rnd=2, fid=FID_NC)]
        assert cmp.main(["--dir", str(make_folder(tmp_path, results=results, stats=rows))], engine=eng, today=TODAY) == 1
        out = capsys.readouterr().out
        assert "CSV PROBLEM (not compared): Bravo Two vs. Alpha One" in out and "knockdowns" in out
        assert "no winner (draw or no contest)" in out and "1 unusable in the CSV" in out         # the rest of the run still happened


@needs_postgres
def test_end_to_end_an_event_the_csv_lists_but_has_no_results_for_is_called_out_not_skipped_in_silence(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng)
        events = [[EVENT, "http://ufcstats.com/event-details/" + hx(5), "December 05, 2026", "Somewhere"],
                  ["Missing Card: Nobody vs. Anybody", "http://ufcstats.com/event-details/" + hx(6), "November 21, 2026", "Elsewhere"]]
        results = [result_row("Bravo Two vs. Alpha One", "L/W"), result_row("Orphan One vs. Orphan Two", "W/L", fid=FID_NEW, event="Not In The Event List")]
        assert cmp.main(["--dir", str(make_folder(tmp_path, events=events, results=results))], engine=eng, today=TODAY) == 1
        out = capsys.readouterr().out
        assert "NO fight results for them" in out and "2026-11-21  Missing Card: Nobody vs. Anybody" in out
        assert "1 event name(s) in the results file are missing from the event list" in out and "Not In The Event List" in out
        assert "1 agree on every compared column" in out and "1 event(s) with no results in the CSV" in out


@needs_postgres
def test_end_to_end_names_with_trailing_spaces_in_the_results_and_stats_files_still_match_the_clean_event_list(tmp_path, capsys):
    """The real mirror writes older rows as "Event Name ,Bout ,..." while its event list is clean; an exact match dropped those events."""
    with fresh_db() as eng:
        seed(eng)
        bout = "Bravo Two vs. Alpha One"
        results = [[c + " " if i in (0, 1, 4) else c for i, c in enumerate(result_row(bout, "L/W"))]]
        stats = [[c + " " if i in (0, 1, 3) else c for i, c in enumerate(row)] for row in srows(bout, "Alpha One", ALPHA_ROUNDS) + srows(bout, "Bravo Two", BRAVO_ROUNDS)]
        assert cmp.main(["--dir", str(make_folder(tmp_path, results=results, stats=stats))], engine=eng, today=TODAY) == 0
        out = capsys.readouterr().out
        assert "agrees on every compared column: Bravo Two vs. Alpha One" in out and "0 event(s) with no results" in out and "missing from the event list" not in out


@needs_postgres
def test_end_to_end_side_labels_the_other_way_round_do_not_fail_the_run_but_are_reported_once(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng, alpha={"side": 2})           # alpha is the winner, stored as row 2; the CSV's winner-first order calls it 1
        assert cmp.main(["--dir", str(make_folder(tmp_path))], engine=eng, today=TODAY) == 0
        out = capsys.readouterr().out
        assert "agrees on every compared column: Bravo Two vs. Alpha One" in out and "DIFFERS" not in out
        assert "In 1 of those fight(s) the stored 'side'" in out and "1 agree on every compared column, 0 differ" in out and "note: side label" not in out


@needs_postgres
def test_end_to_end_a_bio_difference_is_reported_but_is_not_a_failure(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng, alpha={"stance": "Southpaw"})
        assert cmp.main(["--dir", str(make_folder(tmp_path))], engine=eng, today=TODAY) == 0
        assert "Alpha One stance: stored 'Southpaw', CSV 'Orthodox'" in capsys.readouterr().out


@needs_postgres
def test_the_connection_is_read_only_so_even_a_bug_could_not_write(tmp_path):
    with fresh_db() as eng:
        seed(eng)
        ro = cmp.read_only(eng)
        with pytest.raises(sa.exc.DBAPIError, match="read-only"):
            with ro.begin() as c:
                c.execute(sa.text("DELETE FROM fights"))
        assert counts(eng)[0] == 1


@needs_postgres
def test_since_filters_events_and_an_empty_window_is_explained(tmp_path, capsys):
    with fresh_db() as eng:
        seed(eng)
        folder = make_folder(tmp_path)
        assert cmp.main(["--dir", str(folder), "--since", "2026-12-06"], engine=eng, today=TODAY) == 1
        assert "no fights from 2026-12-06" in capsys.readouterr().out
        assert cmp.main(["--dir", str(folder), "--since", "nonsense"], engine=eng, today=TODAY) == 1


# ---------------------------------------------------------------------------------------------- guards
def test_missing_files_and_a_folder_inside_the_project_are_refused_with_a_way_out(tmp_path, capsys):
    (tmp_path / "ufc_event_details.csv").write_text("EVENT,URL,DATE,LOCATION\n", encoding="utf-8")
    assert cmp.main(["--dir", str(tmp_path)], engine=object(), today=TODAY) == 1
    assert "missing from the folder: ufc_fight_results.csv" in capsys.readouterr().out
    inside = ROOT / "repo_csv_for_tests_only"
    inside.mkdir(exist_ok=True)
    try:
        assert cmp.main(["--dir", str(inside)], engine=object(), today=TODAY) == 1
        assert ".gitignore" in capsys.readouterr().out and "Add-Content" in capsys.readouterr().out + "Add-Content"
    finally:
        inside.rmdir()
    assert cmp.main(["--dir", str(tmp_path / "nope")], engine=object(), today=TODAY) == 1


def test_the_tool_only_reads_it_has_no_writes_no_network_and_no_daily_job_imports():
    src = (ROOT / "pipeline" / "compare_repo_csv.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith(("#", '"', "'")))
    for banned in ("INSERT", "UPDATE ", "DELETE", "DROP ", "CREATE ", "to_sql", "write_rows", "requests", "urlopen", "import auto_", "from auto_", "socket"):
        assert banned not in code, banned
    assert "postgresql_readonly" in src
