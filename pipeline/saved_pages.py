#!/usr/bin/env python3
"""
saved_pages.py - read ufcstats.com pages that you saved yourself from your own browser (Ctrl+S, "Save as type": Webpage, Complete).

Nothing in this file touches the network: it only reads files you already saved. It is the reader half of import_saved_pages.py.

It is strict on purpose. A page that does not look the way this file expects raises PageError, and the importer then imports nothing for that
event, because a half-imported night would make the graders void picks for bouts that were merely missing (see docs/RUNBOOK.md).

Three kinds of page are read:
    event page    one per card: the date, the place and every bout (who won, the method, round and time)
    fight page    one per bout: totals and per-round tables, including the distance / clinch / ground split and control time
    fighter page  one per fighter, and only needed for a fighter who is not in the database yet: height, reach, stance, date of birth

Each saved page starts with a comment "saved from url=(...)https://www.ufcstats.com/<kind>-details/<id>", which is how the page's own id is found.
Chrome and Edge write that line when you save with "Webpage, Complete"; "Webpage, HTML only" leaves it out, and so do some other browsers. A page without it is refused with a message saying so.
"""
from __future__ import annotations

import re
from datetime import date, datetime

from bs4 import BeautifulSoup


class PageError(ValueError):
    """A saved page is not what the reader expects (wrong kind of page, a missing table, numbers that do not add up)."""


SAVED_FROM = re.compile(r"<!--\s*saved from url=\(\d+\)\s*(\S+?)\s*-->", re.I)
ID_RE = re.compile(r"/(event|fight|fighter)-details/([0-9a-f]{16})\b")

# The wording ufcstats uses for a decided bout, which is also what the database holds in fights.result. Anything else stops the import for that
# event with a message, so a new wording is noticed instead of being stored under a guess.
KNOWN_RESULTS = ("Decision - Unanimous", "Decision - Split", "Decision - Majority", "KO/TKO", "TKO - Doctor's Stoppage", "Submission", "DQ")
FLAGS = {"win": "win", "loss": "loss", "draw": "draw", "nc": "nc"}


# ---------------------------------------------------------------------------------------------- small helpers
def _t(el) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el is not None else ""


def _flag_text(td) -> str:
    """The result flag of an event row, lower-cased. A win shows one flag (the first-listed fighter's); a draw or a no contest shows
    the same flag once per fighter, so identical repeats count as one. Two different flags are refused."""
    words = [_t(el).lower() for el in td.select(".b-flag__text")] or [_t(td).lower()]
    return words[0] if len(set(words)) == 1 else " ".join(words)


def _int(s: str) -> int:
    s = s.strip()
    if re.fullmatch(r"\d+", s):
        return int(s)
    raise PageError(f"expected a whole number, found {s!r}")


def _of(s: str) -> tuple[int, int]:
    """'114 of 202' -> (114, 202)."""
    m = re.fullmatch(r"(\d+)\s+of\s+(\d+)", s.strip())
    if not m:
        raise PageError(f"expected a 'landed of attempted' pair like '12 of 30', found {s!r}")
    return int(m.group(1)), int(m.group(2))


def _clock(s: str) -> int | None:
    """'1:52' -> 112 seconds. '--' (the site shows no control time) -> None, which is stored as empty, not as zero."""
    s = s.strip()
    if s in ("--", "---", ""):
        return None
    m = re.fullmatch(r"(\d+):(\d{2})", s)
    if not m:
        raise PageError(f"expected a time like 1:52, found {s!r}")
    return int(m.group(1)) * 60 + int(m.group(2))


def _two(td) -> list[str]:
    """A table cell holds one line per fighter. Exactly two are expected."""
    ps = [_t(p) for p in td.find_all("p")]
    if len(ps) != 2:
        raise PageError(f"expected two lines (one per fighter) in a table cell, found {len(ps)}")
    return ps


def _people(td) -> list[tuple[str, str]]:
    """[(fighter id, name), (fighter id, name)] from the links in a cell."""
    out = []
    for a in td.find_all("a"):
        m = ID_RE.search(a.get("href", ""))
        if m and m.group(1) == "fighter":
            out.append((m.group(2), _t(a)))
    if len(out) != 2:
        raise PageError(f"expected two fighter links in a table cell, found {len(out)}")
    return out


