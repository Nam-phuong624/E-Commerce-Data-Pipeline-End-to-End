"""
train_forecast.py — v4 (+ Product Category Orders + Churn Rate)
================================================================
Kế thừa v3 (Hierarchical Revenue + Active Customers), thêm:

  TARGET MỚI 1 — Orders by Product Category
  ────────────────────────────────────────────────
  Dự đoán số đơn hàng cho 5 nhóm sản phẩm:
    • electronics  (eletronicos, informatica, telefonia…)
    • home         (moveis, casa, cama_mesa…)
    • fashion      (moda, esporte, beleza…)
    • toys         (brinquedos, bebes…)
    • tools        (ferramentas, industria, automotivo…)
  Mỗi category = 1 Prophet+XGB Ensemble model riêng
  Cross-check: sum(categories) ≈ target_items_sold

  TARGET MỚI 2 — Churn Rate
  ────────────────────────────────────────────────
  Dự đoán tỉ lệ rời bỏ tháng tới:
    churn_rate = khách tháng T-1 không mua tháng T / tổng tháng T-1
  Feature bổ sung: at_risk_rate_t0 (leading indicator từ RFM segment)
  Dự đoán dưới dạng xác suất [0, 1] → clip sau khi predict

Models   : Prophet 60% + XGBoost 40% Ensemble (giữ nguyên)
Output DB: gold.forecast_q1_2025
Output XL: output/forecast_q1_2025.xlsx (4 sheet)
"""

import os
import warnings
warnings.filterwarnings("ignore")

import numpy as np
import pandas as pd
from sqlalchemy import create_engine

from xgboost import XGBRegressor
from sklearn.model_selection import TimeSeriesSplit
from sklearn.metrics import (
    mean_absolute_percentage_error as mape_score,
    mean_absolute_error            as mae_score,
    mean_squared_error,
    r2_score,
)
from prophet import Prophet

# =================================================================
# CONFIG
# =================================================================
from config import DEST_DB_URL as DB_URL, OUTPUT_DIR
BRANCHES = ["HCM", "HN", "DN"]

# ── Targets v3 (giữ nguyên) ──────────────────────────────────────
TARGETS_V3 = ["target_active_customers_90d", "target_items_sold", "target_aov"]

# ── Targets mới: 5 categories + churn ────────────────────────────
PRODUCT_CATEGORIES = ["electronics", "home", "fashion", "toys", "tools"]
TARGETS_PRODUCT    = [f"target_orders_{cat}" for cat in PRODUCT_CATEGORIES]
TARGETS_CHURN      = ["target_churn_rate"]

# Tất cả targets cần train model
TARGETS_ALL = TARGETS_V3 + TARGETS_PRODUCT + TARGETS_CHURN

W_PROPHET = 0.60
W_XGB     = 0.40
from sklearn.metrics import root_mean_squared_error
RMSE = lambda a, p: float(root_mean_squared_error(a, p))

# =================================================================
# 1. LOAD DATA
# =================================================================
print("📥 Loading data ...")
engine = create_engine(DB_URL)
df_raw = pd.read_sql(
    "SELECT * FROM gold.forecast_features ORDER BY branch_code, month",
    engine,
)
df_raw["month"] = pd.to_datetime(df_raw["month"])

# ── Target v3: active_customers_90d ─────────────────────────────
if "customers_t0" in df_raw.columns:
    df_raw["target_active_customers_90d"] = (
        df_raw.groupby("branch_code")["customers_t0"]
        .transform(lambda s: s.rolling(3, min_periods=1).sum())
    )
elif "new_customers_t0" in df_raw.columns:
    df_raw["target_active_customers_90d"] = (
        df_raw["new_customers_t0"] + df_raw.get("returning_customers_t0", 0)
    )
if "aov_t0" in df_raw.columns:
    df_raw["target_aov"] = df_raw["aov_t0"]

# ── Targets MỚI: product category orders ────────────────────────
# Ưu tiên: cột SQL v2 → _t0 count → estimate từ share → 0
for cat in PRODUCT_CATEGORIES:
    tgt      = f"target_orders_{cat}"
    col_cnt  = f"orders_{cat}_t0"
    col_shr  = f"share_{cat}_t0"
    if tgt in df_raw.columns and (df_raw[tgt] != 0).any():
        pass  # SQL v2 đã cung cấp
    elif col_cnt in df_raw.columns:
        df_raw[tgt] = df_raw[col_cnt]
    elif col_shr in df_raw.columns and "target_items_sold" in df_raw.columns:
        df_raw[tgt] = (df_raw["target_items_sold"] * df_raw[col_shr]).round(0)
    else:
        df_raw[tgt] = 0.0

