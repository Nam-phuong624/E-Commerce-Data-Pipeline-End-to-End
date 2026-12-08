# Blueprint: Dự đoán Tăng trưởng Q1/2025 theo Chi nhánh

> **Mục tiêu**: Dự đoán 3 chỉ số — Khách hàng mới, Doanh thu, Số lượng sản phẩm bán ra  
> **Phạm vi**: HCM · HN · DN · Q1/2025 (tháng 1–3)  
> **Dữ liệu nguồn**: silver.* + gold.* (2020–2024)

---

## Tổng quan Pipeline

```
[Silver/Gold Tables]
       ↓
[STEP 1] Feature Engineering SQL  →  gold.forecast_features (monthly)
       ↓
[STEP 2] Python: Train Model      →  XGBoost / Prophet / SARIMA
       ↓
[STEP 3] Python: Predict Q1/2025  →  Kết quả theo branch × month
       ↓
[STEP 4] SQL: Write to Gold       →  gold.forecast_q1_2025
       ↓
[Power BI Dashboard]
```

---

## STEP 1 — Feature Engineering (SQL)

Tạo bảng `gold.forecast_features` — mỗi dòng là 1 tháng × 1 chi nhánh.

```sql
-- ============================================================
-- gold.forecast_features
-- Bảng đặc trưng cho model dự đoán — granularity: month × branch
-- ============================================================
DROP TABLE IF EXISTS gold.forecast_features;
CREATE TABLE gold.forecast_features AS (
WITH

-- ── BASE: Đơn hàng tổng hợp theo tháng + branch ──────────────
monthly_orders AS (
    SELECT
        DATE_TRUNC('month', order_purchase_timestamp)::DATE AS month,
        branch_code,
        COUNT(DISTINCT order_id)                            AS total_orders,
        COUNT(DISTINCT customer_id)                         AS total_customers,
        SUM(CASE WHEN order_status = 'Delivered' THEN 1 ELSE 0 END) AS delivered_orders,
        SUM(CASE WHEN order_status = 'Canceled'  THEN 1 ELSE 0 END) AS canceled_orders,
        ROUND(AVG(CASE WHEN order_status = 'Canceled' THEN 1.0 ELSE 0 END), 4) AS cancel_rate
    FROM silver.orders_dataset
    WHERE order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── REVENUE + AOV theo tháng + branch ────────────────────────
monthly_revenue AS (
    SELECT
        DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS month,
        od.branch_code,
        SUM(oid.price::NUMERIC)                AS total_revenue,
        COUNT(DISTINCT oid.product_id)         AS distinct_products_sold,
        COUNT(oid.order_item_id)               AS total_items_sold,
        ROUND(AVG(oid.price::NUMERIC), 0)      AS avg_order_value
    FROM silver.orders_dataset od
    JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
    WHERE od.order_status = 'Delivered'
      AND od.order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── KHÁCH MỚI (lần đầu mua trong tháng đó) ───────────────────
first_purchase AS (
    SELECT customer_id, branch_code,
           MIN(DATE_TRUNC('month', order_purchase_timestamp)::DATE) AS first_month
    FROM silver.orders_dataset
    GROUP BY 1, 2
),
monthly_new_customers AS (
    SELECT first_month AS month, branch_code,
           COUNT(DISTINCT customer_id) AS new_customers
    FROM first_purchase
    GROUP BY 1, 2
),

-- ── RETENTION: tỉ lệ quay lại tháng sau ─────────────────────
monthly_retention AS (
    SELECT
        DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS month,
        od.branch_code,
        COUNT(DISTINCT od.customer_id) AS returning_customers
    FROM silver.orders_dataset od
    JOIN first_purchase fp
      ON od.customer_id  = fp.customer_id
     AND od.branch_code  = fp.branch_code
     AND DATE_TRUNC('month', od.order_purchase_timestamp)::DATE > fp.first_month
    WHERE od.order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── MARKETING COST theo tháng + branch ───────────────────────
monthly_marketing AS (
    SELECT
        DATE_TRUNC('month', date)::DATE AS month,
        branch_code,
        SUM(total_cost)          AS marketing_cost,
        AVG(season_factor)       AS avg_season_factor,
        SUM(cost_social_media)   AS cost_social_media,
        SUM(cost_search_ads)     AS cost_search_ads
    FROM silver.marketing_cost_dataset
    GROUP BY 1, 2
),

-- ── REVIEW SCORE trung bình theo tháng + branch ──────────────
monthly_reviews AS (
    SELECT
        DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS month,
        od.branch_code,
        ROUND(AVG(rd.review_score), 2) AS avg_review_score,
        COUNT(rd.review_id)            AS total_reviews
    FROM silver.orders_dataset od
    JOIN silver.order_reviews_dataset rd ON od.order_id = rd.order_id
    WHERE od.order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── DELIVERY PERFORMANCE theo tháng + branch ─────────────────
monthly_delivery AS (
    SELECT
        DATE_TRUNC('month', order_purchase_timestamp)::DATE AS month,
        branch_code,
        ROUND(AVG(EXTRACT(DAY FROM (
            order_delivered_customer_date - order_purchase_timestamp
        ))), 2) AS avg_delivery_days,
        ROUND(AVG(CASE WHEN order_delivered_customer_date > order_estimated_delivery_date
                       THEN 1.0 ELSE 0 END), 4) AS late_rate
    FROM silver.orders_dataset
    WHERE order_status = 'Delivered'
      AND order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
)

-- ── FINAL JOIN ────────────────────────────────────────────────
SELECT
    mo.month,
    mo.branch_code,

    -- Time features (để model nhận diện seasonality)
    EXTRACT(YEAR  FROM mo.month)::INT    AS year,
    EXTRACT(MONTH FROM mo.month)::INT    AS month_num,
    EXTRACT(QUARTER FROM mo.month)::INT  AS quarter,
    -- Biến trend tuyến tính: số tháng từ 2020-01
    ((EXTRACT(YEAR FROM mo.month) - 2020) * 12
     + EXTRACT(MONTH FROM mo.month) - 1)::INT AS trend_index,

    -- Target variables (3 chỉ số cần dự đoán)
    COALESCE(mnc.new_customers, 0)          AS target_new_customers,
    COALESCE(mr.total_revenue, 0)           AS target_revenue,
    COALESCE(mr.total_items_sold, 0)        AS target_items_sold,

    -- Lagged features (t-1, t-2, t-3) — rất quan trọng cho time series
    mo.total_orders                          AS orders_t0,
    mo.total_customers                       AS customers_t0,
    mo.cancel_rate                           AS cancel_rate_t0,

    -- Revenue features
    COALESCE(mr.total_revenue, 0)            AS revenue_t0,
    COALESCE(mr.avg_order_value, 0)          AS aov_t0,
    COALESCE(mr.distinct_products_sold, 0)   AS distinct_products_t0,

    -- Customer quality features
    COALESCE(mnc.new_customers, 0)           AS new_customers_t0,
    COALESCE(mret.returning_customers, 0)    AS returning_customers_t0,
    ROUND(
        COALESCE(mret.returning_customers, 0)::NUMERIC
        / NULLIF(mo.total_customers, 0), 4
    )                                        AS retention_rate_t0,

    -- Marketing features
    COALESCE(mk.marketing_cost, 0)           AS marketing_cost_t0,
    COALESCE(mk.avg_season_factor, 1)        AS season_factor_t0,
    COALESCE(mk.cost_search_ads, 0)          AS search_ads_cost_t0,
    COALESCE(mk.cost_social_media, 0)        AS social_media_cost_t0,
    -- ROI proxy: revenue / marketing_cost
    ROUND(COALESCE(mr.total_revenue, 0)
          / NULLIF(mk.marketing_cost, 0), 4) AS marketing_roi_t0,

    -- Satisfaction & delivery
    COALESCE(rv.avg_review_score, 0)         AS avg_review_score_t0,
    COALESCE(rv.total_reviews, 0)            AS total_reviews_t0,
    COALESCE(dl.avg_delivery_days, 0)        AS avg_delivery_days_t0,
    COALESCE(dl.late_rate, 0)               AS late_rate_t0,

    NOW() AS created_at

FROM monthly_orders mo
LEFT JOIN monthly_revenue      mr   ON mo.month = mr.month   AND mo.branch_code = mr.branch_code
LEFT JOIN monthly_new_customers mnc ON mo.month = mnc.month  AND mo.branch_code = mnc.branch_code
LEFT JOIN monthly_retention    mret ON mo.month = mret.month AND mo.branch_code = mret.branch_code
LEFT JOIN monthly_marketing    mk   ON mo.month = mk.month   AND mo.branch_code = mk.branch_code
LEFT JOIN monthly_reviews      rv   ON mo.month = rv.month   AND mo.branch_code = rv.branch_code
LEFT JOIN monthly_delivery     dl   ON mo.month = dl.month   AND mo.branch_code = dl.branch_code
ORDER BY mo.branch_code, mo.month
);
```

