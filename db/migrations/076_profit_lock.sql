-- Migration 076: profit lock — bank part of a winner at a fixed R multiple.
--
-- ── WHY ──────────────────────────────────────────────────────────────────────
-- The 2026-11-27 audit (.gemini/reports/ai-strategies-demo-audit-2026-11-27.md)
-- found sol-ai-6486 trades reach ~1.1R in its favour on average but keep ~0.09R.
-- Replaying its 131 closed trades on 5m candles, keeping every real entry and every
-- real exit, and only adding "close half at +1.5R":
--     actual                     +56.97  PF 1.42  maxDD 13.35
--     50% off at 1.5R            +91.03  PF 1.70  maxDD 13.26
--     50% off at 1.5R + BE rest  +91.62  PF 1.70  maxDD 13.26
-- Moving the stop to break-even ALONE made it worse at every trigger tried
-- (BE at 1.0R: +44.75), so the stop move only happens together with the partial.
--
-- ── WHAT ─────────────────────────────────────────────────────────────────────
-- strategies.profit_lock_r          NULL = off. Trigger distance in R, where R is the
--                                   ORIGINAL stop distance of the opening order.
-- strategies.profit_lock_fraction   share of the position closed at the trigger.
-- strategies.profit_lock_stop_to_entry  after the partial, move the remaining stop to
--                                   the entry price (tighten-only).
-- strategy_positions.profit_lock_at claimed BEFORE any exchange call, so a crash or a
--                                   second reconciler pass can never fire it twice. A
--                                   failed close therefore misses the lock rather than
--                                   repeating it — the safe failure direction.
-- strategy_positions.profit_lock_note  what happened, for the dashboard and audits.

ALTER TABLE strategies
    ADD COLUMN IF NOT EXISTS profit_lock_r             numeric,
    ADD COLUMN IF NOT EXISTS profit_lock_fraction      numeric NOT NULL DEFAULT 0.5,
    ADD COLUMN IF NOT EXISTS profit_lock_stop_to_entry boolean NOT NULL DEFAULT true;

ALTER TABLE strategies DROP CONSTRAINT IF EXISTS strategies_profit_lock_chk;
ALTER TABLE strategies ADD CONSTRAINT strategies_profit_lock_chk CHECK (
    (profit_lock_r IS NULL OR (profit_lock_r > 0 AND profit_lock_r <= 10))
    AND profit_lock_fraction > 0 AND profit_lock_fraction < 1
);

ALTER TABLE strategy_positions
    ADD COLUMN IF NOT EXISTS profit_lock_at   timestamptz,
    ADD COLUMN IF NOT EXISTS profit_lock_note text;
