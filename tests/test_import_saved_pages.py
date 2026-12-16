"""
Importing fights from ufcstats pages saved by hand (pipeline/saved_pages.py reads them, pipeline/import_saved_pages.py writes them).
The pages used here are generated in the same layout as the real ones, with invented fighters and numbers; no real page is copied into the repo.
The writes are tested on a real Postgres with the real table layout.
"""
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
import import_saved_pages as imp  # noqa: E402
import restore_drill  # noqa: E402
import saved_pages as sp  # noqa: E402

ADMIN_URL = os.getenv("TEST_PG_ADMIN_URL")
needs_postgres = pytest.mark.skipif(not ADMIN_URL, reason="no test Postgres server (set TEST_PG_ADMIN_URL)")
TODAY = date(2026, 12, 14)


# ---------------------------------------------------------------------------------------------- generating pages in the site's layout
def hx(n: int) -> str:
    return f"{n:016x}"


def comment(kind: str, ident: str) -> str:
    return f"<!-- saved from url=(0055)https://www.ufcstats.com/{kind}-details/{ident} -->"


def p(text) -> str:
    return f'<p class="b-fight-details__table-text">{text}</p>'


def link(kind: str, ident: str, name: str) -> str:
    return f'<a href="https://www.ufcstats.com/{kind}-details/{ident}" class="b-link b-link_style_black">{name}</a>'


def pair(x, y) -> str:
    return f'<td class="b-fight-details__table-col">{p(x)}{p(y)}</td>'


def names(f1, f2) -> str:
    return f'<td class="b-fight-details__table-col l-page_align_left">{p(link("fighter", *f1))}{p(link("fighter", *f2))}</td>'


def event_row(fight_id, flag, f1, f2, weight="Middleweight", belt=False, method="U-DEC", rnd=3, time="5:00", flags=1):
    img = '<img src="./e_files/belt.667745c3d6ce.png" alt="Title fight" class="b-list__icon">' if belt else ""
    one = (f'<p class="b-fight-details__table-text"><a href="https://www.ufcstats.com/fight-details/{fight_id}" '
           f'class="b-flag"><i class="b-flag__inner"><i class="b-flag__text">{flag}<i class="b-flag__corner"></i></i></i></a></p>')
    flag_td = '<td class="b-fight-details__table-col">' + one * flags + "</td>"      # a draw or no contest shows the flag once per fighter
    cells = [flag_td, names(f1, f2), pair(0, 0), pair(10, 5), pair(0, 1), pair(0, 0), f'<td>{p(weight + "<br>" + img)}</td>',
             f"<td>{p(method)}</td>", f"<td>{p(rnd)}</td>", f"<td>{p(time)}</td>"]
    return f'<tr class="b-fight-details__table-row row-clickable" data-href="/fight-details/{fight_id}">' + "".join(cells) + "</tr>"


def event_html(eid, name, date_text, location, rows, comment_line=True):
    return (f"<!DOCTYPE html>\n{comment('event', eid) if comment_line else ''}\n<html><body><section>"
            f'<h2 class="b-content__title"><span class="b-content__title-highlight">{name}</span></h2><div class="b-fight-details">'
            f'<ul class="b-list__box-list"><li class="b-list__box-list-item"><i class="b-list__box-item-title">Date:</i> {date_text}</li>'
            f'<li class="b-list__box-list-item"><i class="b-list__box-item-title">Location:</i> {location}</li></ul>'
            f'<table class="b-fight-details__table b-fight-details__table_type_event-details"><thead><tr><th>W/L</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table></div></section></body></html>')


def rounds_for(n: int, k: int, ground=True) -> list[dict]:
    """Per-round numbers for fighter number k (0 or 1) that add up the way a real page does."""
    out = []
    for r in range(1, n + 1):
        land, att = 10 + r + 3 * k, 20 + r + 5 * k
        gl, ga = (1, 3) if ground else (0, 0)
        out.append({"kd": 1 if (r == 1 and k == 0) else 0, "sig": (land, att), "td": (1, 2) if (r == 2 and k == 1) else (0, 0), "sub": 1 if (r == 1 and k == 1) else 0,
                    "rev": 0, "ctrl": 30 if (r == 2 and k == 1) else 0, "head": (land - 6, att - 12), "body": (4, 8), "leg": (2, 4),
                    "distance": (land - 2 - gl, att - 4 - ga), "clinch": (2, 4), "ground": (gl, ga)})
    return out


def sums(rounds: list[dict], key: str):
    if key == "ctrl":
        return None if any(r[key] is None for r in rounds) else sum(r[key] for r in rounds)
    if key in ("kd", "sub", "rev"):
        return sum(r[key] for r in rounds)
    return (sum(r[key][0] for r in rounds), sum(r[key][1] for r in rounds))


def clock(sec) -> str:
    return "--" if sec is None else f"{sec // 60}:{sec % 60:02d}"


def of(t) -> str:
    return f"{t[0]} of {t[1]}"


def _totals_cells(persons, a, b) -> str:
    """Cells of one totals row from two dicts of values (the ten columns of the site's totals table)."""
    def col(key, fmt):
        return pair(fmt(a[key]), fmt(b[key]))
    return (f"<td>{p(link('fighter', persons[0][0], persons[0][1]))}{p(link('fighter', persons[1][0], persons[1][1]))}</td>"
            + col("kd", str) + col("sig", of) + pair("50%", "50%") + col("sig", of) + col("td", of) + pair("---", "---") + col("sub", str) + col("rev", str)
            + col("ctrl", clock))


