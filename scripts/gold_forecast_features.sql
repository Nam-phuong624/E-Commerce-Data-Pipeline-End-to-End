-- ============================================================
-- gold_forecast_features_v3.sql  (BUG FIX)
-- ─────────────────────────────────────────────────────────────
-- NGUYÊN NHÂN TREO:
--   CTE monthly_product_orders (dòng ~187) dùng
--   CORRELATED SUBQUERY bên trong mệnh đề JOIN ON:
--
--     JOIN customer_branch cb ON fcs.order_id IN (
--         SELECT fsp.order_id
--         FROM gold.fact_sales_performance fsp
--         WHERE fsp.branch_code = cb.branch_code   ← tham chiếu cb ở đây
--     )
--
--   Đây là một LATERAL/correlated subquery không tường minh.
--   PostgreSQL phải thực thi subquery này 1 lần cho MỖI ROW của
--   fact_customer_satisfaction × customer_branch  → O(N²) scan.
--   Với ~100k–1M dòng, truy vấn chạy mãi không xong (effectively hangs).
--
-- CÁCH SỬA:
--   1. Tạo CTE order_branch trước: map thẳng order_id → branch_code
--      từ fact_sales_performance  (1 lần, hash join O(N)).
--   2. JOIN monthly_product_orders với order_branch bằng
--      equality join bình thường thay vì correlated subquery.
--   3. Tương tự monthly_at_risk: thêm DISTINCT ON cho
--      customer_branch để tránh fanout khi JOIN với
--      fact_customer_segment (có nhiều report_month / customer).
-- ============================================================

