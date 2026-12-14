"""
Provisional results: grading from Wikipedia while the fights dataset (Kaggle) is unavailable.
The page reader is tested on hand-written HTML shaped like a Wikipedia event page; the graders run on a real Postgres with hand-built rows;
the step is tested with the Kaggle download made to fail.
"""
import ast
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
import auto_results  # noqa: E402
import bout_results  # noqa: E402
import model_distance  # noqa: E402
import model_v2  # noqa: E402
import provisional as pv  # noqa: E402
from auto_common import Report  # noqa: E402

ADMIN_URL = os.getenv("TEST_PG_ADMIN_URL")
needs_postgres = pytest.mark.skipif(not ADMIN_URL, reason="no test Postgres server (set TEST_PG_ADMIN_URL)")
NIGHT = date(2026, 12, 5)
TODAY = date(2026, 12, 10)

PAGE = """<html><body>
<table class="toccolours"><tr><th>Weight class</th><th></th><th></th><th></th><th>Method</th><th>Round</th><th>Time</th><th>Notes</th></tr>
<tr><td>Middleweight</td><td>Israel Adesanya (c)</td><td>def.</td><td>Abus Magomedov</td><td>TKO (punches)</td><td>2</td><td>3:21[1]</td><td></td></tr>
<tr><td>Lightweight</td><td>Dana Okafor</td><td>def.</td><td>Peter Quill</td><td>Decision (unanimous) (29&#8211;28, 30&#8211;27, 29&#8211;28)</td><td>3</td><td>5:00</td><td></td></tr>
<tr><td>Flyweight</td><td>Joséphine Marc</td><td>def.</td><td>Ana Silva</td><td>Submission (rear-naked choke)</td><td>1</td><td>4:02</td><td></td></tr>
<tr><td>Welterweight</td><td>Eli Grant</td><td>vs.</td><td>Sam Ortiz</td><td>Draw (majority) (28&#8211;28, 29&#8211;27, 28&#8211;28)</td><td>3</td><td>5:00</td><td></td></tr>
<tr><td>Featherweight</td><td>Rex Cole</td><td>def.</td><td>Lou Park</td><td>No contest (accidental eye poke)</td><td>1</td><td>0:48</td><td></td></tr>
<tr><td>Bantamweight</td><td>Tom Reed</td><td>def.</td><td>Ned Gray</td><td>Forfeit (injury)</td><td>2</td><td>1:00</td><td></td></tr>
<tr><td>Heavyweight</td><td>Upcoming One</td><td>vs.</td><td>Upcoming Two</td><td></td><td></td><td></td><td>Title fight</td></tr>
</table></body></html>"""


# ---------------------------------------------------------------------------------------------- reading the page
def test_the_page_reader_finds_winners_methods_rounds_and_times():
    rows = {(r["winner"], r["loser"]): r for r in pv.parse_results(PAGE)}
    a = rows[("Israel Adesanya", "Abus Magomedov")]
    assert (a["result"], a["round"], a["time"], a["draw"]) == ("KO/TKO", 2, "3:21", False)                     # (c) and the footnote marker are removed
    d = rows[("Dana Okafor", "Peter Quill")]
    assert (d["result"], d["round"], d["draw"]) == ("Decision - Unanimous", 3, False)
    s = rows[("Joséphine Marc", "Ana Silva")]
    assert (s["result"], s["round"], s["time"]) == ("Submission", 1, "4:02")


def test_a_draw_and_a_no_contest_are_read_as_having_no_winner():
    rows = {(r["winner"], r["loser"]): r for r in pv.parse_results(PAGE)}
    assert rows[("Eli Grant", "Sam Ortiz")]["draw"] is True and rows[("Eli Grant", "Sam Ortiz")]["result"] is None
    assert rows[("Rex Cole", "Lou Park")]["draw"] is True


def test_a_result_whose_method_is_not_understood_and_an_upcoming_bout_are_left_out():
    names = {(r["winner"], r["loser"]) for r in pv.parse_results(PAGE)}
    assert ("Tom Reed", "Ned Gray") not in names                       # a method we do not understand is left for the dataset, not guessed
    assert ("Upcoming One", "Upcoming Two") not in names               # an announced bout with no method is not a result