def _sig_cells(persons, a, b) -> str:
    def col(key):
        return pair(of(a[key]), of(b[key]))
    return (f"<td>{p(link('fighter', persons[0][0], persons[0][1]))}{p(link('fighter', persons[1][0], persons[1][1]))}</td>"
            + col("sig") + pair("50%", "50%") + col("head") + col("body") + col("leg") + col("distance") + col("clinch") + col("ground"))


TOTAL_HEADS = ["Fighter", "KD", "Sig. str.", "Sig. str. %", "Total str.", "Td", "Td %", "Sub. att", "Rev.", "Ctrl"]
SIG_HEADS = ["Fighter", "Sig. str", "Sig. str. %", "Head", "Body", "Leg", "Distance", "Clinch", "Ground"]


def _thead(heads, extra="") -> str:
    return f'<thead class="{extra}"><tr>' + "".join(f"<th>{h}</th>" for h in heads) + "</tr></thead>"


def fight_html(fid, eid, ename, persons, method="Decision - Unanimous", rnd=3, time="5:00", time_format="3 Rnd (5-5-5)", title="Middleweight Bout",
               rounds=None, comment_line=True, drop=()):
    """persons: [(fighter id, name, 'W' or 'L'), (...)] in the order the page lists them. rounds: per-fighter per-round dicts (default: made up)."""
    rounds = rounds or [rounds_for(rnd, 0), rounds_for(rnd, 1)]
    n = len(rounds[0])
    ppl = [(x[0], x[1]) for x in persons]
    tot = [{k: sums(rounds[i], k) for k in ("kd", "sig", "td", "sub", "rev", "ctrl", "head", "body", "leg", "distance", "clinch", "ground")} for i in (0, 1)]
    head = "".join(f'<div class="b-fight-details__person"><i class="b-fight-details__person-status">{s}</i><h3><a class="b-fight-details__person-link" '
                   f'href="https://www.ufcstats.com/fighter-details/{i}">{nm}</a></h3></div>' for i, nm, s in persons)
    info = (f'<p><i class="b-fight-details__text-item_first"><i class="b-fight-details__label">Method:</i> <i>{method}</i></i>'
            f'<i class="b-fight-details__text-item"><i class="b-fight-details__label">Round:</i> {rnd}</i>'
            f'<i class="b-fight-details__text-item"><i class="b-fight-details__label">Time:</i> {time}</i>'
            f'<i class="b-fight-details__text-item"><i class="b-fight-details__label">Time format:</i> {time_format}</i>'
            f'<i class="b-fight-details__text-item"><i class="b-fight-details__label">Referee:</i> Some Ref</i></p>')

    def per_round(heads, cells, width):
        body = "".join(f'<tbody class="b-fight-details__table-row_type_head"><tr><th colspan="{width}">Round {r + 1}</th></tr></tbody><tbody><tr>'
                       f"{cells(ppl, rounds[0][r], rounds[1][r])}</tr></tbody>" for r in range(n))
        return f'<table class="b-fight-details__table js-fight-table">{_thead(heads, "b-fight-details__table-head_rnd")}{body}</table>'

    tables = {"totals": f'<table>{_thead(TOTAL_HEADS)}<tbody><tr>{_totals_cells(ppl, tot[0], tot[1])}</tr></tbody></table>',
              "round_totals": per_round(TOTAL_HEADS, _totals_cells, 10),
              "sig": f'<table>{_thead(SIG_HEADS)}<tbody><tr>{_sig_cells(ppl, tot[0], tot[1])}</tr></tbody></table>',
              "round_sig": per_round(SIG_HEADS, _sig_cells, 9)}
    return (f"<!DOCTYPE html>\n{comment('fight', fid) if comment_line else ''}\n<html><body><section>"
            f'<h2 class="b-content__title"><a href="https://www.ufcstats.com/event-details/{eid}" class="b-link">{ename}</a></h2>'
            f'<div class="b-fight-details"><div class="b-fight-details__persons">{head}</div>'
            f'<div class="b-fight-details__fight"><i class="b-fight-details__fight-title"><img alt="PERF"> {title}</i>'
            f'<div class="b-fight-details__content">{info}</div></div>' + "".join(v for k, v in tables.items() if k not in drop)
            + "</div></section></body></html>")


def fighter_html(fid, name, height="6' 4\"", reach='80"', stance="Switch", dob="Jul 22, 1989", drop=()):
    items = {"Height": height, "Weight": "185 lbs.", "Reach": reach, "STANCE": stance, "DOB": dob, "SLpM": "4.07"}
    lis = "".join(f'<li class="b-list__box-list-item"><i class="b-list__box-item-title">{k}:</i> {v}</li>' for k, v in items.items() if k not in drop)
    return (f"<!DOCTYPE html>\n{comment('fighter', fid)}\n<html><body><h2 class=\"b-content__title\"><span class=\"b-content__title-highlight\">{name}</span>"
            f'<span class="b-content__title-record">Record: 24-7-0</span></h2><ul class="b-list__box-list">{lis}</ul></body></html>')


