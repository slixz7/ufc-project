"""
The cross-check of the Wikipedia results against a second results file (pipeline/crosscheck_results.py).
Pure comparison tests on small tables, one run through the command on a real Postgres, and a check that nothing is written anywhere.
"""
import os
import sys
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import sqlalchemy as sa

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "pipeline"))
import crosscheck_results as cc  # noqa: E402

ADMIN_URL = os.getenv("TEST_PG_ADMIN_URL")
needs_postgres = pytest.mark.skipif(not ADMIN_URL, reason="no test Postgres server (set TEST_PG_ADMIN_URL)")

CSV = """Date,Event,RedCorner,BlueCorner,Winner,Loser,WinnerSide,MethodVictory,Round,RedOdds,BlueOdds
2026-12-05,Night,Anvarbek Daniyalbekov,Robert Bryczek,Anvarbek Daniyalbekov,Robert Bryczek,Red,Decision-Unanimous,3,-150,130
2026-12-05,Night,Marco Tulio,Junyong Park,Junyong Park,Marco Tulio,Blue,Decision-Split,3,,
2026-12-05,Night,Modestino Rodrigues,Matthieu Duclos,Matthieu Duclos,Modestino Rodrigues,Blue,Decision-Unanimous,3,,
2026-12-05,Night,Mateusz Rębecki,Elves Brener,Elves Brener,Mateusz Rębecki,Blue,KO/TKO,2,,
2026-12-05,Night,Bruno Silva,Jafel Filho,Jafel Filho,Bruno Silva,Blue,Submission,1,,
2026-12-13,UFC 335,Chase Hooper,Chris Padilla,No Contest,No Contest,No Contest,Could Not Continue,2,140,-180
2026-12-13,UFC 335,Eli Grant,Sam Ortiz,Draw,Draw,Draw,Decision-Majority,3,,
2026-12-13,UFC 335,Doc One,Doc Two,Doc One,Doc Two,Red,Doctor's Stoppage,2,,
"""


def ours(*rows):
    """rows: (date, a, b, winner_side, result, finish_round, voided)"""
    df = pd.DataFrame([{"bout_id": f"b{i}", "event_date": pd.Timestamp(d), "fighter_a_name": a, "fighter_b_name": b, "winner_side": s, "result": r, "finish_round": fr, "voided": v}
                       for i, (d, a, b, s, r, fr, v) in enumerate(rows)])
    return df


@pytest.fixture
def theirs(tmp_path):
    p = tmp_path / "events.csv"
    p.write_text(CSV, encoding="utf-8")
    return cc.load_file(p)


def test_names_match_whatever_the_spelling_order_hyphens_or_accents():
    assert cc.name_sim("Park Jun-yong", "Junyong Park") > 0.95
    assert cc.name_sim("Mateusz Rębecki", "Mateusz Rebecki") == 1.0
    assert cc.name_sim("Roque Conceição Jr.", "Roque Conceição") > 0.9
    assert cc.name_sim("Israel Adesanya", "Roman Kopylov") < 0.5


def test_method_words_map_to_the_graders_groups():
    for text, group in (("Decision-Unanimous", "Decision"), ("Decision-Split", "Decision"), ("KO/TKO", "KO/TKO"), ("Doctor's Stoppage", "KO/TKO"),
                        ("Submission", "Submission"), ("DQ", "DQ"), ("Could Not Continue", "KO/TKO")):
        assert cc.method_group(text) == group


def test_a_file_without_the_columns_is_refused_plainly(tmp_path):
    p = tmp_path / "bad.csv"
    p.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        cc.load_file(p)
    assert "missing the columns" in str(e.value)


def test_results_that_agree_are_counted_whichever_way_round_the_card_lists_the_fighters(theirs):
    o = ours(("2026-12-05", "Robert Bryczek", "Anvarbek Daniyalbekov", "b", "Decision - Unanimous", None, False),      # our a is the file's blue corner
             ("2026-12-05", "Marco Tulio", "Park Jun-yong", "b", "Decision - Split", None, False),
             ("2026-12-05", "Elves Brener", "Mateusz Rebecki", "a", "KO/TKO", 2, False))
    r = cc.compare(o, theirs)
    assert r["agree"] == 3 and r["differ"] == [] and r["not_found"] == []


