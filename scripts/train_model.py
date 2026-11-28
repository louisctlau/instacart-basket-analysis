"""Train the reorder prediction model.

Grain: one row per (user_id, product_id) where the user bought the product
at least once in prior orders. Target: 1 if the product appears in the
user's train order, else 0.

Sampling (memory-bounded): deterministic 15% sample of users WITH a train
order via ``hash(user_id) % 100 < 15`` (~19.7k users, ~1.3M pairs).
Product-level features are computed on the FULL warehouse; user and
user-x-product features only for sampled users. No leakage: every feature
comes from eval_set='prior' orders; the target from eval_set='train'.

``--full-frame`` trains on ALL users with a train order (~131k users,
~13.3M pairs) with the same 80/20 by-user split, seed 42, and params.
The Oct 7 full-frame run (LightGBM AUC 0.8170) was never saved back
into this script; this flag is how it is reproduced and shipped.

Pipeline: logreg baseline -> LightGBM (early stopping) -> metrics.

Saves:
    models/reorder_lgbm.txt   trained LightGBM booster
    models/metrics.json       validation metrics, importances, impute medians
    models/TRAINING.md        training notes

    python scripts/train_model.py [--full-frame]
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import duckdb
import lightgbm as lgb
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import f1_score, log_loss, roc_auc_score
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "data" / "warehouse.duckdb"
MODELS = BASE / "models"

FEATURES = [
    "n_orders", "avg_days_between", "user_reorder_ratio", "avg_basket_size",
    "n_buyers", "prod_reorder_rate", "prod_avg_cart_pos",
    "uxp_n_bought", "uxp_n_reordered", "uxp_reorder_ratio",
    "uxp_avg_cart_pos", "orders_since_last", "uxp_order_rate",
]

LGBM_PARAMS = {
    "objective": "binary",
    "metric": "binary_logloss",
    "learning_rate": 0.05,
    "num_leaves": 64,
    "feature_fraction": 0.8,
    "bagging_fraction": 0.8,
    "bagging_freq": 1,
    "verbosity": -1,
    "seed": 42,
}


def build_frame(con: duckdb.DuckDBPyConnection,
                full_frame: bool = False) -> pd.DataFrame:
    if full_frame:
        # All users that have a train order (no sampling).
        con.execute(
            """CREATE TEMP TABLE sample_users AS
               SELECT DISTINCT user_id FROM orders
               WHERE eval_set = 'train'"""
        )
        n_users = con.execute("SELECT COUNT(*) FROM sample_users").fetchone()[0]
        print(f"full frame users: {n_users:,}", flush=True)
    else:
        # Deterministic 15% sample of users that have a train order.
        con.execute(
            """CREATE TEMP TABLE sample_users AS
               SELECT DISTINCT user_id FROM orders
               WHERE eval_set = 'train' AND hash(user_id) % 100 < 15"""
        )
        n_users = con.execute("SELECT COUNT(*) FROM sample_users").fetchone()[0]
        print(f"sampled users: {n_users:,}", flush=True)

    # Product features on the FULL warehouse (cheap GROUP BY, no sampling).
    con.execute(
        """CREATE TEMP TABLE prod_feat AS
           SELECT op.product_id,
                  COUNT(DISTINCT o.user_id) AS n_buyers,
                  AVG(op.reordered) AS prod_reorder_rate,
                  AVG(op.add_to_cart_order) AS prod_avg_cart_pos
           FROM order_products__prior op
           JOIN orders o ON o.order_id = op.order_id
           GROUP BY 1"""
    )

    # User features, sampled users only.
    con.execute(
        """CREATE TEMP TABLE user_feat AS
           WITH u AS (
             SELECT o.user_id,
                    COUNT(DISTINCT o.order_id) AS n_orders,
                    AVG(o.days_since_prior_order) AS avg_days_between,
                    SUM(op.reordered) * 1.0 / COUNT(*) AS user_reorder_ratio
             FROM orders o
             JOIN order_products__prior op ON op.order_id = o.order_id
             WHERE o.eval_set = 'prior' AND o.user_id IN (SELECT user_id FROM sample_users)
             GROUP BY 1
           ),
           basket AS (
             SELECT o.user_id, AVG(cnt) AS avg_basket_size
             FROM orders o
             JOIN (SELECT order_id, COUNT(*) AS cnt
                   FROM order_products__prior GROUP BY 1) c
               ON c.order_id = o.order_id
             WHERE o.eval_set = 'prior' AND o.user_id IN (SELECT user_id FROM sample_users)
             GROUP BY 1
           )
           SELECT u.*, b.avg_basket_size
           FROM u JOIN basket b USING (user_id)"""
    )

    # User-x-product features, sampled users only.
    con.execute(
        """CREATE TEMP TABLE uxp_feat AS
           WITH ranked AS (
             SELECT o.user_id, op.product_id, op.reordered,
                    op.add_to_cart_order, o.order_number,
                    MAX(o.order_number) OVER (PARTITION BY o.user_id) AS user_max_n
             FROM order_products__prior op
             JOIN orders o ON o.order_id = op.order_id
             WHERE o.user_id IN (SELECT user_id FROM sample_users)
           )
           SELECT user_id, product_id,
                  COUNT(*) AS uxp_n_bought,
                  SUM(reordered) AS uxp_n_reordered,
                  SUM(reordered) * 1.0 / COUNT(*) AS uxp_reorder_ratio,
                  AVG(add_to_cart_order) AS uxp_avg_cart_pos,
                  MIN(user_max_n - order_number) AS orders_since_last
           FROM ranked
           GROUP BY 1, 2"""
    )

    # Target: products in each sampled user's train order.
    con.execute(
        """CREATE TEMP TABLE target AS
           SELECT o.user_id, op.product_id, 1 AS y
           FROM order_products__train op
           JOIN orders o ON o.order_id = op.order_id
           WHERE o.user_id IN (SELECT user_id FROM sample_users)"""
    )

    df = con.execute(
        """SELECT x.user_id, x.product_id,
                  u.n_orders, u.avg_days_between, u.user_reorder_ratio,
                  u.avg_basket_size,
                  p.n_buyers, p.prod_reorder_rate, p.prod_avg_cart_pos,
                  x.uxp_n_bought, x.uxp_n_reordered, x.uxp_reorder_ratio,
                  x.uxp_avg_cart_pos, x.orders_since_last,
                  x.uxp_n_bought * 1.0 / u.n_orders AS uxp_order_rate,
                  CASE WHEN t.y = 1 THEN 1 ELSE 0 END AS y
           FROM uxp_feat x
           JOIN user_feat u USING (user_id)
           JOIN prod_feat p USING (product_id)
           LEFT JOIN target t USING (user_id, product_id)"""
    ).df()
    df["y"] = df["y"].astype("int8")
    return df


def evaluate(y_true: pd.Series, proba) -> dict:
    pred = (proba >= 0.5).astype(int)
    return {
        "logloss": round(float(log_loss(y_true, proba)), 4),
        "auc": round(float(roc_auc_score(y_true, proba)), 4),
        "f1": round(float(f1_score(y_true, pred)), 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full-frame", action="store_true",
                        help="train on all users with a train order "
                             "(default: deterministic 15%% sample)")
    args = parser.parse_args()
    full_frame = args.full_frame
    print(f"mode: {'FULL FRAME' if full_frame else '15% sample'}", flush=True)

    MODELS.mkdir(exist_ok=True)
    t0 = datetime.now(timezone.utc)
    print(f"[{t0:%H:%M:%S}] building feature frame ...", flush=True)
    con = duckdb.connect(str(DB), read_only=True)
    df = build_frame(con, full_frame=full_frame)
    con.close()
    print(f"frame: {df.shape[0]:,} rows x {df.shape[1]} cols | "
          f"positive rate {df['y'].mean():.4f}", flush=True)

    # Split by user: no user on both sides.
    users = df["user_id"].unique()
    tr_u, va_u = train_test_split(users, test_size=0.2, random_state=42)
    tr = df["user_id"].isin(tr_u)
    n_tr_u, n_va_u = len(tr_u), len(va_u)
    X_tr, y_tr = df.loc[tr, FEATURES], df.loc[tr, "y"]
    X_va, y_va = df.loc[~tr, FEATURES], df.loc[~tr, "y"]
    print(f"train users {n_tr_u:,} ({len(X_tr):,} rows) | "
          f"valid users {n_va_u:,} ({len(X_va):,} rows)", flush=True)

    # Impute with TRAIN medians (single-prior-order users lack avg_days_between).
    medians = X_tr.median(numeric_only=True)
    n_missing = int(X_tr.isna().sum().sum())
    X_tr = X_tr.fillna(medians)
    X_va = X_va.fillna(medians)
    print(f"imputed {n_missing:,} missing cells with train medians", flush=True)

    print("training logreg baseline ...", flush=True)
    scaler = StandardScaler().fit(X_tr)
    logreg = LogisticRegression(max_iter=500, C=1.0).fit(
        scaler.transform(X_tr), y_tr)
    m_logreg = evaluate(y_va, logreg.predict_proba(scaler.transform(X_va))[:, 1])
    print("logreg:", m_logreg, flush=True)

    print("training lightgbm ...", flush=True)
    dtrain = lgb.Dataset(X_tr, label=y_tr)
    dvalid = lgb.Dataset(X_va, label=y_va, reference=dtrain)
    gbm = lgb.train(
        LGBM_PARAMS, dtrain, num_boost_round=600, valid_sets=[dvalid],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )
    proba = gbm.predict(X_va, num_iteration=gbm.best_iteration)
    m_lgbm = evaluate(y_va, proba)
    print("lightgbm:", m_lgbm, f"(best_iter={gbm.best_iteration})", flush=True)

    imp = (pd.Series(gbm.feature_importance(importance_type="gain"), index=FEATURES)
             .sort_values(ascending=False))
    print("\ntop features (gain):")
    print(imp.head(10).round(0).astype(int).to_string())

    frame_block = {
        "method": ("full frame — all users with a train order"
                   if full_frame else
                   "hash(user_id) % 100 < 15 over users with a train order"),
        "n_users": int(n_tr_u + n_va_u),
        "n_users_train": int(n_tr_u),
        "n_users_valid": int(n_va_u),
        "n_rows_train": int(len(X_tr)),
        "n_rows_valid": int(len(X_va)),
        "positive_rate_train": round(float(y_tr.mean()), 4),
        "positive_rate_valid": round(float(y_va.mean()), 4),
    }
    gbm.save_model(str(MODELS / "reorder_lgbm.txt"))
    metrics = {
        "trained_at_utc": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model_file": "models/reorder_lgbm.txt",
        "grain": "one row per (user_id, product_id) bought >=1x in prior orders",
        "target": "1 if product in user's train order else 0",
        "frame": frame_block,
        "features": FEATURES,
        "impute_medians": {k: round(float(v), 4) for k, v in medians.items()},
        "logreg_baseline": m_logreg,
        "lightgbm": {**m_lgbm, "best_iteration": int(gbm.best_iteration),
                     "params": LGBM_PARAMS},
        "top_features_gain": [
            {"feature": f, "gain": int(g)} for f, g in imp.head(10).items()
        ],
    }
    (MODELS / "metrics.json").write_text(json.dumps(metrics, indent=2))

    top_lines = "\n".join(
        f"| {i+1} | {f} | {g:,} |" for i, (f, g)
        in enumerate((f, int(g)) for f, g in imp.head(10).items()))
    if full_frame:
        sample_lines = (
            f"- Sample: none — full frame: {n_tr_u + n_va_u:,} users, "
            f"{len(X_tr) + len(X_va):,} rows. Product features computed on "
            f"the full warehouse; user / user-x-product features on all "
            f"users with a train order.")
        history_lines = (
            "\nThis supersedes the 2026-10-02 run, which used a deterministic "
            "15% user sample (LightGBM validation AUC 0.8272 on that sample), "
            "and the 2026-10-07 full-frame run (LightGBM validation AUC "
            "0.8170) whose booster and metrics were never saved. The "
            "full-frame scores below are the numbers quoted in the README, "
            "notebooks, and resume.\n")
    else:
        sample_lines = (
            f"- Sample: deterministic 15% of users with a train order "
            f"(`hash(user_id) % 100 < 15`) → {n_tr_u + n_va_u:,} users, "
            f"{len(X_tr) + len(X_va):,} rows. Product features computed on "
            f"the full warehouse; user / user-x-product features on sampled "
            f"users only.")
        history_lines = ""
    (MODELS / "TRAINING.md").write_text(
        f"""# Reorder model training