# one invented card: Alpha beat Bravo (title bout, 5 rounds, the fight page lists the loser first), Charlie stopped Delta in round 2, Echo/Foxtrot drew
EID = hx(1)
ENAME = "UFC Fight Night: Alpha vs. Bravo"
A, B, C, D, E, F = (hx(3001), "Alpha One"), (hx(3002), "Bravo Two"), (hx(3003), "Charlie Three"), (hx(3004), "Delta Four"), (hx(3005), "Echo Five"), (hx(3006), "Foxtrot Six")
F1, F2, F3 = hx(2001), hx(2002), hx(2003)


def card(rows=None):
    return event_html(EID, ENAME, "December 05, 2026", "Riyadh, Saudi Arabia", rows if rows is not None else [
        event_row(F1, "Win", A, B, "Middleweight", True, "U-DEC", 5, "5:00"),
        event_row(F2, "Win", C, D, "Lightweight", False, "KO/TKO", 2, "2:11"),
        event_row(F3, "Draw", E, F, "Welterweight", False, "DRAW", 3, "5:00")])


def fight_one(**kw):
    base = dict(persons=[(B[0], B[1], "L"), (A[0], A[1], "W")], method="Decision - Unanimous", rnd=5, time="5:00",
                time_format="5 Rnd (5-5-5-5-5)", title="UFC Middleweight Title Bout")
    base.update(kw)
    return fight_html(F1, EID, ENAME, **base)


def fight_two(**kw):
    base = dict(persons=[(C[0], C[1], "W"), (D[0], D[1], "L")], method="KO/TKO", rnd=2, time="2:11", time_format="3 Rnd (5-5-5)", title="Lightweight Bout")
    base.update(kw)
    return fight_html(F2, EID, ENAME, **base)


def pages_of(*htmls) -> dict:
    out = {"events": {}, "fights": {}, "fighters": {}, "errors": [], "files": len(htmls)}
    for h in htmls:
        kind, ident = sp.page_id(h)
        out[kind + "s"][ident] = {"event": sp.parse_event, "fight": sp.parse_fight, "fighter": sp.parse_fighter}[kind](h)
    return out


def known(*people, url="http://ufcstats.com"):
    return {i: {"url": f"{url}/fighter-details/{i}", "name": nm, "height_cm": 180.0, "reach_cm": 183.0, "stance": "Orthodox", "dob": date(1990, 1, 2)}
            for i, nm in people}


def db_view(**kw):
    base = dict(fighters=known(A, B, C))
    base.update(kw)
    return imp.DbView(**base)


# ---------------------------------------------------------------------------------------------- the page reader
def test_a_saved_page_says_what_it_is_and_wrong_kinds_are_refused():
    assert sp.page_id(card()) == ("event", EID)
    assert sp.page_id(fight_one()) == ("fight", F1)
    assert sp.page_id(fighter_html(A[0], A[1])) == ("fighter", A[0])
    with pytest.raises(sp.PageError, match="this is a event page, not a fight page"):
        sp.parse_fight(card())
    with pytest.raises(sp.PageError, match="Webpage, Complete.*HTML only"):                     # Chrome's "HTML only" save leaves the line out
        sp.page_id(event_html(EID, ENAME, "December 05, 2026", "x", [], comment_line=False))
    with pytest.raises(sp.PageError, match="not an event, fight or fighter page"):
        sp.page_id("<!-- saved from url=(0040)https://www.ufcstats.com/statistics/events -->")


def test_the_event_page_gives_the_card_in_order_with_flags_weight_classes_and_title_bouts():
    ev = sp.parse_event(card())
    assert (ev["event_id"], ev["name"], ev["date"], ev["location"]) == (EID, ENAME, date(2026, 12, 5), "Riyadh, Saudi Arabia")
    b1, b2, b3 = ev["bouts"]
    assert (b1["fight_id"], b1["flag"], b1["weight_class"], b1["title"], b1["round"], b1["time"]) == (F1, "win", "Middleweight", True, 5, "5:00")
    assert b1["fighters"] == [A, B]                                                       # the site lists the winner first on the event page
    assert (b2["flag"], b2["weight_class"], b2["title"], b2["round"], b2["time"]) == ("win", "Lightweight", False, 2, "2:11")
    assert b3["flag"] == "draw"


def test_an_event_page_with_an_unknown_flag_or_the_wrong_number_of_columns_is_refused_not_guessed_at():
    with pytest.raises(sp.PageError, match="unknown result flag"):
        sp.parse_event(card([event_row(F1, "Overturned", A, B)]))
    broken = card([event_row(F1, "Win", A, B).replace("<td><p class=\"b-fight-details__table-text\">5:00</p></td>", "")])
    with pytest.raises(sp.PageError, match="columns"):
        sp.parse_event(broken)


def test_a_draw_or_no_contest_shows_its_flag_once_per_fighter_and_still_reads_as_one_flag():
    ev = sp.parse_event(card([event_row(F1, "NC", A, B, method="CNC", flags=2), event_row(F2, "Draw", C, D, method="S-DEC", flags=2)]))
    assert [b["flag"] for b in ev["bouts"]] == ["nc", "draw"]
    with pytest.raises(sp.PageError, match="unknown result flag"):                      # two different flags in one cell is not guessed at
        sp.parse_event(card([event_row(F1, "Win", A, B).replace("</td>", event_row(F1, "Loss", A, B).split("</td>")[0].split("<td")[1].split(">", 1)[1] + "</td>", 1)]))