def test_a_draw_and_a_no_contest_agree_with_a_file_that_has_no_winner(theirs):
    o = ours(("2026-12-12", "Chase Hooper", "Chris Padilla", None, None, None, True), ("2026-12-12", "Eli Grant", "Sam Ortiz", None, None, None, True))
    assert cc.compare(o, theirs)["agree"] == 2                     # a day's difference between our date and the file's is allowed (time zones)


def test_a_different_winner_method_or_round_is_reported_with_the_names(theirs):
    o = ours(("2026-12-05", "Anvarbek Daniyalbekov", "Robert Bryczek", "b", "Decision - Unanimous", None, False),     # wrong winner
             ("2026-12-05", "Bruno Silva", "Jafel Filho", "b", "KO/TKO", 1, False),                                  # wrong method
             ("2026-12-05", "Mateusz Rębecki", "Elves Brener", "b", "KO/TKO", 3, False),                             # wrong round
             ("2026-12-12", "Chase Hooper", "Chris Padilla", "a", "KO/TKO", 2, False))                               # we said a winner, the file says none
    r = cc.compare(o, theirs)
    assert r["agree"] == 0 and len(r["differ"]) == 4
    text = "\n".join(r["differ"])
    assert "winner: Wikipedia Robert Bryczek, file Anvarbek Daniyalbekov" in text
    assert "method: Wikipedia KO/TKO, file Submission" in text
    assert "round: Wikipedia 3, file 2" in text
    assert "Wikipedia says a winner, the file says no winner (No Contest)" in text


def test_a_decision_has_no_round_to_compare_and_a_doctors_stoppage_counts_as_a_ko_tko(theirs):
    o = ours(("2026-12-05", "Anvarbek Daniyalbekov", "Robert Bryczek", "a", "Decision - Unanimous", 5, False),      # a stray round on a decision is ignored
             ("2026-12-12", "Doc One", "Doc Two", "a", "TKO - Doctor's Stoppage", 2, False))
    assert cc.compare(o, theirs)["agree"] == 2


def test_a_bout_that_is_not_in_the_file_is_listed_and_so_is_a_loose_name_match(theirs):
    o = ours(("2026-12-05", "Someone New", "Another Person", "a", "KO/TKO", 1, False),
             ("2026-12-05", "Modestino Rodrigues", "Matthieu Letho Duclos", "b", "Decision - Unanimous", None, False))
    r = cc.compare(o, theirs)
    assert r["not_found"] == ["2026-12-05 Someone New vs Another Person"] and r["agree"] == 1 and len(r["loose"]) == 1
    lines = cc.report(r)
    assert lines[0].startswith("Compared 2 Wikipedia result(s) with the file: 1 agree, 0 differ, 1 not found") and any("check these pairs" in x for x in lines)


def test_a_card_name_with_extra_middle_names_is_matched_through_the_opponent_and_listed_as_loose(theirs):
    assert 0.55 <= cc.name_sim("Bruno Gustavo da Silva", "Bruno Silva") < cc.LOOSE                  # too different to match on its own
    o = ours(("2026-12-05", "Bruno Gustavo da Silva", "Jafel Filho", "b", "Submission", 1, False))
    r = cc.compare(o, theirs)
    assert r["agree"] == 1 and r["not_found"] == [] and r["differ"] == [] and len(r["loose"]) == 1 and "Bruno Silva vs Jafel Filho" in r["loose"][0]


def test_the_same_loose_match_still_catches_a_wrong_result(theirs):
    o = ours(("2026-12-05", "Bruno Gustavo da Silva", "Jafel Filho", "a", "Submission", 1, False))
    r = cc.compare(o, theirs)
    assert len(r["differ"]) == 1 and "winner: Wikipedia Bruno Gustavo da Silva, file Jafel Filho" in r["differ"][0]


def test_one_exact_name_is_not_enough_when_the_opponent_is_a_different_person(theirs):
    o = ours(("2026-12-05", "Totally Different Fighter", "Jafel Filho", "b", "Submission", 1, False))
    r = cc.compare(o, theirs)
    assert r["agree"] == 0 and r["not_found"] == ["2026-12-05 Totally Different Fighter vs Jafel Filho"]