Trained {t0:%Y-%m-%d %H:%M} UTC from the real warehouse
(`data/warehouse.duckdb`) — no synthetic data.
{history_lines}
## Setup
- Grain: one row per (user_id, product_id) bought at least once in prior
  orders; target = 1 if the product is in the user's train order.
{sample_lines}
- Split: 80/20 by user_id (no user on both sides), seed 42.
- Missing values (e.g. `avg_days_between` for single-order users) imputed
  with train medians ({n_missing:,} cells).
- Models: logistic-regression baseline (standardized) → LightGBM binary,
  lr=0.05, 64 leaves, up to 600 rounds, early stopping (50).

## Scores (validation)

| model | logloss | AUC | F1@0.5 |
|---|---|---|---|
| logreg | {m_logreg['logloss']} | {m_logreg['auc']} | {m_logreg['f1']} |
| lightgbm | {m_lgbm['logloss']} | {m_lgbm['auc']} | {m_lgbm['f1']} |

LightGBM best iteration: {gbm.best_iteration}.
Positive rate: train {y_tr.mean():.4f}, valid {y_va.mean():.4f}.

## Top features (gain)

| # | feature | gain |
|---|---|---|
{top_lines}

## Artifacts
- `models/reorder_lgbm.txt` — trained booster
- `models/metrics.json` — metrics, importances, impute medians, params
""")
    print(f"\nsaved model, metrics.json, TRAINING.md in {MODELS}/", flush=True)


if __name__ == "__main__":
    sys.exit(main())