def test_weight_class_text_is_cleaned_and_a_title_bout_noticed():
    assert sp.clean_weight_class("UFC Lightweight Title Bout") == ("Lightweight", True)
    assert sp.clean_weight_class("Middleweight Bout") == ("Middleweight", False)
    assert sp.clean_weight_class("Women's Strawweight") == ("Women's Strawweight", False)
    assert sp.clean_weight_class("UFC Interim Heavyweight Title Bout") == ("Heavyweight", True)
    assert sp.clean_weight_class("Catch Weight Bout") == ("Catch Weight", False)


def test_the_fight_page_gives_method_rounds_totals_and_the_distance_clinch_ground_attempts():
    f = sp.parse_fight(fight_one())
    assert (f["fight_id"], f["event_id"], f["method"], f["round"], f["time"], f["num_rounds"]) == (F1, EID, "Decision - Unanimous", 5, "5:00", 5)
    assert (f["weight_class"], f["title"]) == ("Middleweight", True)
    assert [(x["id"], x["status"]) for x in f["persons"]] == [(B[0], "L"), (A[0], "W")]      # the order the page lists them, not winner first
    r0, r1 = rounds_for(5, 0), rounds_for(5, 1)
    s0, s1 = f["stats"][B[0]], f["stats"][A[0]]
    assert (s0["sig_land"], s0["sig_att"]) == sums(r0, "sig") and (s1["sig_land"], s1["sig_att"]) == sums(r1, "sig")
    assert (s1["td_land"], s1["td_att"], s1["sub_att"], s0["kd"], s1["kd"]) == (1, 2, 1, 1, 0)
    assert s1["ctrl_sec"] == 30 and s0["ctrl_sec"] == 0
    assert (s0["dist_att"], s0["clinch_att"], s0["ground_att"]) == (sums(r0, "distance")[1], sums(r0, "clinch")[1], sums(r0, "ground")[1])
    assert s0["dist_att"] + s0["clinch_att"] + s0["ground_att"] == s0["sig_att"]                 # the three positions make up the significant strikes


def test_no_control_time_on_the_page_is_stored_as_empty_not_as_zero():
    r0, r1 = rounds_for(3, 0), rounds_for(3, 1)
    for rr in (r0, r1):
        for r in rr:
            r["ctrl"] = None
    html = fight_two(persons=[(C[0], C[1], "W"), (D[0], D[1], "L")], rnd=3, time="5:00", method="Decision - Unanimous", time_format="3 Rnd (5-5-5)", rounds=[r0, r1])
    f = sp.parse_fight(html)
    assert f["stats"][C[0]]["ctrl_sec"] is None and f["stats"][D[0]]["ctrl_sec"] is None


def test_a_page_whose_numbers_do_not_add_up_is_refused_with_the_stat_named():
    s0 = sums(rounds_for(5, 0), "sig")
    bad = fight_one().replace(of(s0), of((s0[0] + 1, s0[1])), 1)                                # the totals line differs from the rounds added up
    with pytest.raises(sp.PageError, match="do not add up.*significant strikes"):
        sp.parse_fight(bad)
    r = [rounds_for(5, 0), rounds_for(5, 1)]
    r[0][2]["clinch"] = (2, 9)                                                                  # positions no longer make up the significant strikes
    with pytest.raises(sp.PageError, match="do not add up"):
        sp.parse_fight(fight_one(rounds=r))


def test_a_fight_page_missing_tables_unknown_methods_or_wrong_round_lists_is_refused():
    with pytest.raises(sp.PageError, match="saved before the site posted the stats"):
        sp.parse_fight(fight_one(drop=("round_sig",)))
    with pytest.raises(sp.PageError, match="not one this importer knows"):
        sp.parse_fight(fight_one(method="Decision - Technical"))
    with pytest.raises(sp.PageError, match="ended in round 5"):
        sp.parse_fight(fight_one(rounds=[rounds_for(3, 0), rounds_for(3, 1)]))                  # the tables stop at round 3 but the fight went five
    with pytest.raises(sp.PageError, match="ended in round 5"):
        sp.parse_fight(fight_one().replace("Round 4", "Round 9"))
    with pytest.raises(sp.PageError, match="number of rounds"):
        sp.parse_fight(fight_one(time_format="No Time Limit"))


def test_the_fighters_must_be_in_the_same_order_in_every_table():
    html = fight_one()
    a_link, b_link = link("fighter", A[0], A[1]), link("fighter", B[0], B[1])
    swapped = html.replace(b_link + "</p>" + f'<p class="b-fight-details__table-text">{a_link}', a_link + "</p>" + f'<p class="b-fight-details__table-text">{b_link}', 1)
    assert swapped != html
    with pytest.raises(sp.PageError, match="same order"):
        sp.parse_fight(swapped)


def test_the_fighter_page_gives_bio_in_centimetres_and_dashes_become_empty():
    f = sp.parse_fighter(fighter_html(A[0], A[1]))
    assert (f["name"], f["height_cm"], f["reach_cm"], f["stance"], f["dob"]) == (A[1], 193.04, 203.2, "Switch", date(1989, 7, 22))
    g = sp.parse_fighter(fighter_html(D[0], D[1], height="--", reach="--", stance="--", dob="--"))
    assert (g["height_cm"], g["reach_cm"], g["stance"], g["dob"]) == (None, None, None, None)
    with pytest.raises(sp.PageError, match="no 'reach'"):
        sp.parse_fighter(fighter_html(A[0], A[1], drop=("Reach",)))


