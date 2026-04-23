"""
realtime/transaction_gate.py
─────────────────────────────────────────────────────────────────────────────
Classify-then-gate filter for the Kafka consumer.

Determines whether a transaction should be scored in real-time (immediate
PulseEngine.process) or deferred to the End-of-Day (EOD) batch scorer.

Decision logic:
  1. ALWAYS_SCORE_REALTIME categories → score immediately (stress / relief)
  2. DEFER_TO_EOD categories → skip scoring, write raw txn only
  3. AMOUNT_GATED categories → score only if amount > 2× baseline average

This reduces unnecessary model inference and DB load for routine
transactions (groceries, fuel, dining) while ensuring high-signal
events (failed EMIs, lending app activity) are never delayed.
─────────────────────────────────────────────────────────────────────────────
"""
from __future__ import annotations

import json
from typing import Optional

from enrichment.transaction_classifier import classify_transaction
from enrichment.transaction_category import TransactionCategory


# ── Category buckets ──────────────────────────────────────────────────────

# Always score immediately — these are high-signal stress or relief events
ALWAYS_SCORE_REALTIME = frozenset({
    "FAILED_EMI_DEBIT",     # missed payment — critical stress
    "LENDING_APP_DEBIT",    # borrowing from digital lender
    "LENDING_APP_CREDIT",   # receiving loan disbursement
    "SALARY_CREDIT",        # income confirmation — relief
    "EMI_DEBIT",            # on-time EMI — relief
    "INVESTMENT_DEBIT",     # SIP / MF — wealth building
    "ATM_WITHDRAWAL",       # borderline — cash drain patterns
})

# Always defer — negligible score impact, pure noise
DEFER_TO_EOD = frozenset({
    "GROCERY",
    "OTT",
    "UNKNOWN",
    "GENERAL_CREDIT",
})

# Defer unless the amount is abnormally large for this customer
AMOUNT_GATED = frozenset({
    "FUEL",
    "ECOMMERCE",
    "FOOD_DELIVERY",
    "GENERAL_DEBIT",
    "UTILITY_PAYMENT",
})

# Multiplier: if txn amount > BASELINE_MULTIPLIER × customer avg → score now
BASELINE_MULTIPLIER = 2.0


# ── Gate function ─────────────────────────────────────────────────────────

def should_score_realtime(
    category: TransactionCategory,
    amount: float,
    customer_id: str,
    redis_client=None,
    conn=None,
) -> bool:
    """
    Decide whether this transaction warrants immediate model scoring.

    Returns True  → route to PulseEngine.process() (realtime scoring)
    Returns False → write raw transaction only, defer to EOD batch
    """
    cat_name = category.category

    if cat_name in ALWAYS_SCORE_REALTIME:
        return True

    if cat_name in DEFER_TO_EOD:
        return False

    if cat_name in AMOUNT_GATED:
        baseline_avg = _get_baseline_avg_amount(customer_id, redis_client, conn)
        if baseline_avg is not None and baseline_avg > 0:
            return amount > BASELINE_MULTIPLIER * baseline_avg
        # No baseline → can't prove it's abnormal → defer to EOD
        return False

    # Any unknown / new category → defer to be safe
    return False


def _get_baseline_avg_amount(
    customer_id: str,
    redis_client=None,
    conn=None,
) -> Optional[float]:
    """
    Retrieve the customer's baseline average transaction amount.
    Checks Redis cache first, falls back to DB.
    """
    # Try Redis cache
    if redis_client:
        try:
            cached = redis_client.get(f"baseline:{customer_id}")
            if cached:
                data = json.loads(cached)
                means = data.get("feature_means", {})
                avg = means.get("avg_txn_amount") or means.get("mean_txn_amount")
                if avg is not None:
                    return float(avg)
        except Exception:
            pass

    # Fallback to DB
    if conn:
        try:
            from psycopg2.extras import RealDictCursor
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute("""
                SELECT feature_means
                FROM customer_baselines
                WHERE customer_id = %s AND is_active = TRUE
                LIMIT 1
            """, (customer_id,))
            row = cur.fetchone()
            cur.close()
            if row and row["feature_means"]:
                means = row["feature_means"]
                if isinstance(means, str):
                    means = json.loads(means)
                avg = means.get("avg_txn_amount") or means.get("mean_txn_amount")
                if avg is not None:
                    return float(avg)
        except Exception:
            pass

    return None
