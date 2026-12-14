"""Step `results`: download the latest results from Kaggle, add them, grade the locked picks and score the new fights."""
from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import sqlalchemy as sa

import bout_results
import model_distance
import model_distance_v2
import model_v2
import model_v3
import update_from_csv
from auto_common import Report


KAGGLE_DATASET = "scarekrow/ufc-data"


# ----------------------------------------------------------------------------------------------
# step: results
# ----------------------------------------------------------------------------------------------
def kaggle_configured() -> bool:
    """Kaggle's current single token (KAGGLE_API_TOKEN), or the older username + key pair."""
    return bool(os.getenv("KAGGLE_API_TOKEN", "").strip() or (os.getenv("KAGGLE_USERNAME", "").strip() and os.getenv("KAGGLE_KEY", "").strip()))


def kaggle_api():
    """An authenticated Kaggle client. The Kaggle package calls exit() when it cannot sign in, which would end the whole
    run, so that is turned into an ordinary error that fails only this step."""
    from kaggle.api.kaggle_api_extended import KaggleApi            # imported here so the rest works without it
    api = KaggleApi()
    try:
        api.authenticate()
    except (Exception, SystemExit) as exc:
        raise RuntimeError(f"Kaggle did not accept the token ({type(exc).__name__}). Check the KAGGLE_API_TOKEN secret.") from None
    return api


def step_results(engine, today: date, rep: Report, dry_run: bool, workdir: Path) -> None:
    with engine.connect() as conn:
        pending = conn.execute(sa.text("""SELECT COUNT(*) FROM upcoming_picks_v2 WHERE graded_at IS NULL AND status = 'locked' AND event_date < :t"""),
                               {"t": today}).scalar()
        newest = conn.execute(sa.text("SELECT MAX(event_date) FROM fights")).scalar()
    if dry_run and kaggle_configured():          # a harmless look (lists the dataset's files, downloads nothing) proves the token works
        try:
            files = getattr(kaggle_api().dataset_list_files(KAGGLE_DATASET), "files", None)
            rep.add("Kaggle access", f"the token works; {KAGGLE_DATASET} lists {len(files) if files is not None else 'some'} file(s)")
        except Exception as exc:
            rep.add("Kaggle access", f"FAILED: {str(exc)[:200]}")
            rep.need(f"Kaggle: {str(exc)[:160]}")
    if not pending:
        rep.add("Results", f"No locked picks are waiting for results (dataset runs through {newest}).")
        return
    csv, why = None, None
    if not kaggle_configured():
        why = "no Kaggle token is set"
    elif dry_run:
        rep.add("Results", f"{pending} locked picks are waiting for results. Would download {KAGGLE_DATASET}, add new fights, grade, and score them.")
        return
    else:
        try:
            api = kaggle_api()
            dest = workdir / "kaggle"
            dest.mkdir(parents=True, exist_ok=True)
            api.dataset_download_files(KAGGLE_DATASET, path=str(dest), unzip=True, quiet=True)
            csv = next((p for p in dest.rglob("*.csv") if "full_data" in p.name.lower()), None) or next(iter(dest.rglob("*.csv")), None)
            if csv is None:
                raise RuntimeError("the downloaded dataset contains no CSV file")
        except Exception as exc:                  # the dataset is gone, private, or the token is refused: fall back to Wikipedia for results
            why = f"{type(exc).__name__}: {str(exc)[:120]}"
            csv = None
    if csv is None and dry_run:
        rep.add("Results", f"{pending} locked picks are waiting for results, but {why}. A real run would read the results from Wikipedia instead (grading only).")
        rep.need(f"Results: {why}. A real run falls back to Wikipedia results; fighter statistics stay frozen until the Kaggle dataset (or another source) is back.")
        return
    if csv is not None:
        rc = update_from_csv.main(["--csv", str(csv)])
        if rc not in (0, None):
            raise RuntimeError(f"update_from_csv returned {rc}")
    else:
        import requests
        import provisional                         # Wikipedia event pages: who won, how, which round. Never touches the `fights` table.
        session = requests.Session()
        s = provisional.fetch_and_store(engine, today, lambda title: provisional.wiki_html(title, session))
        rep.add("Results source: Wikipedia (fallback)", f"the fights dataset could not be downloaded ({why})", provisional.summary_line(s),
                f"Fighter statistics and the model's features were NOT updated; they stay as of {newest}.")
        rep.need(f"The fights dataset could not be downloaded ({why}), so results came from Wikipedia: picks are still graded, but fighter statistics are frozen as of {newest}. "
                 "See docs/RUNBOOK.md, 'The results source went away'.")
        if s["unreadable"]:
            rep.need("Wikipedia pages that could not be read: " + ", ".join(s["unreadable"]))
    for fn, label in ((lambda: model_v2.main(["grade"]), "grade v2"), (lambda: model_v3.main(["grade"]), "grade v3"),
                      (lambda: model_v2.main(["backtest"]), "score new fights (v2)"),
                      (lambda: model_distance.main(["grade"]), "grade goes-the-distance predictions"),
                      (lambda: model_distance.main(["backtest"]), "score new fights (goes the distance)"),
                      (lambda: model_distance_v2.main(["grade"]), "grade market-informed goes-the-distance predictions"),
                      (lambda: model_distance_v2.main(["backtest"]), "score new fights (market-informed goes the distance)"),
                      (lambda: bout_results.main(["record", "--today", today.isoformat()]), "record how bouts ended (for the friends' game)")):
        rc = fn()
        if rc not in (0, None):
            raise RuntimeError(f"{label} returned {rc}")
    with engine.connect() as conn:
        left = conn.execute(sa.text("""SELECT COUNT(*) FROM upcoming_picks_v2 WHERE graded_at IS NULL AND status = 'locked' AND event_date < :t"""),
                            {"t": today}).scalar()
    if csv is not None:
        rep.add("Results", f"downloaded {csv.name}; {pending - left} picks graded, {left} still waiting for the dataset to include their event")
        try:                                       # the real dataset is back: check it agrees with what Wikipedia said while it was away
            import provisional
            rec = provisional.reconcile(engine)
            if rec["confirmed"] or rec["disagree"]:
                rep.add("Wikipedia results checked against the dataset", f"{rec['confirmed']} agree; {len(rec['disagree'])} disagree; {rec['waiting']} not in the dataset yet", *rec["disagree"][:5])
            if rec["disagree"]:
                rep.need(f"{len(rec['disagree'])} result(s) read from Wikipedia disagree with the dataset (first: {rec['disagree'][0]}). Picks graded on them may be wrong.")
        except Exception as exc:
            rep.add("Wikipedia results checked against the dataset", f"the check could not run ({type(exc).__name__})")
    else:
        rep.add("Results", f"{pending - left} picks graded from Wikipedia results, {left} still waiting")