# ---------------------------------------------------------------------------------------------- planning an import
def test_a_complete_card_builds_the_rows_the_old_loader_wrote():
    pages = pages_of(card(), fight_one(), fight_two(), fighter_html(D[0], D[1], "5' 10\"", '72"', "Southpaw", "Mar 03, 1995"))
    (pl,) = imp.plan(pages, db_view(), TODAY)
    assert pl["status"] == "ready" and pl["new"] == 2 and pl["no_winner"] == ["Echo Five vs Foxtrot Six"]
    frows, ffrows = pl["rows"]
    assert len(frows) == 2 and len(ffrows) == 4
    f1 = frows[0]
    assert f1 == {"fight_url": f"http://ufcstats.com/fight-details/{F1}", "event_date": date(2026, 12, 5), "event_name": ENAME, "weight_class": "Middleweight",
                  "title_fight": True, "num_rounds": 5.0, "result": "Decision - Unanimous", "finish_round": 5, "finish_time": "5:00"}
    assert isinstance(f1["num_rounds"], float) and frows[1]["title_fight"] is False
    a_row, b_row = ffrows[0], ffrows[1]                                                         # side 1 is the winner (as in the stored data), whatever order the fight page lists them
    assert (a_row["fighter_name"], a_row["side"], a_row["won"]) == ("Alpha One", 1, 1)
    assert (b_row["fighter_name"], b_row["side"], b_row["won"]) == ("Bravo Two", 2, 0)
    assert b_row["sig_absorbed"] == a_row["sig_land"] and a_row["sig_absorbed"] == b_row["sig_land"]  # what you absorb is what the other landed
    assert (b_row["opp_td_land"], b_row["opp_td_att"]) == (a_row["td_land"], a_row["td_att"]) == (1, 2)
    assert a_row["fighter_url"] == f"http://ufcstats.com/fighter-details/{A[0]}" and a_row["height_cm"] == 180.0   # known fighter: stored URL and bio
    delta = ffrows[3]                                                                           # Charlie (winner) is row 2, Delta (loser) row 3
    assert (delta["fighter_name"], delta["height_cm"], delta["reach_cm"], delta["stance"], delta["dob"]) == ("Delta Four", 177.8, 182.88, "Southpaw", date(1995, 3, 3))
    assert delta["fighter_url"] == f"http://ufcstats.com/fighter-details/{D[0]}"                # a new fighter gets a URL in the database's style
    assert [r["side"] for r in ffrows] == [1, 2, 1, 2] and sum(r["won"] for r in ffrows) == 2


def test_urls_follow_the_style_already_in_the_database_and_a_known_fighter_keeps_the_stored_spelling():
    db = imp.DbView(fighters=known(A, B, C, url="http://www.ufcstats.com"), fight_base="http://www.ufcstats.com", fighter_base="http://www.ufcstats.com")
    db.fighters[A[0]]["name"] = "Alpha Won"
    pages = pages_of(card(), fight_one(), fight_two(), fighter_html(D[0], D[1]))
    (pl,) = imp.plan(pages, db, TODAY)
    assert pl["rows"][0][0]["fight_url"].startswith("http://www.ufcstats.com/fight-details/")
    names_used = [r["fighter_name"] for r in pl["rows"][1]]
    assert "Alpha Won" in names_used and "Alpha One" not in names_used
    assert pl["rows"][1][3]["fighter_url"].startswith("http://www.ufcstats.com/fighter-details/")


def test_an_incomplete_card_imports_nothing_at_all_because_a_half_imported_night_would_void_picks():
    pages = pages_of(card(), fight_one(), fighter_html(D[0], D[1]))                              # the second fight page was not saved
    (pl,) = imp.plan(pages, db_view(), TODAY)
    assert pl["status"] == "blocked" and pl["rows"] == ([], []) and pl["new"] == 0              # even the complete first fight is held back
    assert pl["need_fights"] == [("Charlie Three vs Delta Four", f"https://www.ufcstats.com/fight-details/{F2}")]


def test_a_fighter_new_to_the_database_needs_their_fighter_page_before_the_card_is_imported():
    pages = pages_of(card(), fight_one(), fight_two())
    (pl,) = imp.plan(pages, db_view(), TODAY)
    assert pl["status"] == "blocked" and pl["need_fighters"] == [(D[1], f"https://www.ufcstats.com/fighter-details/{D[0]}")] and pl["rows"] == ([], [])
    pages2 = pages_of(card(), fight_one(), fight_two(), fighter_html(D[0], D[1]))
    assert imp.plan(pages2, db_view(), TODAY)[0]["status"] == "ready"