@pytest.mark.parametrize("text,expected", [("KO (punch)", ("KO/TKO", False)), ("TKO (elbows)", ("KO/TKO", False)), ("TKO (doctor stoppage)", ("TKO - Doctor's Stoppage", False)),
                                           ("Submission (guillotine choke)", ("Submission", False)), ("Decision (split)", ("Decision - Split", False)),
                                           ("Decision (majority)", ("Decision - Majority", False)), ("Disqualification (illegal knee)", ("DQ", False)),
                                           ("Draw (split)", (None, True)), ("No contest", (None, True)), ("", (None, False)), ("???", (None, False))])
def test_method_words(text, expected):
    assert pv.normalize_method(text) == expected


def test_every_result_word_is_one_the_graders_already_understand():
    for text in ("KO (punch)", "TKO (doctor stoppage)", "Submission (armbar)", "Decision (unanimous)", "Decision (split)", "Disqualification"):
        result, _ = pv.normalize_method(text)
        assert bout_results.method_group(result) in ("KO/TKO", "Submission", "Decision", "DQ")
        assert str(result).startswith("Decision") == (bout_results.method_group(result) == "Decision")


# ---------------------------------------------------------------------------------------------- putting results on the card's bouts
def card(*bouts):
    return pd.DataFrame([{"bout_id": f"b{i}", "event_name": "Night", "event_date": NIGHT, "fighter_a_name": a, "fighter_a_url": ua, "fighter_b_name": b, "fighter_b_url": ub}
                         for i, (a, ua, b, ub) in enumerate(bouts)])


def test_a_result_lands_on_the_right_bout_and_side_even_when_the_card_lists_the_fighters_the_other_way_round():
    bouts = card(("Abus Magomedov", "u-m", "Israel Adesanya", "u-a"), ("Peter Quill", "u-q", "Dana Okafor", "u-o"))
    rows, unmatched = pv.rows_for_event(pv.parse_results(PAGE), bouts, "Night", NIGHT)
    by = {r["bout_id"]: r for r in rows}
    assert by["b0"]["winner_side"] == "b" and by["b0"]["result"] == "KO/TKO" and by["b0"]["finish_round"] == 2
    assert by["b1"]["winner_side"] == "b" and by["b1"]["result"] == "Decision - Unanimous" and by["b1"]["finish_round"] is None      # a decision has no finish round
    assert unmatched >= 1                                                                                                    # rows for fighters not on this card are counted, not forced


def test_accents_do_not_stop_a_match_and_a_draw_has_no_winner_side():
    bouts = card(("Josephine Marc", "u-j", "Ana Silva", "u-s"), ("Sam Ortiz", "u-so", "Eli Grant", "u-g"))
    rows, _ = pv.rows_for_event(pv.parse_results(PAGE), bouts, "Night", NIGHT)
    by = {r["bout_id"]: r for r in rows}
    assert by["b0"]["winner_side"] == "a"
    assert by["b1"]["winner_side"] is None and by["b1"]["voided"] is True


def test_two_different_bouts_are_never_merged_and_a_near_miss_name_is_not_matched():
    bouts = card(("Israel Adesanya", "u-a", "Someone Else", "u-x"))
    rows, unmatched = pv.rows_for_event(pv.parse_results(PAGE), bouts, "Night", NIGHT)
    assert rows == []                                                   # only one of the two fighters matches, so it is not this bout


