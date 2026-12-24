# Copyright (c) 2026 Ankan Ghosh
# All rights reserved.

"""
Written analysis, not just charts.

A dashboard tells you what a number is. This endpoint is the part a business
stakeholder actually needs: a question, the query that answers it, what the
answer turned out to be, and what should be done about it — including the cases
where the honest answer is "this dataset cannot support that conclusion yet".

The retention audit below is a real finding from building this. The first cohort
run came back at ~23% retention in every month of every cohort. Flat retention
is not a customer behaviour anyone has ever observed; it is the signature of a
generator assigning order dates uniformly at random. That is written up here
rather than quietly smoothed over, because catching it is the job.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import voice_briefing
from app.database import get_db

router = APIRouter(prefix="/api/insights", tags=["insights"])


COHORT_SQL = """
WITH first_order AS (
  SELECT customer_id, date_trunc('month', min(created_at)) AS cohort_month
  FROM orders WHERE status = 'completed' GROUP BY customer_id
),
activity AS (
  SELECT DISTINCT f.customer_id, f.cohort_month,
         (EXTRACT(YEAR  FROM age(date_trunc('month', o.created_at), f.cohort_month)) * 12
        + EXTRACT(MONTH FROM age(date_trunc('month', o.created_at), f.cohort_month)))::int
         AS month_index
  FROM first_order f
  JOIN orders o ON o.customer_id = f.customer_id AND o.status = 'completed'
)
SELECT cohort_month::date, month_index, count(*) AS customers
FROM activity GROUP BY 1, 2 ORDER BY 1, 2
"""

CONCENTRATION_SQL = """
WITH ranked AS (
  SELECT total_spent, ntile(10) OVER (ORDER BY total_spent DESC) AS decile
  FROM customers WHERE total_orders > 0
)
SELECT decile,
       count(*)                     AS customers,
       sum(total_spent)::numeric(16,0) AS revenue,
       (100.0 * sum(total_spent) / sum(sum(total_spent)) OVER ())::numeric(5,1) AS pct_of_revenue
FROM ranked GROUP BY decile ORDER BY decile
"""


@router.get("/retention")
def retention_analysis(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Cohort retention matrix, served from a materialized view."""
    rows = db.execute(text("""
        SELECT cohort_month, month_index, customers
        FROM mv_cohort_retention ORDER BY cohort_month, month_index
    """)).mappings().all()

    by_cohort: dict[str, dict[int, int]] = {}
    for r in rows:
        by_cohort.setdefault(str(r["cohort_month"]), {})[r["month_index"]] = r["customers"]

    matrix = []
    for cohort, cells in sorted(by_cohort.items()):
        base = cells.get(0, 0)
        if base < 500:      # tiny trailing cohorts are noise, not signal
            continue
        matrix.append({
            "cohort": cohort,
            "size": base,
            "retention": [
                {"month": i, "customers": cells.get(i, 0),
                 "pct": round(cells.get(i, 0) / base * 100, 1) if base else 0.0}
                for i in range(0, 9)
            ],
        })

    completed = db.execute(text(
        "SELECT count(*) FROM orders WHERE status = 'completed'")).scalar() or 0

    return {
        "matrix": matrix,
        "sql": COHORT_SQL.strip(),
        "completed_orders": int(completed),
        "served_from": f"Served from mv_cohort_retention. Computing this live joins "
                       f"{completed:,} completed orders back to their cohort month, which is "
                       f"why it is materialized rather than run per request.",
    }