def test_pages_that_disagree_with_each_other_block_the_event():
    def status_and_msg(fight2_html=None, fight1_html=None):
        pages = pages_of(card(), fight1_html or fight_one(), fight2_html or fight_two(), fighter_html(D[0], D[1]))
        (pl,) = imp.plan(pages, db_view(), TODAY)
        return pl["status"], " ".join(pl["problems"])
    st, msg = status_and_msg(fight2_html=fight_two(persons=[(C[0], C[1], "L"), (D[0], D[1], "W")]))
    assert st == "blocked" and "disagree about who won" in msg
    st, msg = status_and_msg(fight2_html=fight_two(persons=[(C[0], C[1], "W"), (E[0], E[1], "L")]))
    assert st == "blocked" and "different fighters" in msg
    st, msg = status_and_msg(fight2_html=fight_two(time="1:00"))
    assert st == "blocked" and "round 2 at 2:11" in msg and "1:00" in msg
    other = fight_html(F2, hx(99), "Some Other Card", [(C[0], C[1], "W"), (D[0], D[1], "L")], method="KO/TKO", rnd=2, time="2:11", time_format="3 Rnd (5-5-5)")
    st, msg = status_and_msg(fight2_html=other)
    assert st == "blocked" and "different event" in msg
    st, msg = status_and_msg(fight2_html=fight_two(persons=[(C[0], C[1], "W"), (D[0], D[1], "W")]))
    assert st == "blocked" and "one winner and one loser" in msg


def test_draws_and_no_contests_get_no_rows_and_do_not_block_the_card():
    rows = [event_row(F1, "Win", A, B, rnd=5, time="5:00"), event_row(F3, "NC", E, F, method="CNC", flags=2)]
    pages = pages_of(card(rows), fight_one())
    (pl,) = imp.plan(pages, db_view(), TODAY)
    assert pl["status"] == "ready" and pl["new"] == 1 and pl["no_winner"] == ["Echo Five vs Foxtrot Six"]


def test_a_fight_already_stored_is_skipped_and_when_its_page_is_saved_the_numbers_are_compared():
    f = sp.parse_fight(fight_one())
    ev = sp.parse_event(card())
    frow, ffrows = imp.build_rows(ev["bouts"][0], f, ev, db_view(), {})
    existing_ff = {(F1, r["fighter_url"].rsplit("/", 1)[1]): dict(r) for r in ffrows}
    db = db_view(fight_ids={F1}, existing_fights={F1: dict(frow)}, existing_ff=existing_ff)
    pages = pages_of(card([event_row(F1, "Win", A, B, "Middleweight", True, "U-DEC", 5, "5:00")]), fight_one())
    (pl,) = imp.plan(pages, db, TODAY)
    assert pl["status"] == "nothing new" and pl["compare"] == [("Alpha One vs Bravo Two", [])]   # agrees on every compared column
    existing_ff[(F1, A[0])]["sig_land"] += 3
    db.existing_fights[F1]["result"] = "KO/TKO"
    (pl2,) = imp.plan(pages, db, TODAY)
    label, diffs = pl2["compare"][0]
    assert any("result: stored 'KO/TKO'" in d for d in diffs) and any("Alpha One sig_land" in d for d in diffs)
    assert pl2["status"] == "nothing new"                                                       # a difference is reported, never "fixed"


def test_future_events_and_fully_stored_events_are_left_alone():
    pages = pages_of(card(), fight_one(), fight_two())
    (pl,) = imp.plan(pages, db_view(), date(2026, 12, 1))
    assert pl["status"] == "future" and pl["rows"] == ([], [])
    (pl2,) = imp.plan(pages, db_view(fight_ids={F1, F2}), TODAY)
    assert pl2["status"] == "nothing new"


def test_same_treats_empty_as_equal_only_to_empty_and_allows_a_tolerance():
    assert imp.same(None, float("nan")) and imp.same(None, None) and not imp.same(None, 0) and not imp.same(0, None)
    assert imp.same(193.04, 193.0, 1.0) and not imp.same(193.04, 195.0, 1.0)
    assert imp.same(True, 1) and not imp.same(True, 0) and imp.same("a", "a") and not imp.same("a", "b")
    assert imp.same(date(2020, 1, 1), date(2020, 1, 1)) and imp.same(5, 5.0)


def test_a_saved_fighter_page_is_compared_with_the_stored_bio():
    db = db_view()
    pages = pages_of(fighter_html(A[0], A[1], "5' 11\"", '71"', "Orthodox", "Jan 02, 1990"))        # 180.34 / 180.34 cm against 180.0 / 183.0 stored
    out = imp.compare_bios(pages, db)
    assert any("reach_cm" in x for x in out) and not any("height_cm" in x for x in out) and not any("stance" in x for x in out)


# ---------------------------------------------------------------------------------------------- the folder and the git guard
def test_the_saved_pages_must_stay_out_of_git(tmp_path):
    root = tmp_path / "project"
    (root / "saved_pages").mkdir(parents=True)
    assert not imp.ignored_by_git(root / "saved_pages", root)                                   # no .gitignore at all
    (root / ".gitignore").write_text("__pycache__/\n.env\n", encoding="utf-8")
    assert not imp.ignored_by_git(root / "saved_pages", root)
    (root / ".gitignore").write_text("__pycache__/\nsaved_pages/\n", encoding="utf-8")
    assert imp.ignored_by_git(root / "saved_pages", root)
    (root / "data" / "pages" / "dec").mkdir(parents=True)
    (root / ".gitignore").write_text("/data/\n", encoding="utf-8")
    assert imp.ignored_by_git(root / "data" / "pages" / "dec", root)                            # a parent folder is listed
    assert imp.ignored_by_git(tmp_path / "elsewhere", root)                                     # outside the project: nothing to ignore
    assert not imp.ignored_by_git(root, root)                                                   # the project folder itself is never "ignored"