# ---------------------------------------------------------------------------------------------- a real Postgres
@contextmanager
def fresh_db():
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"pv_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.exec_driver_sql(f"CREATE DATABASE {name}")
    url = sa.engine.make_url(ADMIN_URL).set(database=name)
    eng = sa.create_engine(url)
    with eng.begin() as c:
        c.exec_driver_sql("CREATE TABLE fights (fight_url TEXT PRIMARY KEY, event_date DATE, result TEXT, finish_round INTEGER)")
        c.exec_driver_sql("CREATE TABLE fighter_fights (fight_url TEXT, fighter_url TEXT, fighter_name TEXT, won INTEGER)")
        c.exec_driver_sql("""CREATE TABLE upcoming_fights (bout_id TEXT PRIMARY KEY, event_name TEXT, event_date DATE, bout_order INTEGER, weight_class TEXT,
                             title_fight BOOLEAN DEFAULT FALSE, fighter_a_name TEXT, fighter_a_url TEXT, fighter_b_name TEXT, fighter_b_url TEXT,
                             status TEXT DEFAULT 'scheduled')""")
        c.exec_driver_sql("""CREATE TABLE upcoming_picks_v2 (bout_id TEXT PRIMARY KEY, event_name TEXT, event_date DATE, fighter_a TEXT, fighter_b TEXT,
                             predicted_winner TEXT, status TEXT, graded_at TIMESTAMPTZ, actual_winner TEXT, correct INTEGER)""")
    model_distance.ensure_tables(eng)
    try:
        yield eng, url.render_as_string(hide_password=False)
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


BOUTS = [  # bout_id, a, url_a, b, url_b, predicted
    ("b1", "Israel Adesanya", "u-a", "Abus Magomedov", "u-m", "Israel Adesanya"),
    ("b2", "Dana Okafor", "u-o", "Peter Quill", "u-q", "Dana Okafor"),
    ("b3", "Eli Grant", "u-g", "Sam Ortiz", "u-so", "Eli Grant"),
    ("b4", "Gus Hall", "u-h", "Ivo Jones", "u-i", "Gus Hall"),                  # not on the Wikipedia page yet
    ("b5", "Joséphine Marc", "new:Joséphine Marc", "Ana Silva", "new:Ana Silva", "Ana Silva"),   # two debuts, matched on names
]


def seed(eng, with_real_night=False):
    with eng.begin() as c:
        for i, (bid, a, ua, b, ub, pick) in enumerate(BOUTS):
            c.execute(sa.text("""INSERT INTO upcoming_fights (bout_id, event_name, event_date, bout_order, fighter_a_name, fighter_a_url, fighter_b_name, fighter_b_url)
                                 VALUES (:i, 'Night', :d, :o, :a, :ua, :b, :ub)"""), {"i": bid, "d": NIGHT, "o": i, "a": a, "ua": ua, "b": b, "ub": ub})
            c.execute(sa.text("""INSERT INTO upcoming_picks_v2 (bout_id, event_name, event_date, fighter_a, fighter_b, predicted_winner, status)
                                 VALUES (:i, 'Night', :d, :a, :b, :p, 'locked')"""), {"i": bid, "d": NIGHT, "a": a, "b": b, "p": pick})
            c.execute(sa.text("""INSERT INTO upcoming_distance_v1 (bout_id, event_name, event_date, fighter_a, fighter_b, status)
                                 VALUES (:i, 'Night', :d, :a, :b, 'locked')"""), {"i": bid, "d": NIGHT, "a": a, "b": b})
        c.exec_driver_sql("INSERT INTO fights VALUES ('old1', '2026-11-21', 'Submission', 1)")
        c.exec_driver_sql("INSERT INTO fighter_fights VALUES ('old1', 'u-x', 'Old One', 1), ('old1', 'u-y', 'Old Two', 0)")
        if with_real_night:                                             # the real dataset has that night, with only one of the bouts
            c.exec_driver_sql("INSERT INTO fights VALUES ('real1', '2026-12-05', 'KO/TKO', 2)")
            c.exec_driver_sql("INSERT INTO fighter_fights VALUES ('real1', 'u-a', 'Israel Adesanya', 1), ('real1', 'u-m', 'Abus Magomedov', 0)")


def html_for(title):
    return PAGE.replace("Eli Grant", "Eli Grant").replace("Ana Silva", "Ana Silva")


def fetch(eng):
    return pv.fetch_and_store(eng, TODAY, lambda title: PAGE)


def table(eng, name, cols):
    return pd.read_sql(sa.text(f"SELECT {cols} FROM {name} ORDER BY bout_id"), eng).set_index("bout_id")