# ── Target MỚI: churn_rate ──────────────────────────────────────
# Ưu tiên: cột SQL v2 → tính từ retention_rate
if "target_churn_rate" not in df_raw.columns or (df_raw["target_churn_rate"] == 0).all():
    if "churn_rate_t0" in df_raw.columns:
        df_raw["target_churn_rate"] = df_raw["churn_rate_t0"]
    elif "retention_rate_t0" in df_raw.columns:
        df_raw["target_churn_rate"] = (1 - df_raw["retention_rate_t0"]).clip(0, 1)

# at_risk_rate_t0: feature phụ trợ cho churn model
if "at_risk_rate_t0" not in df_raw.columns:
    df_raw["at_risk_rate_t0"] = df_raw.get("cancel_rate_t0", pd.Series(0, index=df_raw.index))

print(f"   Rows  : {len(df_raw)}  |  Branches: {df_raw['branch_code'].unique().tolist()}")
print(f"   Range : {df_raw['month'].min().date()} → {df_raw['month'].max().date()}")
print("\n   TARGET STATUS:")
for t in TARGETS_ALL:
    has  = t in df_raw.columns and df_raw[t].notna().any()
    nonz = has and (df_raw[t] != 0).any()
    status = "✅ OK" if (has and nonz) else ("⚠️ ALL ZERO" if has else "❌ MISSING")
    print(f"   {t:<42}: {status}")
print()

# =================================================================
# 2. FEATURE ENGINEERING
# =================================================================
LAG_COLS_BASE = [
    "orders_t0", "revenue_t0", "new_customers_t0", "returning_customers_t0",
    "aov_t0", "retention_rate_t0", "marketing_cost_t0",
    "season_factor_t0", "marketing_roi_t0",
    "avg_review_score_t0", "cancel_rate_t0",
]

# Feature bổ sung cho product category model
LAG_COLS_PRODUCT = [f"orders_{cat}_t0" for cat in PRODUCT_CATEGORIES] + \
                   [f"share_{cat}_t0"  for cat in PRODUCT_CATEGORIES]

# Feature bổ sung cho churn model
LAG_COLS_CHURN = ["churn_rate_t0", "at_risk_rate_t0", "retention_rate_t0",
                  "avg_review_score_t0", "cancel_rate_t0", "avg_delivery_days_t0"]

LAG_COLS = LAG_COLS_BASE + [c for c in LAG_COLS_PRODUCT + LAG_COLS_CHURN
                             if c not in LAG_COLS_BASE]

FEATURE_COLS = (
    ["year", "month_num", "quarter", "trend_index",
     "season_factor_t0", "marketing_cost_t0",
     "search_ads_cost_t0", "social_media_cost_t0",
     "seasonal_q1_q4_ratio", "month_seasonality_idx"]
    + [f"{c}_lag{l}" for c in LAG_COLS for l in [1, 2, 3]]
    + [f"{c}_roll3" for c in ["revenue_t0", "aov_t0", "orders_t0"]]
    + [f"{t}_yoy"   for t in TARGETS_ALL]
)

# Feature set riêng cho churn — thêm at_risk_rate lag vì là leading indicator
FEATURE_COLS_CHURN = FEATURE_COLS + [
    "at_risk_rate_t0_lag1", "at_risk_rate_t0_lag2",
    "churn_rate_t0_lag1",   "churn_rate_t0_lag2",
]


def engineer_features(df: pd.DataFrame, branch: str) -> pd.DataFrame:
    bdf = df[df["branch_code"] == branch].copy().sort_values("month").reset_index(drop=True)

    # Lag features
    for col in LAG_COLS:
        if col in bdf.columns:
            for lag in [1, 2, 3]:
                bdf[f"{col}_lag{lag}"] = bdf[col].shift(lag)

    # Rolling mean 3 tháng
    for col in ["revenue_t0", "aov_t0", "orders_t0"]:
        if col in bdf.columns:
            bdf[f"{col}_roll3"] = bdf[col].shift(1).rolling(3).mean()

    # YoY
    for t in TARGETS_ALL:
        if t in bdf.columns:
            bdf[f"{t}_yoy"] = bdf[t].shift(12)

    # Seasonality
    q4_mean = bdf.loc[bdf["month"].dt.quarter == 4, "revenue_t0"].mean()
    q1_mean = bdf.loc[bdf["month"].dt.quarter == 1, "revenue_t0"].mean()
    bdf["seasonal_q1_q4_ratio"]  = (q1_mean / q4_mean) if q4_mean > 0 else 0.6
    bdf["month_seasonality_idx"] = (
        bdf["revenue_t0"] / bdf["revenue_t0"].shift(1).rolling(12).mean()
    ).clip(0.3, 3.0)

    available = [c for c in FEATURE_COLS if c in bdf.columns]
    return bdf.dropna(subset=available[:5])   # dropna chỉ trên core features