def test_load_dir_reads_nested_folders_skips_the_browsers_files_folders_and_lists_unreadable_pages(tmp_path):
    (tmp_path / "dec05").mkdir()
    (tmp_path / "dec05" / "event.html").write_text(card(), encoding="utf-8")
    (tmp_path / "dec05" / "fight1.html").write_text(fight_one(), encoding="utf-8")
    (tmp_path / "dec05" / "fight1_files").mkdir()
    (tmp_path / "dec05" / "fight1_files" / "junk.html").write_text("<html>not a page</html>", encoding="utf-8")
    (tmp_path / "dec05" / "bad.html").write_text("<html><body>no comment here</body></html>", encoding="utf-8")
    (tmp_path / "dec05" / "notes.txt").write_text("hi", encoding="utf-8")
    pages = imp.load_dir(tmp_path)
    assert list(pages["events"]) == [EID] and list(pages["fights"]) == [F1] and pages["files"] == 3
    assert len(pages["errors"]) == 1 and pages["errors"][0][0] == "bad.html" and "saved from url" in pages["errors"][0][1]


def test_the_importer_never_imports_the_daily_jobs_modules():
    src = (ROOT / "pipeline" / "import_saved_pages.py").read_text(encoding="utf-8") + (ROOT / "pipeline" / "saved_pages.py").read_text(encoding="utf-8")
    assert "import auto_" not in src and "from auto_" not in src and "requests" not in src and "urlopen" not in src      # reads files only, no network


# ---------------------------------------------------------------------------------------------- a real Postgres, the real table layout
@contextmanager
def fresh_db():
    admin = sa.create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    name = f"isp_{uuid.uuid4().hex[:8]}"
    with admin.connect() as c:
        c.exec_driver_sql(f"CREATE DATABASE {name}")
    url = sa.engine.make_url(ADMIN_URL).set(database=name)
    eng = sa.create_engine(url)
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


def seed_history(eng, base="http://ufcstats.com"):
    """An earlier fight for Alpha, Bravo and Charlie, so they are known fighters with a bio and the URL style is set."""
    old = {"fight_url": f"{base}/fight-details/{hx(77)}", "event_date": date(2026, 11, 21), "event_name": "Old Card", "weight_class": "Middleweight",
           "title_fight": False, "num_rounds": 3.0, "result": "KO/TKO", "finish_round": 1, "finish_time": "1:00"}
    with eng.begin() as c:
        c.execute(sa.text("""INSERT INTO fights (fight_url, event_date, event_name, weight_class, title_fight, num_rounds, result, finish_round, finish_time)
                             VALUES (:fight_url, :event_date, :event_name, :weight_class, :title_fight, :num_rounds, :result, :finish_round, :finish_time)"""), old)
        for i, (fid, nm) in enumerate((A, B, C)):
            c.execute(sa.text("""INSERT INTO fighter_fights (fight_url, fighter_url, fighter_name, side, won, height_cm, reach_cm, stance, dob)
                                 VALUES (:fu, :u, :n, :s, :w, 180, 183, 'Orthodox', '1990-01-02')"""),
                      {"fu": old["fight_url"], "u": f"{base}/fighter-details/{fid}", "n": nm, "s": 1 + i % 2, "w": 1 if i == 0 else 0})