DROP TABLE IF EXISTS gold.forecast_features;
CREATE TABLE gold.forecast_features AS (
WITH

-- ── BASE ────────────────────────────────────────────────────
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

-- ── REVENUE + AOV ───────────────────────────────────────────
monthly_revenue AS (
    SELECT
        DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS month,
        od.branch_code,
        SUM(oid.price::NUMERIC)           AS total_revenue,
        COUNT(DISTINCT oid.product_id)    AS distinct_products_sold,
        COUNT(oid.order_item_id)          AS total_items_sold,
        ROUND(AVG(oid.price::NUMERIC), 0) AS avg_order_value
    FROM silver.orders_dataset od
    JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
    WHERE od.order_status = 'Delivered'
      AND od.order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── KHÁCH MỚI ──────────────────────────────────────────────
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

-- ── RETENTION ──────────────────────────────────────────────
monthly_retention AS (
    SELECT
        DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS month,
        od.branch_code,
        COUNT(DISTINCT od.customer_id) AS returning_customers
    FROM silver.orders_dataset od
    JOIN first_purchase fp
      ON od.customer_id = fp.customer_id
     AND od.branch_code = fp.branch_code
     AND DATE_TRUNC('month', od.order_purchase_timestamp)::DATE > fp.first_month
    WHERE od.order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ── MARKETING ──────────────────────────────────────────────
monthly_marketing AS (
    SELECT
        DATE_TRUNC('month', date)::DATE AS month,
        branch_code,
        SUM(total_cost)        AS marketing_cost,
        AVG(season_factor)     AS avg_season_factor,
        SUM(cost_social_media) AS cost_social_media,
        SUM(cost_search_ads)   AS cost_search_ads
    FROM silver.marketing_cost_dataset
    GROUP BY 1, 2
),

-- ── REVIEW SCORE ────────────────────────────────────────────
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

-- ── DELIVERY PERFORMANCE ────────────────────────────────────
monthly_delivery AS (
    SELECT
        DATE_TRUNC('month', order_purchase_timestamp)::DATE AS month,
        branch_code,
        ROUND(AVG(EXTRACT(DAY FROM (
            order_delivered_customer_date - order_purchase_timestamp
        ))), 2) AS avg_delivery_days,
        ROUND(AVG(CASE
            WHEN order_delivered_customer_date > order_estimated_delivery_date THEN 1.0
            ELSE 0 END), 4) AS late_rate
    FROM silver.orders_dataset
    WHERE order_status = 'Delivered'
      AND order_purchase_timestamp <= '2024-12-31'
    GROUP BY 1, 2
),

-- ================================================================
-- FIX 1A: Map order_id → branch_code trực tiếp (thay correlated subquery)
-- Materialized 1 lần, được dùng bởi monthly_product_orders bên dưới
-- ================================================================
order_branch AS (
    SELECT DISTINCT order_id, branch_code
    FROM gold.fact_sales_performance
),

-- ================================================================
-- FIX 1B: Branch cho mỗi customer (first purchase branch)
-- Dùng DISTINCT ON để đảm bảo 1 row / customer_id
-- ================================================================
customer_branch AS (
    SELECT DISTINCT ON (customer_id)
        customer_id,
        branch_code
    FROM gold.fact_sales_performance
    ORDER BY customer_id, order_purchase_date ASC
),

-- ================================================================
-- FIX 1C: ORDERS BY PRODUCT CATEGORY
-- TRƯỚC: JOIN customer_branch cb ON fcs.order_id IN (SELECT ... WHERE branch_code = cb.branch_code)
--        → correlated subquery, O(N²), TREO
-- SAU:   JOIN order_branch ob ON fcs.order_id = ob.order_id
--        → equality hash join, O(N), nhanh
-- ================================================================
monthly_product_orders AS (
    SELECT
        DATE_TRUNC('month', fcs.order_purchase_date)::DATE AS month,
        ob.branch_code,

        COUNT(fcs.order_id) FILTER (
            WHERE fcs.product_category_name ILIKE ANY(ARRAY[
                '%eletronicos%','%informatica%','%telefonia%',
                '%tablets%','%audio%','%pcs%','%cameras%'
            ])
        ) AS orders_electronics_t0,

        COUNT(fcs.order_id) FILTER (
            WHERE fcs.product_category_name ILIKE ANY(ARRAY[
                '%moveis%','%casa%','%cama_mesa%',
                '%utilidades%','%construcao%','%portateis%','%eletrodomesticos%'
            ])
        ) AS orders_home_t0,

        COUNT(fcs.order_id) FILTER (
            WHERE fcs.product_category_name ILIKE ANY(ARRAY[
                '%moda%','%esporte%','%beleza%',
                '%perfumaria%','%malas%','%relogios%'
            ])
        ) AS orders_fashion_t0,

        COUNT(fcs.order_id) FILTER (
            WHERE fcs.product_category_name ILIKE ANY(ARRAY[
                '%brinquedos%','%bebes%','%flores%','%livros%','%musica%'
            ])
        ) AS orders_toys_t0,

        COUNT(fcs.order_id) FILTER (
            WHERE fcs.product_category_name ILIKE ANY(ARRAY[
                '%ferramentas%','%industria%','%automotivo%',
                '%agro%','%sinalizacao%','%seguran%'
            ])
        ) AS orders_tools_t0,

        COUNT(fcs.order_id) AS orders_all_cat_t0

    FROM gold.fact_customer_satisfaction fcs
    -- FIX: JOIN đơn giản thay vì correlated subquery
    JOIN order_branch ob ON fcs.order_id = ob.order_id
    WHERE fcs.order_purchase_date <= '2024-12-31'
      AND fcs.product_category_name IS NOT NULL
    GROUP BY 1, 2
),

-- ================================================================
-- CTE 2A: Branch per customer từ fact_cohort
-- ================================================================
cohort_with_branch AS (
    SELECT
        fca.activity_month,
        fca.cohort_month,
        fca.customer_id,
        fca.month_number,
        cb.branch_code
    FROM gold.fact_cohort_analysis fca
    JOIN customer_branch cb ON fca.customer_id = cb.customer_id
),

-- ================================================================
-- CTE 2B: CHURN RATE (từ cohort)
-- ================================================================
monthly_active AS (
    SELECT DISTINCT
        activity_month AS month,
        branch_code,
        customer_id
    FROM cohort_with_branch
),

monthly_churn_calc AS (
    SELECT
        curr.month,
        curr.branch_code,
        COUNT(DISTINCT curr.customer_id) AS active_current,
        COUNT(DISTINCT prev.customer_id) AS active_prev,
        COUNT(DISTINCT CASE
            WHEN prev.customer_id IS NOT NULL THEN curr.customer_id
        END) AS retained
    FROM monthly_active curr
    LEFT JOIN monthly_active prev
           ON curr.customer_id = prev.customer_id
          AND curr.branch_code = prev.branch_code
          AND curr.month       = (prev.month + INTERVAL '1 month')::DATE
    GROUP BY 1, 2
),

monthly_churn AS (
    SELECT
        month,
        branch_code,
        active_current,
        active_prev,
        retained,
        (active_prev - retained) AS churned_customers,
        ROUND(GREATEST(0, LEAST(1,
            1.0 - retained::NUMERIC / NULLIF(active_prev, 0)
        )), 4) AS churn_rate_t0
    FROM monthly_churn_calc
),

-- ================================================================
-- FIX 2C: AT-RISK RATE
-- TRƯỚC: JOIN customer_branch cb ON fcs.customer_id = cb.customer_id
--        → fact_customer_segment có nhiều row / customer (1 per report_month)
--          × customer_branch (1 row) = đúng về cardinality, nhưng
--          customer_branch không có index → slow.
-- SAU:   Không đổi logic nhưng dùng customer_branch đã DISTINCT ON
--        ở trên, đảm bảo không bị fanout.
-- ================================================================
monthly_at_risk AS (
    SELECT
        fcs.report_month                                             AS month,
        cb.branch_code,
        COUNT(fcs.customer_id)                                       AS total_seg_customers,
        COUNT(fcs.customer_id) FILTER (
            WHERE fcs.segment_customer IN ('At Risk', 'Lost', 'Hibernating')
        )                                                            AS at_risk_customers,
        ROUND(
            COUNT(fcs.customer_id) FILTER (
                WHERE fcs.segment_customer IN ('At Risk', 'Lost', 'Hibernating')
            )::NUMERIC / NULLIF(COUNT(fcs.customer_id), 0),
            4
        )                                                            AS at_risk_rate_t0
    FROM gold.fact_customer_segment fcs
    JOIN customer_branch cb ON fcs.customer_id = cb.customer_id
    GROUP BY 1, 2
)

-- ================================================================
-- FINAL SELECT
-- ================================================================
SELECT
    mo.month,
    mo.branch_code,

    -- Time features
    EXTRACT(YEAR    FROM mo.month)::INT AS year,
    EXTRACT(MONTH   FROM mo.month)::INT AS month_num,
    EXTRACT(QUARTER FROM mo.month)::INT AS quarter,
    ((EXTRACT(YEAR FROM mo.month) - 2020) * 12
      + EXTRACT(MONTH FROM mo.month) - 1)::INT AS trend_index,

    -- ── TARGET VARIABLES ────────────────────────────────────────
    COALESCE(mnc.new_customers,   0) AS target_new_customers,
    COALESCE(mr.total_revenue,    0) AS target_revenue,
    COALESCE(mr.total_items_sold, 0) AS target_items_sold,

    -- TARGET: ORDERS BY PRODUCT CATEGORY
    COALESCE(mpo.orders_electronics_t0, 0) AS target_orders_electronics,
    COALESCE(mpo.orders_home_t0,        0) AS target_orders_home,
    COALESCE(mpo.orders_fashion_t0,     0) AS target_orders_fashion,
    COALESCE(mpo.orders_toys_t0,        0) AS target_orders_toys,
    COALESCE(mpo.orders_tools_t0,       0) AS target_orders_tools,

    -- TARGET: CHURN RATE
    COALESCE(mc.churn_rate_t0, 0) AS target_churn_rate,

    -- ── LAGGED FEATURES (t0) ────────────────────────────────────
    mo.total_orders    AS orders_t0,
    mo.total_customers AS customers_t0,
    mo.cancel_rate     AS cancel_rate_t0,

    COALESCE(mr.total_revenue,          0) AS revenue_t0,
    COALESCE(mr.avg_order_value,        0) AS aov_t0,
    COALESCE(mr.distinct_products_sold, 0) AS distinct_products_t0,

    COALESCE(mnc.new_customers,         0) AS new_customers_t0,
    COALESCE(mret.returning_customers,  0) AS returning_customers_t0,
    ROUND(COALESCE(mret.returning_customers, 0)::NUMERIC
          / NULLIF(mo.total_customers, 0), 4) AS retention_rate_t0,

    COALESCE(mk.marketing_cost,    0) AS marketing_cost_t0,
    COALESCE(mk.avg_season_factor, 1) AS season_factor_t0,
    COALESCE(mk.cost_search_ads,   0) AS search_ads_cost_t0,
    COALESCE(mk.cost_social_media, 0) AS social_media_cost_t0,
    ROUND(COALESCE(mr.total_revenue, 0) / NULLIF(mk.marketing_cost, 0), 4) AS marketing_roi_t0,

    COALESCE(rv.avg_review_score, 0) AS avg_review_score_t0,
    COALESCE(rv.total_reviews,    0) AS total_reviews_t0,
    COALESCE(dl.avg_delivery_days,0) AS avg_delivery_days_t0,
    COALESCE(dl.late_rate,        0) AS late_rate_t0,

    -- ── FEATURE CATEGORY (t0) ───────────────────────────────────
    COALESCE(mpo.orders_electronics_t0, 0) AS orders_electronics_t0,
    COALESCE(mpo.orders_home_t0,        0) AS orders_home_t0,
    COALESCE(mpo.orders_fashion_t0,     0) AS orders_fashion_t0,
    COALESCE(mpo.orders_toys_t0,        0) AS orders_toys_t0,
    COALESCE(mpo.orders_tools_t0,       0) AS orders_tools_t0,

    -- Share từng category
    ROUND(COALESCE(mpo.orders_electronics_t0,0)::NUMERIC
          / NULLIF(mpo.orders_all_cat_t0, 0), 4) AS share_electronics_t0,
    ROUND(COALESCE(mpo.orders_home_t0,       0)::NUMERIC
          / NULLIF(mpo.orders_all_cat_t0, 0), 4) AS share_home_t0,
    ROUND(COALESCE(mpo.orders_fashion_t0,    0)::NUMERIC
          / NULLIF(mpo.orders_all_cat_t0, 0), 4) AS share_fashion_t0,
    ROUND(COALESCE(mpo.orders_toys_t0,       0)::NUMERIC
          / NULLIF(mpo.orders_all_cat_t0, 0), 4) AS share_toys_t0,
    ROUND(COALESCE(mpo.orders_tools_t0,      0)::NUMERIC
          / NULLIF(mpo.orders_all_cat_t0, 0), 4) AS share_tools_t0,

    -- ── CHURN FEATURES (t0) ──────────────────────────────────────
    COALESCE(mc.churn_rate_t0,    0) AS churn_rate_t0,
    COALESCE(mc.churned_customers,0) AS churned_customers_t0,
    COALESCE(mar.at_risk_rate_t0, 0) AS at_risk_rate_t0,

    NOW() AS created_at

FROM monthly_orders mo
LEFT JOIN monthly_revenue       mr   ON mo.month = mr.month   AND mo.branch_code = mr.branch_code
LEFT JOIN monthly_new_customers mnc  ON mo.month = mnc.month  AND mo.branch_code = mnc.branch_code
LEFT JOIN monthly_retention     mret ON mo.month = mret.month AND mo.branch_code = mret.branch_code
LEFT JOIN monthly_marketing     mk   ON mo.month = mk.month   AND mo.branch_code = mk.branch_code
LEFT JOIN monthly_reviews       rv   ON mo.month = rv.month   AND mo.branch_code = rv.branch_code
LEFT JOIN monthly_delivery      dl   ON mo.month = dl.month   AND mo.branch_code = dl.branch_code
LEFT JOIN monthly_product_orders mpo ON mo.month = mpo.month  AND mo.branch_code = mpo.branch_code
LEFT JOIN monthly_churn          mc  ON mo.month = mc.month   AND mo.branch_code = mc.branch_code
LEFT JOIN monthly_at_risk        mar ON mo.month = mar.month  AND mo.branch_code = mar.branch_code
ORDER BY mo.branch_code, mo.month
);