@needs_postgres
def test_fetch_stores_results_in_its_own_table_and_never_touches_the_fights_tables():
    with fresh_db() as (eng, _):
        seed(eng)
        before = [pd.read_sql(sa.text(f"SELECT COUNT(*) AS n FROM {t}"), eng).n[0] for t in ("fights", "fighter_fights")]
        s = fetch(eng)
        after = [pd.read_sql(sa.text(f"SELECT COUNT(*) AS n FROM {t}"), eng).n[0] for t in ("fights", "fighter_fights")]
        assert before == after
        assert s["events"] == 1 and s["stored"] == 4 and s["voided"] == 1 and s["unreadable"] == [] and s["nothing_yet"] == []
        got = table(eng, "provisional_results", "bout_id, winner_side, result, finish_round, voided, source")
        assert list(got.index) == ["b1", "b2", "b3", "b5"] and set(got.source) == {"wikipedia"}
        assert got.loc["b1", "result"] == "KO/TKO" and got.loc["b3", "voided"]


@needs_postgres
def test_a_second_fetch_does_not_read_or_store_the_same_bouts_again():
    with fresh_db() as (eng, _):
        seed(eng)
        fetch(eng)
        calls = []
        s = pv.fetch_and_store(eng, TODAY, lambda title: calls.append(title) or PAGE)
        assert s["stored"] == 0 and len(pd.read_sql("SELECT * FROM provisional_results", eng)) == 4         # b4 is still pending, so the page is read again; nothing new in it
        assert calls == ["Night"]


@needs_postgres
def test_one_unreadable_page_is_reported_and_does_not_stop_the_others():
    with fresh_db() as (eng, _):
        seed(eng)
        with eng.begin() as c:
            c.exec_driver_sql("""INSERT INTO upcoming_fights (bout_id, event_name, event_date, fighter_a_name, fighter_a_url, fighter_b_name, fighter_b_url)
                                 VALUES ('z1', 'Other Night', '2026-12-06', 'Zed One', 'u-z1', 'Zed Two', 'u-z2')""")
        def fake(title):
            if title == "Other Night":
                raise RuntimeError("Wikipedia: The page you specified doesn't exist.")
            return PAGE
        s = pv.fetch_and_store(eng, TODAY, fake)
        assert s["unreadable"] == ["Other Night"] and s["stored"] == 4
        assert "could not read: Other Night" in pv.summary_line(s)


@needs_postgres
def test_a_page_with_no_results_yet_stores_nothing_and_says_so():
    with fresh_db() as (eng, _):
        seed(eng)
        s = pv.fetch_and_store(eng, TODAY, lambda title: "<html><body><p>The event is scheduled.</p></body></html>")
        assert s["stored"] == 0 and s["nothing_yet"] == ["Night"]