def write(folder: Path, **files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, html in files.items():
        (folder / f"{name}.html").write_text(html, encoding="utf-8")


@needs_postgres
def test_end_to_end_a_dry_run_writes_nothing_and_the_real_run_writes_the_rows_once(tmp_path, capsys):
    with fresh_db() as eng:
        seed_history(eng)
        write(tmp_path, event=card(), f1=fight_one(), f2=fight_two(), d=fighter_html(D[0], D[1], "5' 10\"", '72"', "Southpaw", "Mar 03, 1995"))
        assert imp.main(["--dir", str(tmp_path), "--dry-run"], engine=eng, today=TODAY) == 0
        assert "[dry run] would add 2 fight(s) (4 fighter rows)" in capsys.readouterr().out
        assert eng.connect().execute(sa.text("SELECT COUNT(*) FROM fights")).scalar() == 1

        assert imp.main(["--dir", str(tmp_path)], engine=eng, today=TODAY) == 0
        out = capsys.readouterr().out
        assert "Added 2 fight(s) (4 fighter rows)" in out
        with eng.connect() as c:
            assert c.execute(sa.text("SELECT COUNT(*) FROM fights")).scalar() == 3 and c.execute(sa.text("SELECT COUNT(*) FROM fighter_fights")).scalar() == 7
            r = c.execute(sa.text("SELECT * FROM fights WHERE fight_url LIKE :u"), {"u": f"%{F1}"}).mappings().one()
            assert (r["event_date"], r["title_fight"], r["num_rounds"], r["result"], r["finish_round"], r["finish_time"]) == (date(2026, 12, 5), True, 5.0, "Decision - Unanimous", 5, "5:00")
            a = c.execute(sa.text("SELECT * FROM fighter_fights WHERE fight_url LIKE :u AND fighter_name = 'Alpha One'"), {"u": f"%{F1}"}).mappings().one()
            assert (a["side"], a["won"], a["td_land"], a["td_att"], a["ctrl_sec"], a["height_cm"], a["dob"]) == (1, 1, 1, 2, 30, 180.0, date(1990, 1, 2))
            d = c.execute(sa.text("SELECT * FROM fighter_fights WHERE fighter_name = 'Delta Four'")).mappings().one()
            assert (d["height_cm"], d["stance"], d["dob"], d["fighter_url"]) == (177.8, "Southpaw", date(1995, 3, 3), f"http://ufcstats.com/fighter-details/{D[0]}")
        assert imp.main(["--dir", str(tmp_path)], engine=eng, today=TODAY) == 0                  # a second run: nothing new, no duplicates
        assert "nothing new" in capsys.readouterr().out
        assert eng.connect().execute(sa.text("SELECT COUNT(*) FROM fights")).scalar() == 3


@needs_postgres
def test_end_to_end_an_incomplete_card_writes_nothing_but_a_complete_one_beside_it_still_goes_in(tmp_path, capsys):
    other_eid, g1 = hx(5), hx(2101)
    other_event = event_html(other_eid, "UFC Other Night", "November 28, 2026", "Vegas", [event_row(g1, "Win", A, B, rnd=3, time="5:00")])
    other_fight = fight_html(g1, other_eid, "UFC Other Night", [(A[0], A[1], "W"), (B[0], B[1], "L")], method="Decision - Unanimous", rnd=3)
    with fresh_db() as eng:
        seed_history(eng)
        write(tmp_path, event=card(), f1=fight_one(), oevent=other_event, ofight=other_fight)    # the Dec 5 card lacks the second fight and Delta's page
        assert imp.main(["--dir", str(tmp_path)], engine=eng, today=TODAY) == 1                  # exit 1: something is incomplete
        out = capsys.readouterr().out
        assert "BLOCKED" in out and f"https://www.ufcstats.com/fight-details/{F2}" in out and f"https://www.ufcstats.com/fighter-details/{D[0]}" in out
        with eng.connect() as c:
            urls = [r[0] for r in c.execute(sa.text("SELECT fight_url FROM fights"))]
        assert any(g1 in u for u in urls) and not any(F1 in u for u in urls) and not any(F2 in u for u in urls)


@needs_postgres
def test_end_to_end_a_stored_fight_is_compared_with_its_saved_page_and_never_changed(tmp_path, capsys):
    with fresh_db() as eng:
        seed_history(eng)
        old = f"http://ufcstats.com/fight-details/{hx(77)}"
        old_event = event_html(hx(7), "Old Card", "November 21, 2026", "Vancouver", [event_row(hx(77), "Win", A, B, "Middleweight", False, "KO/TKO", 1, "1:00")])
        old_fight = fight_html(hx(77), hx(7), "Old Card", [(A[0], A[1], "W"), (B[0], B[1], "L")], method="KO/TKO", rnd=1, time="1:00", rounds=[rounds_for(1, 0), rounds_for(1, 1)])
        write(tmp_path, oevent=old_event, ofight=old_fight)
        assert imp.main(["--dir", str(tmp_path)], engine=eng, today=TODAY) == 0
        out = capsys.readouterr().out
        assert "already stored, DIFFERS from your page: Alpha One vs Bravo Two" in out             # the seed row has no stats, the page has them
        assert "Nothing to add." in out
        with eng.connect() as c:
            assert c.execute(sa.text("SELECT COUNT(*) FROM fights")).scalar() == 1 and c.execute(sa.text("SELECT result FROM fights WHERE fight_url = :u"), {"u": old}).scalar() == "KO/TKO"


def test_the_command_stops_for_a_missing_folder_a_folder_without_an_event_page_and_a_folder_git_would_publish(tmp_path, capsys, monkeypatch):
    assert imp.main(["--dir", str(tmp_path / "nope")], engine=object()) == 1
    assert "There is no folder" in capsys.readouterr().out
    write(tmp_path / "pages", f1=fight_one())
    assert imp.main(["--dir", str(tmp_path / "pages")], engine=object(), today=TODAY) == 1
    assert "No event page was found" in capsys.readouterr().out
    project = tmp_path / "project"
    (project / "saved_pages").mkdir(parents=True)
    monkeypatch.setattr(imp, "ROOT", project)
    assert imp.main(["--dir", str(project / "saved_pages")], engine=object()) == 1
    out = capsys.readouterr().out
    assert "does not list it" in out and 'Add-Content .gitignore "`nsaved_pages/"' in out


def test_the_runbook_explains_the_hand_saved_pages_route_and_its_limits():
    text = (ROOT / "docs" / "RUNBOOK.md").read_text(encoding="utf-8")
    for phrase in ("pages you saved yourself", "import_saved_pages.py", "saved_pages/", ".gitignore", "whole or not at all", "Terms of Use", "never commit the saved pages", "Webpage, Complete", "side 1 is the winner"):
        assert phrase in text, phrase


def test_the_winner_is_side_one_even_when_the_fight_page_lists_the_loser_first():
    f = sp.parse_fight(fight_one())
    assert [x["status"] for x in f["persons"]] == ["L", "W"]                                    # the page lists the loser first
    ev = sp.parse_event(card())
    _, rows = imp.build_rows(ev["bouts"][0], f, ev, db_view(), {})
    assert [(r["fighter_name"], r["side"], r["won"]) for r in rows] == [("Alpha One", 1, 1), ("Bravo Two", 2, 0)]
    f2 = sp.parse_fight(fight_one(persons=[(A[0], A[1], "W"), (B[0], B[1], "L")]))             # and when it lists the winner first
    _, rows2 = imp.build_rows(ev["bouts"][0], f2, ev, db_view(), {})
    assert [(r["fighter_name"], r["side"]) for r in rows2] == [("Alpha One", 1), ("Bravo Two", 2)]
