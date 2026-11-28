# Reorder model training

Trained 2026-11-28 21:04 UTC from the real warehouse
(`data/warehouse.duckdb`) — no synthetic data.

This supersedes the 2026-10-02 run, which used a deterministic 15% user sample (LightGBM validation AUC 0.8272 on that sample), and the 2026-10-07 full-frame run (LightGBM validation AUC 0.8170) whose booster and metrics were never saved. The scores below are the current shipped numbers. Note the frame differs from the Oct 7 run: that run built its frame from all 206,209 users, including ~75k test users with no train order (all-negative rows, 13,307,953 rows, positive rate 0.0623); this run uses only the 131,209 users with a train order (8,474,661 rows, positive rate 0.0978), which is the cleaner frame — the Oct 7 number is not directly comparable. The notebook's stored outputs still show the Oct 7 run.

## Setup
- Grain: one row per (user_id, product_id) bought at least once in prior
  orders; target = 1 if the product is in the user's train order.
- Sample: none — full frame: 131,209 users, 8,474,661 rows. Product features computed on the full warehouse; user / user-x-product features on all users with a train order.
- Split: 80/20 by user_id (no user on both sides), seed 42.
- Missing values (e.g. `avg_days_between` for single-order users) imputed
  with train medians (0 cells).
- Models: logistic-regression baseline (standardized) → LightGBM binary,
  lr=0.05, 64 leaves, up to 600 rounds, early stopping (50).

## Scores (validation)

| model | logloss | AUC | F1@0.5 |
|---|---|---|---|
| logreg | 0.2532 | 0.8232 | 0.2332 |
| lightgbm | 0.2477 | 0.8303 | 0.2569 |

LightGBM best iteration: 530.
Positive rate: train 0.0978, valid 0.0978.

## Top features (gain)

| # | feature | gain |
|---|---|---|
| 1 | orders_since_last | 3,516,795 |
| 2 | uxp_order_rate | 2,605,900 |
| 3 | uxp_n_bought | 891,598 |
| 4 | prod_reorder_rate | 445,599 |
| 5 | user_reorder_ratio | 220,823 |
| 6 | uxp_n_reordered | 215,987 |
| 7 | n_orders | 132,397 |
| 8 | n_buyers | 124,086 |
| 9 | avg_days_between | 79,604 |
| 10 | prod_avg_cart_pos | 71,878 |

## Artifacts
- `models/reorder_lgbm.txt` — trained booster
- `models/metrics.json` — metrics, importances, impute medians, params