---

## STEP 2 — Train Model (Python)

File: `train_forecast.py`

```python
import pandas as pd
import numpy as np
from sqlalchemy import create_engine
from xgboost import XGBRegressor
from sklearn.model_selection import TimeSeriesSplit
from sklearn.metrics import mean_absolute_percentage_error
import warnings
warnings.filterwarnings("ignore")

# ── 1. Load data ────────────────────────────────────────────────
engine = create_engine("postgresql+psycopg2://user:pass@host/db")
df = pd.read_sql("SELECT * FROM gold.forecast_features ORDER BY branch_code, month", engine)
df["month"] = pd.to_datetime(df["month"])

BRANCHES  = ["HCM", "HN", "DN"]
TARGETS   = ["target_new_customers", "target_revenue", "target_items_sold"]

# ── 2. Tạo lag features (t-1, t-2, t-3) ────────────────────────
LAG_COLS = [
    "orders_t0", "revenue_t0", "customers_t0", "aov_t0",
    "new_customers_t0", "returning_customers_t0", "retention_rate_t0",
    "marketing_cost_t0", "season_factor_t0", "marketing_roi_t0",
    "avg_review_score_t0", "cancel_rate_t0",
]

def add_lags(df: pd.DataFrame, branch: str) -> pd.DataFrame:
    bdf = df[df["branch_code"] == branch].copy().sort_values("month")
    for col in LAG_COLS:
        for lag in [1, 2, 3]:
            bdf[f"{col}_lag{lag}"] = bdf[col].shift(lag)
    # Rolling mean 3 tháng
    for col in ["revenue_t0", "new_customers_t0", "orders_t0"]:
        bdf[f"{col}_roll3"] = bdf[col].shift(1).rolling(3).mean()
    # YoY: so với cùng tháng năm trước
    for target in TARGETS:
        bdf[f"{target}_yoy"] = bdf[target].shift(12)
    return bdf.dropna()

# ── 3. Feature set ─────────────────────────────────────────────
FEATURE_COLS = (
    ["year", "month_num", "quarter", "trend_index",
     "season_factor_t0", "marketing_cost_t0",
     "search_ads_cost_t0", "social_media_cost_t0"]
    + [f"{c}_lag{l}" for c in LAG_COLS for l in [1, 2, 3]]
    + [f"{c}_roll3" for c in ["revenue_t0", "new_customers_t0", "orders_t0"]]
    + [f"{t}_yoy" for t in TARGETS]
)

# ── 4. Train + Evaluate theo từng branch + target ───────────────
models = {}

for branch in BRANCHES:
    bdf = add_lags(df, branch)

    # TimeSeriesSplit: không dùng future data để validate
    tscv = TimeSeriesSplit(n_splits=5)
    models[branch] = {}

    for target in TARGETS:
        X = bdf[FEATURE_COLS]
        y = bdf[target]

        mapes = []
        for train_idx, val_idx in tscv.split(X):
            X_tr, X_val = X.iloc[train_idx], X.iloc[val_idx]
            y_tr, y_val = y.iloc[train_idx], y.iloc[val_idx]

            m = XGBRegressor(
                n_estimators=300,
                max_depth=4,
                learning_rate=0.05,
                subsample=0.8,
                colsample_bytree=0.8,
                random_state=42,
            )
            m.fit(X_tr, y_tr, eval_set=[(X_val, y_val)],
                  verbose=False)
            mapes.append(mean_absolute_percentage_error(y_val, m.predict(X_val)))

        # Train final model trên toàn bộ data
        final_model = XGBRegressor(
            n_estimators=300, max_depth=4, learning_rate=0.05,
            subsample=0.8, colsample_bytree=0.8, random_state=42,
        )
        final_model.fit(X, y)
        models[branch][target] = final_model

        avg_mape = np.mean(mapes)
        print(f"  [{branch}] {target:<28}  CV MAPE: {avg_mape:.2%}")

print("\n✅ Training hoàn tất.")
```