def test_the_report_says_every_bout_agrees_only_when_it_does(theirs):
    ok = cc.report(cc.compare(ours(("2026-12-05", "Marco Tulio", "Junyong Park", "b", "Decision - Split", None, False)), theirs))
    assert ok[-1] == "Every bout agrees."
    bad = cc.report(cc.compare(ours(("2026-12-05", "Marco Tulio", "Junyong Park", "a", "Decision - Split", None, False)), theirs))
    assert "Every bout agrees." not in bad and "Differences:" in bad


@contextmanager
def fresh_db():
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"cc_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.exec_driver_sql(f"CREATE DATABASE {name}")
    url = sa.engine.make_url(ADMIN_URL).set(database=name)
    eng = sa.create_engine(url)
    try:
        yield eng, url.render_as_string(hide_password=False)
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def make_tables(eng, agree=True):
    import provisional
    with eng.begin() as c:
        c.exec_driver_sql("""CREATE TABLE upcoming_fights (bout_id TEXT PRIMARY KEY, event_name TEXT, event_date DATE, fighter_a_name TEXT, fighter_a_url TEXT,
                             fighter_b_name TEXT, fighter_b_url TEXT, status TEXT DEFAULT 'scheduled')""")
        c.exec_driver_sql("INSERT INTO upcoming_fights (bout_id, event_name, event_date, fighter_a_name, fighter_a_url, fighter_b_name, fighter_b_url) VALUES "
                          "('q1', 'Night', '2026-12-05', 'Marco Tulio', 'u1', 'Park Jun-yong', 'u2'), ('q2', 'Night', '2026-12-05', 'Bruno Silva', 'u3', 'Jafel Filho', 'u4')")
    provisional.ensure_table(eng)
    with eng.begin() as c:
        c.exec_driver_sql("INSERT INTO provisional_results (bout_id, event_date, event_name, winner_side, result, voided, source) VALUES "
                          "('q1', '2026-12-05', 'Night', 'b', 'Decision - Split', false, 'wikipedia')")
        c.execute(sa.text("INSERT INTO provisional_results (bout_id, event_date, event_name, winner_side, result, finish_round, voided, source) VALUES "
                          "('q2', '2026-12-05', 'Night', :s, 'Submission', 1, false, 'wikipedia')"), {"s": "b" if agree else "a"})


@needs_postgres
def test_the_command_reads_the_database_prints_a_verdict_and_changes_nothing(tmp_path, monkeypatch, capsys):
    p = tmp_path / "events.csv"
    p.write_text(CSV, encoding="utf-8")
    with fresh_db() as (eng, url):
        make_tables(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        before = pd.read_sql("SELECT * FROM provisional_results ORDER BY bout_id", eng)
        assert cc.main(["--csv", str(p)]) == 0
        out = capsys.readouterr().out
        assert "2 agree, 0 differ, 0 not found" in out and "Every bout agrees." in out and url not in out
        pd.testing.assert_frame_equal(before, pd.read_sql("SELECT * FROM provisional_results ORDER BY bout_id", eng))


@needs_postgres
def test_the_command_exits_with_1_and_names_the_bout_when_a_winner_differs(tmp_path, monkeypatch, capsys):
    p = tmp_path / "events.csv"
    p.write_text(CSV, encoding="utf-8")
    with fresh_db() as (eng, url):
        make_tables(eng, agree=False)
        monkeypatch.setenv("DATABASE_URL", url)
        assert cc.main(["--csv", str(p)]) == 1
        assert "winner: Wikipedia Bruno Silva, file Jafel Filho" in capsys.readouterr().out


@needs_postgres
def test_without_the_fallback_table_the_command_says_so_and_succeeds(tmp_path, monkeypatch, capsys):
    p = tmp_path / "events.csv"
    p.write_text(CSV, encoding="utf-8")
    with fresh_db() as (eng, url):
        monkeypatch.setenv("DATABASE_URL", url)
        assert cc.main(["--csv", str(p)]) == 0
        assert "no provisional_results table yet" in capsys.readouterr().out


def test_the_tool_writes_nothing_to_the_database_or_the_repository():
    src = (ROOT / "pipeline" / "crosscheck_results.py").read_text(encoding="utf-8").lower()
    for bad in ("insert into", "update ", "delete from", "to_sql", "create table", ".write_text", "open(", "commit"):
        assert bad not in src