def get_feature_cols(target: str) -> list:
    """Trả về feature set phù hợp với từng loại target."""
    if target == "target_churn_rate":
        return FEATURE_COLS_CHURN
    return FEATURE_COLS


# =================================================================
# 3. HELPERS
# =================================================================
def calc_metrics(actual, pred) -> dict:
    actual, pred = np.array(actual, float), np.array(pred, float)
    mask = actual != 0
    return {
        "mape": round(float(mape_score(actual[mask], pred[mask])), 6) if mask.any() else 1.0,
        "mae":  round(float(mae_score(actual, pred)), 2),
        "rmse": round(float(RMSE(actual, pred)), 2),
        "r2":   round(float(r2_score(actual, pred)), 4),
    }


def grade(mape: float) -> str:
    if mape < 0.10: return "✅ High"
    if mape < 0.20: return "⚠️ Medium"
    return "❌ Low"


# =================================================================
# 4. PROPHET
# =================================================================
PROPHET_CFG = dict(
    yearly_seasonality=True, weekly_seasonality=False, daily_seasonality=False,
    seasonality_mode="multiplicative",
    changepoint_prior_scale=0.05, seasonality_prior_scale=10,
    interval_width=0.80,
)


def train_prophet(series_df, target):
    m = Prophet(**PROPHET_CFG)
    m.fit(series_df[["month", target]].rename(columns={"month": "ds", target: "y"}))
    return m


def prophet_predict(m, future_dates):
    fc = m.predict(pd.DataFrame({"ds": future_dates}))
    return fc[["ds", "yhat", "yhat_lower", "yhat_upper"]]


def prophet_backtest(series_df, target, cutoff):
    train = series_df[series_df["month"] < cutoff][["month", target]].rename(
        columns={"month": "ds", target: "y"})
    test  = series_df[series_df["month"] >= cutoff]
    m = Prophet(**PROPHET_CFG)
    m.fit(train)
    fc = m.predict(pd.DataFrame({"ds": test["month"].values}))
    return test[target].values, fc["yhat"].values


# =================================================================
# 5. XGBOOST
# =================================================================
XGB_PARAMS = dict(
    n_estimators=500, max_depth=3, learning_rate=0.03,
    subsample=0.8, colsample_bytree=0.7,
    min_child_weight=5, reg_alpha=0.1, reg_lambda=1.5,
    random_state=42, early_stopping_rounds=30,
)


def train_xgb(X, y):
    n_val = max(3, int(len(X) * 0.20))
    m = XGBRegressor(**XGB_PARAMS)
    X_arr = X.astype(float).values
    y_arr = y.astype(float).values
    m.fit(X_arr[:-n_val], y_arr[:-n_val],
          eval_set=[(X_arr[-n_val:], y_arr[-n_val:])], verbose=False)
    return m


def xgb_cv(bdf, target):
    fcols = get_feature_cols(target)
    avail = [c for c in fcols if c in bdf.columns]
    if not avail or target not in bdf.columns:
        return {"mape": 1.0, "mae": 0, "rmse": 0, "r2": 0}
    X_arr = bdf[avail].astype(float).values
    y_arr = bdf[target].astype(float).values
    tscv  = TimeSeriesSplit(n_splits=5)
    all_a, all_p = [], []
    for tr, val in tscv.split(X_arr):
        m = XGBRegressor(**XGB_PARAMS)
        m.fit(X_arr[tr], y_arr[tr],
              eval_set=[(X_arr[val], y_arr[val])], verbose=False)
        all_a.extend(y_arr[val].tolist())
        all_p.extend(m.predict(X_arr[val]).tolist())
    return calc_metrics(np.array(all_a), np.array(all_p))


# =================================================================
# 6. TRAIN — tất cả targets
# =================================================================
prophet_models = {}
xgb_models     = {}
cv_metrics_pro = {}
cv_metrics_xgb = {}

print("=" * 72)
print("  TRAINING  —  v3 targets + product categories + churn")
print("=" * 72)