---

## STEP 3 — Dự đoán Q1/2025 (Python)

```python
# ── Tiếp theo file train_forecast.py ────────────────────────────

def build_q1_2025_features(df: pd.DataFrame, branch: str) -> pd.DataFrame:
    """
    Xây dựng feature rows cho tháng 1, 2, 3 năm 2025.
    Dùng dữ liệu thực đến 2024-12 làm lag.
    """
    bdf = add_lags(df, branch)
    last_row = bdf.iloc[-1]   # Dòng 2024-12

    rows = []
    for m_num, q_num in [(1, 1), (2, 1), (3, 1)]:
        row = {col: 0 for col in FEATURE_COLS}
        row["year"]         = 2025
        row["month_num"]    = m_num
        row["quarter"]      = q_num
        row["trend_index"]  = 60 + m_num  # 60 = (2024-2020)*12

        # Lag 1 từ tháng gần nhất có dữ liệu
        for col in LAG_COLS:
            row[f"{col}_lag1"] = last_row.get(col, 0)
            row[f"{col}_lag2"] = last_row.get(f"{col}_lag1", 0)
            row[f"{col}_lag3"] = last_row.get(f"{col}_lag2", 0)

        # Rolling mean từ 3 tháng cuối 2024
        recent = bdf.tail(3)
        for col in ["revenue_t0", "new_customers_t0", "orders_t0"]:
            row[f"{col}_roll3"] = recent[col].mean()

        # YoY từ Q1/2024
        q1_2024 = bdf[bdf["month_num"] == m_num]
        for target in TARGETS:
            row[f"{target}_yoy"] = q1_2024[target].values[-1] if len(q1_2024) else 0

        # Marketing cost: giả định tăng ~15% so với Q1/2024
        q1_2024_mk = bdf[bdf["month_num"] == m_num]["marketing_cost_t0"]
        row["marketing_cost_t0"]    = q1_2024_mk.values[-1] * 1.15 if len(q1_2024_mk) else 0
        row["season_factor_t0"]     = last_row.get("season_factor_t0", 1.0)
        row["search_ads_cost_t0"]   = row["marketing_cost_t0"] * 0.28
        row["social_media_cost_t0"] = row["marketing_cost_t0"] * 0.32

        rows.append(row)

    return pd.DataFrame(rows)[FEATURE_COLS]


# ── Predict & Collect Results ────────────────────────────────────
results = []
for branch in BRANCHES:
    X_pred = build_q1_2025_features(df, branch)
    for i, month_num in enumerate([1, 2, 3]):
        row = {"branch_code": branch, "year": 2025,
               "month_num": month_num, "quarter": 1,
               "month": f"2025-0{month_num}-01"}
        for target in TARGETS:
            pred = models[branch][target].predict(X_pred.iloc[[i]])[0]
            row[target] = max(0, round(pred, 2))  # clamp âm về 0
        results.append(row)

forecast_df = pd.DataFrame(results)
print("\n📊 Kết quả dự đoán Q1/2025:")
print(forecast_df.to_string(index=False))

# ── Write to DB ──────────────────────────────────────────────────
forecast_df.to_sql(
    "forecast_q1_2025", engine, schema="gold",
    if_exists="replace", index=False,
)
print("\n✅ Đã lưu vào gold.forecast_q1_2025")
```