@needs_postgres
def test_the_graders_grade_from_wikipedia_and_leave_a_bout_wikipedia_does_not_list_waiting(monkeypatch):
    with fresh_db() as (eng, url):
        seed(eng)
        fetch(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        assert model_v2.main(["grade"]) == 0
        v2 = table(eng, "upcoming_picks_v2", "bout_id, status, correct, actual_winner, graded_at")
        assert v2.loc["b1", "correct"] == 1 and v2.loc["b1", "actual_winner"] == "Israel Adesanya"       # a known fighter
        assert v2.loc["b2", "correct"] == 1
        assert v2.loc["b5", "correct"] == 0 and v2.loc["b5", "actual_winner"] == "Joséphine Marc"          # two debuts, matched on names: the pick was Ana Silva
        assert v2.loc["b3", "status"] == "no_result" and pd.notna(v2.loc["b3", "graded_at"])             # a draw
        assert v2.loc["b4", "status"] == "locked" and pd.isna(v2.loc["b4", "graded_at"])                  # NOT closed as cancelled: Wikipedia just has not listed it
        assert model_distance.main(["grade"]) == 0
        d = table(eng, "upcoming_distance_v1", "bout_id, status, went_distance")
        assert d.loc["b1", "went_distance"] == 0 and d.loc["b2", "went_distance"] == 1 and d.loc["b5", "went_distance"] == 0
        assert d.loc["b3", "status"] == "no_result" and d.loc["b4", "status"] == "locked"


@needs_postgres
def test_the_real_dataset_still_decides_that_a_bout_missing_from_a_night_it_has_did_not_happen(monkeypatch):
    with fresh_db() as (eng, url):
        seed(eng, with_real_night=True)
        fetch(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        model_v2.main(["grade"])
        v2 = table(eng, "upcoming_picks_v2", "bout_id, status")
        assert v2.loc["b4", "status"] == "no_result"                    # unchanged rule: the dataset has the night but not this bout


@needs_postgres
def test_bout_results_for_the_friends_game_come_from_wikipedia_too():
    with fresh_db() as (eng, _):
        seed(eng)
        fetch(eng)
        assert bout_results.run_record(eng, TODAY) == 0
        r = table(eng, "bout_results", "bout_id, winner_side, method, finish_round, went_distance")
        assert list(r.index) == ["b1", "b2", "b3", "b5"]                # b4 is not recorded yet: it waits
        assert (r.loc["b1", "winner_side"], r.loc["b1", "method"], r.loc["b1", "finish_round"]) == ("a", "KO/TKO", 2)
        assert (r.loc["b2", "method"], r.loc["b2", "went_distance"]) == ("Decision", 1)
        assert r.loc["b3", "method"] == "VOID" and r.loc["b5", "method"] == "Submission"


@needs_postgres
def test_reconcile_confirms_agreement_and_reports_a_disagreement():
    with fresh_db() as (eng, _):
        seed(eng)
        fetch(eng)
        assert pv.reconcile(eng) == {"confirmed": 0, "disagree": [], "waiting": 4}
        with eng.begin() as c:                                           # the real dataset arrives: it agrees about b1 and disagrees about b2
            c.exec_driver_sql("""INSERT INTO fights VALUES ('r1', '2026-12-05', 'KO/TKO', 2), ('r2', '2026-12-05', 'Decision - Unanimous', NULL)""")
            c.exec_driver_sql("""INSERT INTO fighter_fights VALUES ('r1', 'u-a', 'Israel Adesanya', 1), ('r1', 'u-m', 'Abus Magomedov', 0),
                                 ('r2', 'u-o', 'Dana Okafor', 0), ('r2', 'u-q', 'Peter Quill', 1)""")
        rec = pv.reconcile(eng)
        assert rec["confirmed"] == 1 and rec["waiting"] == 2 and len(rec["disagree"]) == 1
        assert "Dana Okafor" in rec["disagree"][0] and "Peter Quill" in rec["disagree"][0]


# ---------------------------------------------------------------------------------------------- the step
def stub_scoring(monkeypatch):
    """The step also re-scores the backtests, which need the whole model schema. Grading and recording run for real; the rest are stubbed."""
    real_v2, real_d = model_v2.main, model_distance.main
    monkeypatch.setattr(auto_results.model_v2, "main", lambda argv: real_v2(argv) if argv == ["grade"] else 0)
    monkeypatch.setattr(auto_results.model_v3, "main", lambda argv: 0)
    monkeypatch.setattr(auto_results.model_distance, "main", lambda argv: real_d(argv) if argv == ["grade"] else 0)
    monkeypatch.setattr(auto_results.model_distance_v2, "main", lambda argv: 0)


@needs_postgres
def test_when_the_download_fails_the_step_falls_back_to_wikipedia_and_says_so(monkeypatch, tmp_path):
    with fresh_db() as (eng, url):
        seed(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("KAGGLE_API_TOKEN", "x")
        class Boom:
            def dataset_download_files(self, *a, **k):
                raise RuntimeError("403 Client Error: Forbidden for url: https://api.kaggle.com/v1/datasets.DatasetApiService/DownloadDataset")
        stub_scoring(monkeypatch)
        monkeypatch.setattr(auto_results, "kaggle_api", lambda: Boom())
        monkeypatch.setattr(pv, "wiki_html", lambda title, session: PAGE)
        monkeypatch.setattr(auto_results.update_from_csv, "main", lambda argv: pytest.fail("the dataset importer must not run without a download"))
        rep = Report()
        auto_results.step_results(eng, TODAY, rep, False, tmp_path)                        # does not raise
        titles = [t for t, _ in rep.sections]
        assert "Results source: Wikipedia (fallback)" in titles
        text = " ".join(" ".join(lines) for _, lines in rep.sections)
        assert "could not be downloaded" in text and "RuntimeError" in text and "NOT updated" in text and "4 bout result(s) stored" in text
        assert any("results came from Wikipedia" in a and "2026-11-21" in a for a in rep.attention)       # still reported as needing attention, with the date the statistics stopped
        v2 = table(eng, "upcoming_picks_v2", "bout_id, graded_at")
        assert v2.graded_at.notna().sum() == 4 and pd.isna(v2.loc["b4", "graded_at"])


@needs_postgres
def test_with_no_token_the_step_also_falls_back(monkeypatch, tmp_path):
    with fresh_db() as (eng, url):
        seed(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        for k in ("KAGGLE_API_TOKEN", "KAGGLE_USERNAME", "KAGGLE_KEY"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(pv, "wiki_html", lambda title, session: PAGE)
        stub_scoring(monkeypatch)
        rep = Report()
        auto_results.step_results(eng, TODAY, rep, False, tmp_path)
        assert any("no Kaggle token is set" in " ".join(lines) for _, lines in rep.sections) and rep.attention


@needs_postgres
def test_a_dry_run_reads_nothing_from_wikipedia_and_changes_nothing(monkeypatch, tmp_path):
    with fresh_db() as (eng, url):
        seed(eng)
        for k in ("KAGGLE_API_TOKEN", "KAGGLE_USERNAME", "KAGGLE_KEY"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setattr(pv, "wiki_html", lambda title, session: pytest.fail("a dry run must not fetch"))
        rep = Report()
        auto_results.step_results(eng, TODAY, rep, True, tmp_path)
        assert rep.attention and "falls back to Wikipedia" in rep.attention[0]
        assert not sa.inspect(eng).has_table("provisional_results")


@needs_postgres
def test_when_the_download_works_nothing_changes_and_the_wikipedia_answers_are_checked(monkeypatch, tmp_path):
    with fresh_db() as (eng, url):
        seed(eng)
        fetch(eng)
        monkeypatch.setenv("DATABASE_URL", url)
        monkeypatch.setenv("KAGGLE_API_TOKEN", "x")
        class Fine:
            def dataset_download_files(self, ds, path, **k):
                (Path(path) / "UFC_full_data.csv").write_text("a\n1\n", encoding="utf-8")
        stub_scoring(monkeypatch)
        monkeypatch.setattr(auto_results, "kaggle_api", lambda: Fine())
        monkeypatch.setattr(auto_results.update_from_csv, "main", lambda argv: 0)
        monkeypatch.setattr(pv, "wiki_html", lambda title, session: pytest.fail("the dataset worked, so Wikipedia must not be read"))
        rep = Report()
        auto_results.step_results(eng, TODAY, rep, False, tmp_path)
        assert rep.attention == []
        assert any(t == "Results" and "downloaded UFC_full_data.csv" in " ".join(l) for t, l in rep.sections)


# ---------------------------------------------------------------------------------------------- structure
def test_the_module_imports_no_auto_module_at_the_top_so_the_layers_stay_clean():
    tree = ast.parse((ROOT / "pipeline" / "provisional.py").read_text(encoding="utf-8"))
    top = {n.module for n in tree.body if isinstance(n, ast.ImportFrom) and n.module} | {a.name for n in tree.body if isinstance(n, ast.Import) for a in n.names}
    assert not any(m.startswith("auto_") for m in top)


def test_nothing_in_the_module_writes_to_the_fights_tables():
    src = (ROOT / "pipeline" / "provisional.py").read_text(encoding="utf-8").lower()
    for bad in ("insert into fights", "insert into fighter_fights", "update fights", "delete from fights", "delete from fighter_fights", '"fights",', "to_sql(\"fights"):
        assert bad not in src


def test_the_runbook_explains_what_to_do_and_what_the_fallback_cannot_do():
    text = (ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    for phrase in ("The results source went away", "provisional_results", "fighter statistics", "KAGGLE_DATASET", "never closed as cancelled"):
        assert phrase in text