for branch in BRANCHES:
    bdf_raw  = df_raw[df_raw["branch_code"] == branch].sort_values("month").reset_index(drop=True)
    bdf_feat = engineer_features(df_raw, branch)

    prophet_models[branch] = {}
    xgb_models[branch]     = {}
    cv_metrics_pro[branch] = {}
    cv_metrics_xgb[branch] = {}

    for target in TARGETS_ALL:
        # Kiểm tra cột tồn tại và có giá trị khác 0
        if target not in bdf_raw.columns:
            print(f"  ⚠️  {branch}/{target} — skip (no column)")
            continue
        if (bdf_raw[target] == 0).all():
            print(f"  ⚠️  {branch}/{target} — skip (all zeros, chạy SQL v2 trước)")
            continue

        # Feature set theo loại target
        fcols = get_feature_cols(target)
        avail = [c for c in fcols if c in bdf_feat.columns]

        # Prophet
        prophet_models[branch][target] = train_prophet(bdf_raw, target)

        # XGBoost
        if len(avail) > 0 and target in bdf_feat.columns:
            xgb_models[branch][target] = train_xgb(bdf_feat[avail], bdf_feat[target])
        else:
            xgb_models[branch][target] = None

        # CV
        cv_metrics_xgb[branch][target] = xgb_cv(bdf_feat, target)

        pro_a, pro_p = [], []
        for cutoff in ["2023-01-01", "2023-07-01", "2024-01-01"]:
            if len(bdf_raw[bdf_raw["month"] >= cutoff]) < 2:
                continue
            a, p = prophet_backtest(bdf_raw, target, cutoff)
            pro_a.extend(a.tolist()); pro_p.extend(p.tolist())
        cv_metrics_pro[branch][target] = (
            calc_metrics(np.array(pro_a), np.array(pro_p))
            if pro_a else {"mape": 1.0, "mae": 0, "rmse": 0, "r2": 0}
        )
        print(f"  ✅ {branch}/{target}")

print("  ✅ Training hoàn tất\n")

# =================================================================
# 7. CV TABLE
# =================================================================
def print_cv_table(metrics_dict, title):
    print(f"\n{'=' * 72}")
    print(f"  {title}")
    print(f"{'=' * 72}")
    print(f"  {'Branch':<6} {'Target':<38} {'MAPE':>8} {'MAE':>14} {'R²':>8}  Grade")
    print(f"  {'-'*80}")
    for b in BRANCHES:
        for t in TARGETS_ALL:
            if t not in metrics_dict.get(b, {}):
                continue
            m = metrics_dict[b][t]
            print(f"  {b:<6} {t:<38} {m['mape']:>7.2%} "
                  f"{m['mae']:>14,.4f} {m['r2']:>8.4f}  {grade(m['mape'])}")

print_cv_table(cv_metrics_pro, "PROPHET — Rolling CV (3 cutoffs)")
print_cv_table(cv_metrics_xgb, "XGBOOST — TimeSeriesSplit CV (n=5)")

# =================================================================
# 8. BACKTEST COMPONENTS Q4/2024
# =================================================================
CUTOFF_BT  = "2024-10-01"
bt_metrics = {}

print(f"\n{'=' * 72}")
print("  BACKTEST COMPONENTS — Hold-out Q4/2024")
print(f"{'=' * 72}")
print(f"  {'Branch':<6} {'Target':<36} {'Tháng':<9} {'Thực tế':>12} {'Ensemble':>12}")
print(f"  {'-'*85}")

for branch in BRANCHES:
    bdf_raw  = df_raw[df_raw["branch_code"] == branch].sort_values("month").reset_index(drop=True)
    bdf_feat = engineer_features(df_raw, branch)
    bt_metrics[branch] = {}

    train_bt  = bdf_feat[bdf_feat["month"] <  CUTOFF_BT]
    test_feat = bdf_feat[bdf_feat["month"] >= CUTOFF_BT]
    test_raw  = bdf_raw[bdf_raw["month"]   >= CUTOFF_BT]

    for target in TARGETS_ALL:
        if target not in bdf_raw.columns:
            continue
        if (bdf_raw[target] == 0).all():
            continue

        fcols  = get_feature_cols(target)
        avail  = [c for c in fcols if c in bdf_feat.columns]

        pro_act, pro_pred = prophet_backtest(bdf_raw, target, CUTOFF_BT)

        # XGBoost backtest
        xgb_pred = np.zeros(len(test_feat))
        if avail and target in train_bt.columns and len(train_bt) > 5:
            n_val = max(2, int(len(train_bt) * 0.15))
            xm_bt = XGBRegressor(**XGB_PARAMS)
            X_bt = train_bt[avail].astype(float).values
            y_bt = train_bt[target].astype(float).values
            xm_bt.fit(X_bt[:-n_val], y_bt[:-n_val],
                      eval_set=[(X_bt[-n_val:], y_bt[-n_val:])], verbose=False)
            xgb_pred = xm_bt.predict(test_feat[avail].astype(float).values)

        actuals  = test_feat[target].values
        n        = min(len(actuals), len(pro_pred), len(xgb_pred))
        actuals  = actuals[:n]
        pro_pred = pro_pred[:n]
        xgb_pred = xgb_pred[:n]
        ens_pred = W_PROPHET * pro_pred + W_XGB * xgb_pred

        # Clip churn về [0,1]
        if target == "target_churn_rate":
            ens_pred = np.clip(ens_pred, 0, 1)

        bt_metrics[branch][target] = {
            "prophet":  calc_metrics(actuals, pro_pred),
            "xgb":      calc_metrics(actuals, xgb_pred),
            "ensemble": calc_metrics(actuals, ens_pred),
        }

        for a, ep, mth in zip(actuals, ens_pred, test_raw["month"].values[:n]):
            fmt = f"{a:.4f}" if target == "target_churn_rate" else f"{a:,.0f}"
            fme = f"{ep:.4f}" if target == "target_churn_rate" else f"{ep:,.0f}"
            print(f"  {branch:<6} {target:<36} {pd.Timestamp(mth).strftime('%Y-%m'):<9} "
                  f"{fmt:>12} {fme:>12}")
    print()