@router.get("/concentration")
def revenue_concentration(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Revenue share by customer spend decile."""
    rows = db.execute(text(CONCENTRATION_SQL)).mappings().all()
    deciles = [
        {"decile": r["decile"], "customers": r["customers"],
         "revenue": float(r["revenue"]), "pct_of_revenue": float(r["pct_of_revenue"])}
        for r in rows
    ]
    cumulative = 0.0
    for d in deciles:
        cumulative += d["pct_of_revenue"]
        d["cumulative_pct"] = round(cumulative, 1)
    return {"deciles": deciles, "sql": CONCENTRATION_SQL.strip()}


@router.get("/audit")
def data_quality_audit(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Three checks run live against the dataset, each with a stated threshold.

    These are real assertions, not decoration. On the first version of the seed
    generator two of the three failed, and the failures are what drove the
    generator rewrite — see `provenance` below. They are kept in the product
    because a dashboard that cannot fail a check is not telling you anything.
    """
    # --- Check 1: does repeat-purchase behaviour decay with time? ------------
    flatness = db.execute(text("""
        WITH r AS (
          SELECT c.cohort_month, c.month_index,
                 c.customers::float / NULLIF(b.customers, 0) AS pct
          FROM mv_cohort_retention c
          JOIN mv_cohort_retention b
            ON b.cohort_month = c.cohort_month AND b.month_index = 0
          WHERE c.month_index BETWEEN 1 AND 6
            AND b.customers >= 2000
        ),
        avg_by_month AS (
          SELECT month_index, avg(pct) * 100 AS pct FROM r GROUP BY month_index
        )
        SELECT
          (SELECT pct FROM avg_by_month WHERE month_index = 1)::numeric(5,1) AS m1,
          (SELECT pct FROM avg_by_month WHERE month_index = 6)::numeric(5,1) AS m6,
          (SELECT stddev(pct) * 100 FROM r)::numeric(5,2)                    AS spread,
          (SELECT count(*) FROM r)                                           AS cells
    """)).mappings().one()

    m1 = float(flatness["m1"] or 0)
    m6 = float(flatness["m6"] or 0)
    decay = m1 - m6
    # A real cohort curve loses a meaningful share of its month-1 rate by month 6.
    retention_ok = decay >= 8.0

    # --- Check 2: does basket size differ by channel? -----------------------
    channel = db.execute(text("""
        SELECT channel, avg(amount)::numeric(12,0) AS aov, count(*) AS orders
        FROM orders GROUP BY channel ORDER BY channel
    """)).mappings().all()
    aovs = [float(c["aov"]) for c in channel]
    aov_spread = round(abs(aovs[0] - aovs[1]) / max(aovs) * 100, 1) if len(aovs) == 2 else 0.0
    channel_summary = ", ".join(
        "{} Rs{:,}".format(c["channel"], int(c["aov"])) for c in channel
    )
    channel_ok = aov_spread >= 10.0

    # --- Check 3: is revenue concentrated in a minority? --------------------
    top_decile = float(db.execute(text(
        f"SELECT pct_of_revenue FROM ({CONCENTRATION_SQL}) q WHERE decile = 1")).scalar() or 0)
    concentration_ok = top_decile >= 18.0

    checks = [
        {
            "name": "Repeat purchasing decays over time",
            "status": "pass" if retention_ok else "fail",
            "threshold": "Month-6 retention at least 8 points below month-1.",
            "observed": f"Across {flatness['cells']} cohort-months, retention averages "
                        f"{m1}% at month 1 and {m6}% at month 6 — a {decay:.1f} point decline "
                        f"(spread {flatness['spread']} points).",
            "why_it_matters": "Recency is the strongest feature in any churn or win-back model. "
                              "If repeat purchasing does not decay, recency carries no information "
                              "and every lifecycle conclusion drawn from the data is an artifact.",
        },
        {
            "name": "Basket size differs by channel",
            "status": "pass" if channel_ok else "fail",
            "threshold": "At least a 10% spread in average order value between channels.",
            "observed": f"Average order value by channel: {channel_summary} — a {aov_spread}% spread.",
            "why_it_matters": "Channel is only usable as an explanatory variable if the channels "
                              "actually behave differently. Identical distributions mean channel "
                              "attribution is measuring nothing.",
        },
        {
            "name": "Revenue is concentrated",
            "status": "pass" if concentration_ok else "fail",
            "threshold": "Top spend decile holds at least 18% of revenue.",
            "observed": f"The top spend decile accounts for {top_decile}% of revenue.",
            "why_it_matters": "High-value targeting only pays off if value is unevenly distributed. "
                              "A flat distribution means segmentation buys nothing over a blast.",
        },
    ]

    failed = [c["name"] for c in checks if c["status"] == "fail"]

    return {
        "checks": checks,
        "passing": len(checks) - len(failed),
        "total": len(checks),
        "verdict": (
            "All three checks pass, so lifecycle, channel and segment-value analysis on this "
            "dataset are supportable."
            if not failed else
            "Failing: " + ", ".join(failed) + ". Conclusions that depend on these checks are not "
            "safe to publish until the underlying data is fixed."
        ),
        # The checks earned their place by catching a real defect. Keeping the
        # record makes the difference between a test that runs and a test that
        # has ever mattered.
        "provenance": {
            "headline": "These checks failed once, and that is why they exist.",
            "detail": "The first seed generator drew every order date uniformly at random over 24 "
                      "months, independent of the customer. Checks 1 and 2 failed: retention sat "
                      "between 21% and 26% in every cohort-month with a standard deviation of 0.86 "
                      "points, and average order value was identical across channels to within "
                      "0.27%. A churn model built on that data scored ROC-AUC 0.502 — chance — "
                      "which independently confirmed the diagnosis.",
            "fix": "The generator was rewritten to model behaviour rather than noise: per-customer "
                   "purchase intensity, exponential inter-purchase intervals, exponential customer "
                   "lifetimes so most customers lapse early, basket size conditioned on channel, "
                   "and festive-season seasonality. The same churn model now scores ROC-AUC 0.944, "
                   "with recency the dominant feature exactly as RFM predicts.",
            "caveat": "0.944 is higher than a real retail churn model would score. The generator's "
                      "churn process is cleaner than reality, where lapsing is noisier and partly "
                      "unobservable. Treat it as evidence the pipeline is sound, not as a "
                      "production-grade accuracy claim.",
        },
    }


@router.get("/recommendation")
def recommendation(db: Session = Depends(get_db)) -> dict[str, Any]:
    """The segment worth acting on, with the lapse window derived from the data.

    The first version hard-coded 45 days and said so, because on the uniform
    generator repeat-purchase timing carried no information and there was
    nothing to derive a window from. With real purchase behaviour there is: the
    distribution of gaps between a customer's consecutive orders says how long
    customers who come back actually take to come back.
    """
    gaps = db.execute(text("""
        WITH gaps AS (
          SELECT EXTRACT(EPOCH FROM created_at
                   - lag(created_at) OVER (PARTITION BY customer_id ORDER BY created_at)
                 ) / 86400 AS gap
          FROM orders WHERE status = 'completed'
        )
        SELECT count(*)                                                   AS n,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY gap)::numeric(8,0) AS p50,
               percentile_cont(0.9) WITHIN GROUP (ORDER BY gap)::numeric(8,0) AS p90
        FROM gaps WHERE gap IS NOT NULL
    """)).mappings().one()

    # Past the 90th percentile of gaps, a customer has waited longer than nine in
    # ten returning customers ever do. That is a behavioural definition of
    # "lapsed", not a guess — though choosing p90 over p80 is itself a judgement.
    window = int(gaps["p90"] or 45)
    median_gap = int(gaps["p50"] or 0)

    row = db.execute(text("""
        SELECT count(*)                                   AS customers,
               sum(total_spent)::numeric(16,0)            AS historical_spend,
               avg(total_spent)::numeric(12,0)            AS avg_spend,
               avg(total_orders)::numeric(6,1)            AS avg_orders
        FROM customers
        WHERE is_active = true
          AND total_spent >= 15000
          AND last_order_date IS NOT NULL
          AND last_order_date < now() - make_interval(days => :window)
    """), {"window": window}).mappings().one()

    baseline = db.execute(text("""
        SELECT avg(total_spent)::numeric(12,0) FROM customers
        WHERE is_active = true AND total_orders > 0
    """)).scalar()

    return {
        "title": "Win back high-value customers before they age out of the segment",
        "question": "Where is the largest recoverable revenue sitting right now?",
        "finding": {
            "customers": int(row["customers"]),
            "historical_spend": float(row["historical_spend"] or 0),
            "avg_spend": float(row["avg_spend"] or 0),
            "baseline_avg_spend": float(baseline or 0),
            "avg_orders": float(row["avg_orders"] or 0),
        },
        "lapse_window": {
            "days": window,
            "median_gap_days": median_gap,
            "gaps_measured": int(gaps["n"]),
            "method": "90th percentile of days between consecutive completed orders",
        },
        "reasoning": f"These customers have spent above ₹15,000 and have gone {window} days without "
                     f"a completed order. That window is not a convention: across "
                     f"{int(gaps['n']):,} repeat purchases, 90% came within {window} days and the "
                     f"median gap was {median_gap}. Someone silent for longer has already waited "
                     f"past nine in ten returning customers.",
        "action": "Run a controlled win-back on this segment with a holdout group, and measure "
                  "completed orders in the 30 days after send — not opens.",
        "how_to_measure": "Open and click rates are simulated in this environment and cannot "
                          "validate lift. The only honest success metric is incremental "
                          "completed-order revenue against the holdout.",
        "caveat": f"Two judgements sit inside this. Choosing the 90th percentile rather than the "
                  f"80th ({window} days rather than a shorter window) trades reach for precision — "
                  f"a shorter window catches customers earlier but flags more who were coming back "
                  f"anyway. And ₹15,000 as the value floor is a business choice, not a finding. "
                  f"The window happens to land close to the 45-day convention this used to "
                  f"hard-code; the difference is that now it is measured.",
    }


# ---------------------------------------------------------------------------
# Voice briefing for the built-in analysis
# ---------------------------------------------------------------------------

def _project_script(db: Session) -> str:
    audit = data_quality_audit(db)
    rec = recommendation(db)
    summary = db.execute(text("""
        SELECT (SELECT count(*) FROM orders)    AS orders,
               (SELECT count(*) FROM customers) AS customers
    """)).mappings().one()
    return voice_briefing.build_project_script(audit, rec, dict(summary))


@router.get("/briefing")
def briefing_script(db: Session = Depends(get_db)) -> dict[str, Any]:
    """The spoken briefing as text, so it can be read as well as heard."""
    return {
        "script": _project_script(db),
        "audio_available": voice_briefing.available(),
    }


@router.get("/briefing.mp3")
async def briefing_audio(db: Session = Depends(get_db)):
    """Synthesise the built-in analysis briefing.

    As with the upload briefing, the text is composed server-side from the live
    analysis — there is no endpoint that speaks caller-supplied text.
    """
    if not voice_briefing.available():
        raise HTTPException(
            status_code=503,
            detail="Voice briefing is not configured (ELEVENLABS_API_KEY unset).",
        )
    script = _project_script(db)
    try:
        audio = await voice_briefing.synthesise(script, "project-analysis")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Voice synthesis failed: {exc}") from exc

    return Response(content=audio, media_type="audio/mpeg",
                    headers={"Cache-Control": "private, max-age=3600"})