---

## STEP 4 — Output Table trong Gold Layer (SQL)

Bảng này sẽ được tạo tự động bởi script Python ở trên. Cấu trúc cuối cùng:

```sql
-- gold.forecast_q1_2025 (tạo tự động bởi Python)
-- Cấu trúc tham khảo:
/*
branch_code | year | month_num | quarter | month      | target_new_customers | target_revenue | target_items_sold
HCM         | 2025 |         1 |       1 | 2025-01-01 |                 8420 |   4,200,000,000|              9800
HCM         | 2025 |         2 |       1 | 2025-02-01 |                 7890 |   3,900,000,000|              9200
HCM         | 2025 |         3 |       1 | 2025-03-01 |                 9100 |   4,500,000,000|             10500
HN          | 2025 |         1 |       1 | 2025-01-01 |                 1850 |     960,000,000|              2100
...
*/

-- Query kiểm tra sau khi chạy:
SELECT
    branch_code,
    SUM(target_new_customers) AS q1_new_customers,
    SUM(target_revenue)       AS q1_revenue,
    SUM(target_items_sold)    AS q1_items_sold
FROM gold.forecast_q1_2025
GROUP BY branch_code
ORDER BY 1;
```

---

## Lưu ý Quan trọng

### Thứ tự chạy

```
1. silver.sql          (đã có)
2. gold.sql            (đã có)
3. forecast_features.sql  → tạo gold.forecast_features
4. pip install xgboost scikit-learn sqlalchemy psycopg2 pandas
5. python train_forecast.py  → train + predict + ghi gold.forecast_q1_2025
```

### Assumptions khi không có dữ liệu Q1/2025

Vì mô hình dự đoán tương lai, một số giá trị phải được **giả định trước** khi tạo feature cho Q1/2025:

| Feature | Giả định được dùng |
|---------|-------------------|
| Marketing cost | Tăng 15% so với Q1/2024 |
| Season factor | Giữ nguyên từ tháng 12/2024 |
| Channel split | Giữ tỉ lệ cố định (social 32%, search 28%, ...) |

### Tại sao chọn XGBoost

- **Phù hợp với dữ liệu nhỏ**: Chỉ có ~60 tháng × 3 branch = 180 rows — XGBoost ổn định hơn neural network trong trường hợp này
- **Lag features**: Dữ liệu time series được encode thành lag columns → XGBoost xử lý tốt dạng tabular này  
- **Interpretable**: Feature importance dễ giải thích với stakeholder

### Cải thiện thêm (nếu cần)

Nếu muốn độ chính xác cao hơn hoặc confidence interval, có thể thêm **Prophet** (của Meta) chạy song song:
```python
from prophet import Prophet
# Prophet xử lý seasonality và holiday tự động
# Sau đó ensemble kết quả với XGBoost bằng weighted average
```