# Backtest summary
print(f"\n{'=' * 72}")
print("  BACKTEST SUMMARY — MAPE Q4/2024")
print(f"{'=' * 72}")
print(f"  {'Branch':<6} {'Target':<36} {'Prophet':>10} {'XGBoost':>10} {'Ensemble':>10}  Best")
print(f"  {'-'*78}")
for b in BRANCHES:
    for t in TARGETS_ALL:
        if t not in bt_metrics.get(b, {}): continue
        m    = bt_metrics[b][t]
        pp, xp, ep = m["prophet"]["mape"], m["xgb"]["mape"], m["ensemble"]["mape"]
        best = min([(pp,"Prophet"),(xp,"XGBoost"),(ep,"Ensemble")], key=lambda x:x[0])[1]
        print(f"  {b:<6} {t:<30} {pp:>9.2%} {xp:>10.2%} {ep:>10.2%}  {best}")

# =================================================================
# 9. BACKTEST HIERARCHICAL REVENUE (items × aov)
# =================================================================
print(f"\n{'=' * 72}")
print("  BACKTEST HIERARCHICAL REVENUE  —  items × aov  vs  thực tế")
print(f"{'=' * 72}")
print(f"  {'Branch':<6} {'Tháng':<9} {'Rev thực':>18} {'items×aov pred':>18} {'MAPE':>8}")
print(f"  {'-'*65}")

hier_bt_metrics = {}

for branch in BRANCHES:
    bdf_raw  = df_raw[df_raw["branch_code"] == branch].sort_values("month").reset_index(drop=True)
    bdf_feat = engineer_features(df_raw, branch)
    avail    = [c for c in FEATURE_COLS if c in bdf_feat.columns]
    train_bt = bdf_feat[bdf_feat["month"] <  CUTOFF_BT]
    test_feat= bdf_feat[bdf_feat["month"] >= CUTOFF_BT]
    test_raw = bdf_raw[bdf_raw["month"]   >= CUTOFF_BT]

    preds_by_target = {}
    for comp_target in ["target_items_sold", "target_aov"]:
        if comp_target not in bdf_raw.columns:
            continue
        _, pro_p = prophet_backtest(bdf_raw, comp_target, CUTOFF_BT)
        n_val = max(2, int(len(train_bt) * 0.15))
        xm = XGBRegressor(**XGB_PARAMS)
        X_bt2 = train_bt[avail].astype(float).values
        y_bt2 = train_bt[comp_target].astype(float).values
        xm.fit(X_bt2[:-n_val], y_bt2[:-n_val],
               eval_set=[(X_bt2[-n_val:], y_bt2[-n_val:])],
               verbose=False)
        xgb_p = xm.predict(test_feat[avail].astype(float).values)
        n     = min(len(pro_p), len(xgb_p))
        ens_p = W_PROPHET * pro_p[:n] + W_XGB * xgb_p[:n]
        preds_by_target[comp_target] = ens_p

    if "target_items_sold" in preds_by_target and "target_aov" in preds_by_target:
        n         = min(len(preds_by_target["target_items_sold"]),
                        len(preds_by_target["target_aov"]), len(test_raw))
        hier_rev  = preds_by_target["target_items_sold"][:n] * preds_by_target["target_aov"][:n]
        actual_rev= test_raw["target_revenue"].values[:n] if "target_revenue" in test_raw.columns else None

        if actual_rev is not None:
            hier_bt_metrics[branch] = calc_metrics(actual_rev, hier_rev)
            for a, h, mth in zip(actual_rev, hier_rev, test_raw["month"].values[:n]):
                err  = abs(a - h) / a * 100 if a else 0
                flag = "✅" if err < 10 else ("⚠️" if err < 20 else "❌")
                print(f"  {branch:<6} {pd.Timestamp(mth).strftime('%Y-%m'):<9} "
                      f"{a:>18,.0f} {h:>18,.0f} {err:>7.1f}% {flag}")
    print()