def _labels(root) -> dict[str, str]:
    """{'date': 'December 05, 2026', 'location': '...'} from the 'Label: value' list items the site uses."""
    out = {}
    for lab in root.select("i.b-list__box-item-title"):
        li = lab.find_parent("li")
        if li is None:
            continue
        out[_t(lab).rstrip(":").strip().lower()] = _t(li).replace(_t(lab), "", 1).strip()
    return out


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def page_id(html: str) -> tuple[str, str]:
    """('event' | 'fight' | 'fighter', the 16-character id) of a saved page, from its 'saved from' comment."""
    m = SAVED_FROM.search(html[:4000])
    if not m:
        raise PageError("no 'saved from url' line at the top: save the page again with Ctrl+S in Chrome or Edge, choosing 'Save as type: Webpage, Complete' ('HTML only' leaves the line out)")
    m2 = ID_RE.search(m.group(1))
    if not m2:
        raise PageError(f"saved from {m.group(1)}, which is not an event, fight or fighter page")
    return m2.group(1), m2.group(2)


def _expect(html: str, kind: str) -> str:
    k, ident = page_id(html)
    if k != kind:
        raise PageError(f"this is a {k} page, not a {kind} page")
    return ident


def _date(text: str) -> date:
    for fmt in ("%B %d, %Y", "%b. %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    raise PageError(f"could not read the date {text!r}")


def clean_weight_class(text: str) -> tuple[str, bool]:
    """('Middleweight', False) from 'Middleweight' and ('Lightweight', True) from 'UFC Lightweight Title Bout'."""
    title = bool(re.search(r"\btitle\b", text, re.I))
    t = re.sub(r"^\s*UFC\s+", "", text.strip(), flags=re.I)
    t = re.sub(r"^Interim\s+", "", t, flags=re.I)
    t = re.sub(r"\s*(Title\s+)?Bout\s*$", "", t, flags=re.I).strip()
    return t, title


# ---------------------------------------------------------------------------------------------- event page
def parse_event(html: str) -> dict:
    """{'event_id', 'name', 'date', 'location', 'bouts': [{'fight_id', 'flag', 'fighters', 'weight_class', 'title', 'round', 'time'}]}.
    The flag is the first-listed fighter's: 'win' means the first fighter won (the site lists the winner first), 'draw' and 'nc' have no winner."""
    event_id = _expect(html, "event")
    soup = _soup(html)
    name = _t(soup.select_one("h2.b-content__title"))
    if not name:
        raise PageError("no event name found")
    labels = _labels(soup)
    if "date" not in labels:
        raise PageError("no event date found")
    bouts = []
    for tr in soup.select("tr.row-clickable"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) != 10:
            raise PageError(f"an event row has {len(tds)} columns, expected 10 (W/L, fighters, KD, STR, TD, SUB, weight class, method, round, time)")
        m = ID_RE.search(tr.get("data-href", "")) or ID_RE.search(" ".join(a.get("href", "") for a in tds[0].find_all("a")))
        if not m or m.group(1) != "fight":
            raise PageError("an event row has no fight link")
        flag_text = _flag_text(tds[0])
        if flag_text not in FLAGS:
            raise PageError(f"unknown result flag {flag_text!r} on the event page (expected Win, Draw or NC for the first-listed fighter)")
        wc_cell = tds[6]
        wc, title = clean_weight_class(_t(wc_cell))
        if any("belt" in (i.get("src", "") + i.get("alt", "")).lower() or "title" in i.get("alt", "").lower() for i in wc_cell.find_all("img")):
            title = True
        bouts.append({"fight_id": m.group(2), "flag": FLAGS[flag_text], "fighters": _people(tds[1]), "weight_class": wc, "title": title,
                      "round": _int(_t(tds[8])), "time": _t(tds[9])})
    return {"event_id": event_id, "name": name, "date": _date(labels["date"]), "location": labels.get("location", ""), "bouts": bouts}


# ---------------------------------------------------------------------------------------------- fight page
def _classify(table) -> str | None:
    heads = [_t(th) for th in table.select("thead th")]
    per_round = "js-fight-table" in (table.get("class") or [])
    if "Total str." in heads:
        return "round_totals" if per_round else "totals"
    if "Distance" in heads:
        return "round_sig" if per_round else "sig"
    return None


def _round_rows(table) -> dict[int, list]:
    """{1: [td, td, ...], 2: [...]} from a per-round table, whose rounds are a 'Round N' header block followed by a data block."""
    out, current = {}, None
    for tb in table.find_all("tbody"):
        th = tb.find("th")
        if th is not None and re.fullmatch(r"Round\s+(\d+)", _t(th)):
            current = int(re.search(r"\d+", _t(th)).group(0))
            continue
        tr = tb.find("tr")
        if tr is not None and current is not None:
            out[current] = tr.find_all("td", recursive=False)
            current = None
    return out


def _row(table):
    rows = table.select("tbody tr")
    if len(rows) != 1:
        raise PageError(f"expected one data row in a totals table, found {len(rows)}")
    return rows[0].find_all("td", recursive=False)


def _tot(tds, i: int) -> dict:
    if len(tds) != 10:
        raise PageError(f"a totals row has {len(tds)} columns, expected 10")
    return {"kd": _int(_two(tds[1])[i]), "sig": _of(_two(tds[2])[i]), "td": _of(_two(tds[5])[i]), "sub_att": _int(_two(tds[7])[i]),
            "rev": _int(_two(tds[8])[i]), "ctrl": _clock(_two(tds[9])[i])}


def _sig(tds, i: int) -> dict:
    if len(tds) != 9:
        raise PageError(f"a significant strikes row has {len(tds)} columns, expected 9")
    return {"sig": _of(_two(tds[1])[i]), "head": _of(_two(tds[3])[i]), "body": _of(_two(tds[4])[i]), "leg": _of(_two(tds[5])[i]),
            "distance": _of(_two(tds[6])[i]), "clinch": _of(_two(tds[7])[i]), "ground": _of(_two(tds[8])[i])}


def _check_order(td, ids: list[str], where: str) -> None:
    if [i for i, _ in _people(td)] != ids:
        raise PageError(f"the fighters in the {where} are not in the same order as at the top of the page")


def parse_fight(html: str) -> dict:
    """One bout: who fought (in the order the page lists them), who won, the method, and for each fighter the totals plus the per-round
    distance / clinch / ground attempts. Raises PageError when the page's own numbers disagree with each other."""
    fight_id = _expect(html, "fight")
    soup = _soup(html)
    link = soup.select_one("h2.b-content__title a[href*='event-details']")
    m = ID_RE.search(link.get("href", "")) if link is not None else None
    if not m:
        raise PageError("no link back to the event")
    persons = []
    for div in soup.select("div.b-fight-details__person"):
        a = div.select_one("a.b-fight-details__person-link")
        pm = ID_RE.search(a.get("href", "")) if a is not None else None
        if not pm:
            raise PageError("a fighter at the top of the page has no link")
        persons.append({"id": pm.group(2), "name": _t(a), "status": _t(div.select_one("i.b-fight-details__person-status")).upper()})
    if len(persons) != 2:
        raise PageError(f"expected two fighters at the top of the page, found {len(persons)}")
    ids = [p["id"] for p in persons]

    info = {}
    for lab in soup.select("i.b-fight-details__label"):
        key = _t(lab).rstrip(":").strip().lower()
        info[key] = _t(lab.parent).replace(_t(lab), "", 1).strip()
    for needed in ("method", "round", "time", "time format"):
        if needed not in info:
            raise PageError(f"no '{needed}' on the fight page")
    method = info["method"]
    if method not in KNOWN_RESULTS:
        raise PageError(f"the method {method!r} is not one this importer knows ({', '.join(KNOWN_RESULTS)}); send the page so it can be added")
    nr = re.search(r"(\d+)\s*Rnd", info["time format"])
    if not nr:
        raise PageError(f"could not read the number of rounds from {info['time format']!r}")
    rnd = _int(info["round"])
    title_text = _t(soup.select_one("i.b-fight-details__fight-title"))
    wc, title = clean_weight_class(title_text)

    tables = {}
    for t in soup.find_all("table"):
        kind = _classify(t)
        if kind and kind not in tables:
            tables[kind] = t
    missing = [k for k in ("totals", "round_totals", "sig", "round_sig") if k not in tables]
    if missing:
        raise PageError("the statistics tables are missing (" + ", ".join(missing) + "); the page may have been saved before the site posted the stats")

    totals_td, sig_td = _row(tables["totals"]), _row(tables["sig"])
    _check_order(totals_td[0], ids, "totals table")
    _check_order(sig_td[0], ids, "significant strikes table")
    rt, rs = _round_rows(tables["round_totals"]), _round_rows(tables["round_sig"])
    if sorted(rt) != list(range(1, rnd + 1)) or sorted(rs) != list(range(1, rnd + 1)):
        raise PageError(f"the per-round tables list rounds {sorted(rt)} and {sorted(rs)}, but the fight ended in round {rnd}")

    stats, problems = {}, []
    for i, pid in enumerate(ids):
        tot, sg = _tot(totals_td, i), _sig(sig_td, i)
        rounds_t = {n: _tot(rt[n], i) for n in rt}
        rounds_s = {n: _sig(rs[n], i) for n in rs}
        for n in rounds_t:
            _check_order(rt[n][0], ids, f"round {n} totals")
            _check_order(rs[n][0], ids, f"round {n} significant strikes")
        who = persons[i]["name"]

        def add(label, a, b):
            if a != b:
                problems.append(f"{who}: {label} {a} on the totals line but {b} when the rounds are added up")

        add("knockdowns", tot["kd"], sum(r["kd"] for r in rounds_t.values()))
        add("sub attempts", tot["sub_att"], sum(r["sub_att"] for r in rounds_t.values()))
        for k in (0, 1):
            add(f"significant strikes ({'landed' if k == 0 else 'attempted'})", tot["sig"][k], sum(r["sig"][k] for r in rounds_t.values()))
            add(f"takedowns ({'landed' if k == 0 else 'attempted'})", tot["td"][k], sum(r["td"][k] for r in rounds_t.values()))
            for part in ("distance", "clinch", "ground"):
                add(f"{part} ({'landed' if k == 0 else 'attempted'})", sg[part][k], sum(r[part][k] for r in rounds_s.values()))
            add(f"head+body+leg ({'landed' if k == 0 else 'attempted'})", sg["sig"][k], sg["head"][k] + sg["body"][k] + sg["leg"][k])
            add(f"distance+clinch+ground ({'landed' if k == 0 else 'attempted'})", sg["sig"][k], sg["distance"][k] + sg["clinch"][k] + sg["ground"][k])
            add(f"significant strikes ({'landed' if k == 0 else 'attempted'}) in the two tables", tot["sig"][k], sg["sig"][k])
        if tot["ctrl"] is not None and all(r["ctrl"] is not None for r in rounds_t.values()):
            add("control time (seconds)", tot["ctrl"], sum(r["ctrl"] for r in rounds_t.values()))
        stats[pid] = {"kd": tot["kd"], "sig_land": tot["sig"][0], "sig_att": tot["sig"][1], "td_land": tot["td"][0], "td_att": tot["td"][1],
                      "sub_att": tot["sub_att"], "ctrl_sec": tot["ctrl"],
                      "dist_att": sum(r["distance"][1] for r in rounds_s.values()), "clinch_att": sum(r["clinch"][1] for r in rounds_s.values()),
                      "ground_att": sum(r["ground"][1] for r in rounds_s.values())}
    if problems:
        raise PageError("the page's numbers do not add up: " + "; ".join(problems[:4]) + ("; ..." if len(problems) > 4 else ""))
    return {"fight_id": fight_id, "event_id": m.group(2), "event_name": _t(link), "persons": persons, "method": method, "round": rnd,
            "time": info["time"], "num_rounds": int(nr.group(1)), "weight_class": wc, "title": title, "stats": stats}


# ---------------------------------------------------------------------------------------------- fighter page
def _match_or_none(text: str, pattern: str):
    if text.strip() in ("--", "---", ""):
        return None
    m = re.fullmatch(pattern, text.strip())
    if not m:
        raise PageError(f"could not read {text!r}")
    return m


def parse_fighter(html: str) -> dict:
    """{'fighter_id', 'name', 'height_cm', 'reach_cm', 'stance', 'dob'}; a value the site shows as '--' is None."""
    fighter_id = _expect(html, "fighter")
    soup = _soup(html)
    name = _t(soup.select_one("span.b-content__title-highlight"))
    if not name:
        raise PageError("no fighter name found")
    lab = _labels(soup)
    for needed in ("height", "reach", "stance", "dob"):
        if needed not in lab:
            raise PageError(f"no '{needed}' on the fighter page")
    h = _match_or_none(lab["height"], r"(\d+)'\s*(\d+)\"")
    height = round((int(h.group(1)) * 12 + int(h.group(2))) * 2.54, 2) if h else None
    r = _match_or_none(lab["reach"], r"(\d+(?:\.\d+)?)\"")
    reach = round(float(r.group(1)) * 2.54, 2) if r else None
    stance = lab["stance"].strip() if lab["stance"].strip() not in ("--", "") else None
    dob = _date(lab["dob"]) if lab["dob"].strip() not in ("--", "") else None
    return {"fighter_id": fighter_id, "name": name, "height_cm": height, "reach_cm": reach, "stance": stance, "dob": dob}