print(f"  So sánh Hierarchical vs Direct MAPE:")
print(f"  {'Branch':<6} {'Direct (v2)':>14} {'Hierarchical':>14}  Improvement")
print(f"  {'-'*50}")
for b in BRANCHES:
    if b not in hier_bt_metrics: continue
    # Direct MAPE từ v2 (không có trong bt_metrics vì không train revenue trực tiếp)
    # → dùng giá trị tham chiếu từ kết quả file aa.csv đã chạy
    direct_ref = {"HCM": 0.1193, "HN": 0.1053, "DN": 0.1069}
    hier_mape  = hier_bt_metrics[b]["mape"]
    direct_m   = direct_ref.get(b, None)
    if direct_m:
        imp = (direct_m - hier_mape) / direct_m * 100
        print(f"  {b:<6} {direct_m:>13.2%} {hier_mape:>13.2%}  {'↑' if imp>0 else '↓'}{abs(imp):.1f}%")

# =================================================================
# 10. BUILD Q1/2025 FEATURES
# =================================================================
Q1_DATES = pd.to_datetime(["2025-01-01", "2025-02-01", "2025-03-01"])


def build_q1_features(df: pd.DataFrame, branch: str) -> pd.DataFrame:
    bdf      = engineer_features(df, branch)
    last_row = bdf.iloc[-1]
    q4_mean  = bdf.loc[bdf["month"].dt.quarter == 4, "revenue_t0"].mean()
    q1_mean  = bdf.loc[bdf["month"].dt.quarter == 1, "revenue_t0"].mean()
    ratio    = (q1_mean / q4_mean) if q4_mean > 0 else 0.6

    rows = []
    for m_num in [1, 2, 3]:
        row = {col: 0.0 for col in FEATURE_COLS}
        row.update({"year": 2025, "month_num": m_num, "quarter": 1,
                    "trend_index": 60 + m_num})

        for col in LAG_COLS:
            row[f"{col}_lag1"] = float(last_row.get(col, 0))
            row[f"{col}_lag2"] = float(last_row.get(f"{col}_lag1", 0))
            row[f"{col}_lag3"] = float(last_row.get(f"{col}_lag2", 0))

        recent = bdf.tail(3)
        for col in ["revenue_t0", "aov_t0", "orders_t0"]:
            if col in recent.columns:
                row[f"{col}_roll3"] = float(recent[col].mean())

        q1_hist = bdf[bdf["month_num"] == m_num]
        for t in TARGETS_ALL:
            if t in bdf.columns:
                row[f"{t}_yoy"] = float(q1_hist[t].values[-1]) if len(q1_hist) else 0.0

        q1_mk = bdf[bdf["month_num"] == m_num]["marketing_cost_t0"]
        row["marketing_cost_t0"]     = float(q1_mk.values[-1] * 1.15) if len(q1_mk) else 0.0
        row["season_factor_t0"]      = float(last_row.get("season_factor_t0", 1.0))
        row["search_ads_cost_t0"]    = row["marketing_cost_t0"] * 0.28
        row["social_media_cost_t0"]  = row["marketing_cost_t0"] * 0.32
        row["seasonal_q1_q4_ratio"]  = ratio
        row["month_seasonality_idx"] = float(last_row.get("month_seasonality_idx", 1.0))
        rows.append(row)

    avail = [c for c in FEATURE_COLS if c in bdf.columns]
    return pd.DataFrame(rows)[avail]


def predict_one(branch, target, X_pred, i) -> tuple:
    """Trả về (ens_val, pro_val, xgb_val, pro_low, pro_hi)."""
    if target not in prophet_models.get(branch, {}):
        return 0.0, 0.0, 0.0, 0.0, 0.0

    pro_fc  = prophet_predict(prophet_models[branch][target], Q1_DATES)
    pro_val = float(pro_fc.iloc[i]["yhat"])
    pro_low = float(pro_fc.iloc[i]["yhat_lower"])
    pro_hi  = float(pro_fc.iloc[i]["yhat_upper"])

    fcols   = get_feature_cols(target)
    avail   = [c for c in fcols if c in X_pred.columns]
    xgb_val = 0.0
    if avail and xgb_models[branch].get(target) is not None:
        xgb_val = float(xgb_models[branch][target].predict(X_pred[avail].astype(float).values[[i]])[0])

    ens_val = W_PROPHET * pro_val + W_XGB * xgb_val

    # Clip: product orders ≥ 0, churn_rate ∈ [0,1]
    if target == "target_churn_rate":
        ens_val = float(np.clip(ens_val, 0, 1))
        pro_val = float(np.clip(pro_val, 0, 1))
    else:
        ens_val = max(0.0, ens_val)
        pro_val = max(0.0, pro_val)
        xgb_val = max(0.0, xgb_val)

    return ens_val, pro_val, xgb_val, max(0.0, pro_low), max(0.0, pro_hi)


# =================================================================
# 11. PREDICT Q1/2025
# =================================================================
print(f"\n{'=' * 72}")
print("  DỰ ĐOÁN Q1/2025")
print(f"{'=' * 72}")

results = []

for branch in BRANCHES:
    bdf_raw = df_raw[df_raw["branch_code"] == branch].sort_values("month").reset_index(drop=True)
    X_pred  = build_q1_features(df_raw, branch)

    for i, m_num in enumerate([1, 2, 3]):
        row = {"branch_code": branch, "year": 2025,
               "month_num": m_num, "quarter": 1,
               "month": f"2025-0{m_num}-01"}

        component_preds = {}

        for target in TARGETS_ALL:
            ens_val, pro_val, xgb_val, pro_low, pro_hi = predict_one(branch, target, X_pred, i)
            sfx     = target.replace("target_", "")
            bt_ens  = bt_metrics.get(branch, {}).get(target, {}).get("ensemble",
                        {"mape": 0.15, "r2": 0.5})
            margin  = bt_ens["mape"]

            component_preds[target] = ens_val

            row.update({
                target:               round(ens_val, 4),
                f"{target}_low":      round(max(0.0, ens_val*(1-margin)), 4),
                f"{target}_high":     round(min(1.0 if "churn" in target else ens_val*99,
                                               ens_val*(1+margin)), 4),
                f"prophet_{sfx}":     round(pro_val, 4),
                f"xgb_{sfx}":         round(xgb_val, 4),
                f"bt_mape_{sfx}":     round(margin, 6),
                f"bt_r2_{sfx}":       round(bt_ens["r2"], 4),
                f"confidence_{sfx}":  grade(margin),
            })

        # ── Revenue = items_sold × aov (hierarchical) ─────────────
        pred_items = component_preds.get("target_items_sold", 0.0)
        pred_aov   = component_preds.get("target_aov", 0.0)
        hier_rev   = pred_items * pred_aov

        m_items    = bt_metrics.get(branch,{}).get("target_items_sold",{}).get("ensemble",{}).get("mape",0.10)
        m_aov      = bt_metrics.get(branch,{}).get("target_aov",{}).get("ensemble",{}).get("mape",0.08)
        hier_margin= float(np.sqrt(m_items**2 + m_aov**2))

        row.update({
            "target_revenue":        round(hier_rev, 2),
            "target_revenue_low":    round(max(0.0, hier_rev*(1-hier_margin)), 2),
            "target_revenue_high":   round(hier_rev*(1+hier_margin), 2),
            "revenue_method":        "hierarchical (items×aov)",
            "bt_mape_revenue":       round(hier_margin, 6),
            "confidence_revenue":    grade(hier_margin),
        })

        # ── Cross-check: sum categories ≈ items_sold ──────────────
        cat_sum = sum(component_preds.get(f"target_orders_{c}", 0) for c in PRODUCT_CATEGORIES)
        row["categories_sum_check"] = round(cat_sum, 0)
        row["categories_vs_items_pct"] = round(
            cat_sum / component_preds.get("target_items_sold", 1) * 100, 1)

        results.append(row)
        m_items    = bt_metrics[branch].get("target_items_sold", {}).get("ensemble", {}).get("mape", 0.10)
        m_aov      = bt_metrics[branch].get("target_aov",        {}).get("ensemble", {}).get("mape", 0.08)
        hier_margin= float(np.sqrt(m_items**2 + m_aov**2))

        row.update({
            "target_revenue":        round(hier_rev, 2),
            "target_revenue_low":    round(max(0.0, hier_rev*(1-hier_margin)), 2),
            "target_revenue_high":   round(hier_rev*(1+hier_margin), 2),
            "revenue_method":        "hierarchical (items×aov)",
            "bt_mape_revenue":       round(hier_margin, 6),
            "confidence_revenue":    grade(hier_margin),
        })

        results.append(row)

forecast_df = pd.DataFrame(results)

# In tóm tắt chính
print(f"\n  {'Branch':<6} {'Tháng':<12} {'Revenue':>18} {'Items':>10} {'Churn':>8}")
print(f"  {'-'*60}")
for _, r in forecast_df.iterrows():
    print(f"  {r['branch_code']:<6} {r['month']:<12} "
          f"{r.get('target_revenue',0):>18,.0f} "
          f"{r.get('target_items_sold',0):>10,.0f} "
          f"{r.get('target_churn_rate',0):>8.2%}")

# In chi tiết product categories
print(f"\n  ORDERS BY CATEGORY Q1/2025:")
print(f"  {'Branch':<6} {'Tháng':<12} {'Electronics':>13} {'Home':>10} {'Fashion':>10} {'Toys':>8} {'Tools':>8}")
print(f"  {'-'*72}")
for _, r in forecast_df.iterrows():
    print(f"  {r['branch_code']:<6} {r['month']:<12} "
          f"{r.get('target_orders_electronics',0):>13,.0f} "
          f"{r.get('target_orders_home',0):>10,.0f} "
          f"{r.get('target_orders_fashion',0):>10,.0f} "
          f"{r.get('target_orders_toys',0):>8,.0f} "
          f"{r.get('target_orders_tools',0):>8,.0f}")

# In confidence summary
print(f"\n  CONFIDENCE SUMMARY:")
print(f"  {'Branch':<6} {'Tháng':<12} {'Revenue':>14} {'Items':>12} {'Churn':>12} {'Electronics':>14}")
print(f"  {'-'*72}")
for _, r in forecast_df.iterrows():
    print(f"  {r['branch_code']:<6} {r['month']:<12} "
          f"{r.get('confidence_revenue','N/A'):>14} "
          f"{r.get('confidence_items_sold','N/A'):>12} "
          f"{r.get('confidence_churn_rate','N/A'):>12} "
          f"{r.get('confidence_orders_electronics','N/A'):>14}")

# =================================================================
# 12. WRITE TO DB
# =================================================================
forecast_df.to_sql("forecast_q1_2025", engine, schema="gold",
                   if_exists="replace", index=False)
print("\n✅ Đã lưu vào gold.forecast_q1_2025")

# =================================================================
# 13. EXPORT EXCEL — 4 SHEET
# =================================================================
output_path = str(OUTPUT_DIR / "forecast_q1_2025.xlsx")
os.makedirs(OUTPUT_DIR, exist_ok=True)

with pd.ExcelWriter(output_path, engine="openpyxl") as writer:

    # ── Sheet 1: Forecast tổng hợp ───────────────────────────────
    forecast_df.to_excel(writer, sheet_name="Forecast_Q1_2025", index=False)

    # ── Sheet 2: Product Category Forecast ───────────────────────
    cat_cols = (["branch_code", "month"] +
                [f"target_orders_{c}" for c in PRODUCT_CATEGORIES] +
                [f"target_orders_{c}_low"  for c in PRODUCT_CATEGORIES if f"target_orders_{c}_low"  in forecast_df.columns] +
                [f"target_orders_{c}_high" for c in PRODUCT_CATEGORIES if f"target_orders_{c}_high" in forecast_df.columns] +
                [f"confidence_orders_{c}"  for c in PRODUCT_CATEGORIES if f"confidence_orders_{c}"  in forecast_df.columns] +
                ["categories_sum_check", "categories_vs_items_pct"])
    cat_cols_avail = [c for c in cat_cols if c in forecast_df.columns]
    forecast_df[cat_cols_avail].to_excel(writer, sheet_name="Product_Category_Forecast", index=False)

    # ── Sheet 3: Churn Rate Forecast ─────────────────────────────
    churn_cols = ["branch_code", "month",
                  "target_churn_rate", "target_churn_rate_low", "target_churn_rate_high",
                  "prophet_churn_rate", "xgb_churn_rate",
                  "bt_mape_churn_rate", "bt_r2_churn_rate", "confidence_churn_rate"]
    churn_cols_avail = [c for c in churn_cols if c in forecast_df.columns]
    forecast_df[churn_cols_avail].to_excel(writer, sheet_name="Churn_Rate_Forecast", index=False)

    # ── Sheet 4: Backtest & CV metrics ───────────────────────────
    bt_rows = []
    for b in BRANCHES:
        for t in TARGETS_ALL:
            if t not in bt_metrics.get(b, {}): continue
            for model_name in ["prophet", "xgb", "ensemble"]:
                m = bt_metrics[b][t][model_name]
                group = ("product_category" if "orders_" in t
                         else "churn" if "churn" in t else "core")
                bt_rows.append({
                    "branch_code": b, "target": t, "group": group,
                    "model": model_name,
                    "bt_mape": f"{m['mape']:.2%}",
                    "bt_mae":  f"{m['mae']:,.4f}" if "churn" in t else f"{m['mae']:,.0f}",
                    "bt_r2":   round(m["r2"], 4),
                    "confidence": grade(m["mape"]),
                })
        if b in hier_bt_metrics:
            hm = hier_bt_metrics[b]
            bt_rows.append({"branch_code": b, "target": "revenue_hierarchical",
                             "group": "core", "model": "items×aov",
                             "bt_mape": f"{hm['mape']:.2%}",
                             "bt_mae":  f"{hm['mae']:,.0f}",
                             "bt_r2":   round(hm["r2"], 4),
                             "confidence": grade(hm["mape"])})
    pd.DataFrame(bt_rows).to_excel(writer, sheet_name="Backtest_CV_Metrics", index=False)

print(f"📁 Đã lưu file Excel (4 sheet): {output_path}")
print("\n🏁 Pipeline hoàn tất.")

