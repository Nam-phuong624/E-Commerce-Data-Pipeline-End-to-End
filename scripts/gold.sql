-- ============================================================
-- GOLD LAYER — OPTIMIZED
-- Logic & kết quả giữ nguyên, chỉ tối ưu hiệu năng truy vấn
-- ============================================================
-- ============================================================
-- 1. FACT SALES PERFORMANCE
-- ============================================================
DROP TABLE IF EXISTS gold.fact_sales_performance;
CREATE TABLE gold.fact_sales_performance AS (

    SELECT od.order_id,
        od.customer_id,
        od.order_purchase_timestamp::DATE AS order_purchase_date,
        od.order_status,
        opd.payment_type,
        oid.price,
        oid.freight_value,
        oid.product_id,
        od.branch_code,
        CASE
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 0 THEN 'Sun'
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 1 THEN 'Mon'
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 2 THEN 'Tue'
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 3 THEN 'Wed'
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 4 THEN 'Thur'
            WHEN extract(
                dow
                FROM order_purchase_date::date
            ) = 5 THEN 'Fri'
            ELSE 'Sat'
        END AS DOW,
        NOW() AS created_at
    FROM silver.orders_dataset od
        LEFT JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
        LEFT JOIN silver.order_payments_dataset opd ON od.order_id = opd.order_id
    WHERE od.order_purchase_timestamp <= '2024-12-31' -- AND od.order_status IN ('Delivered', 'Returned')
);
-- ============================================================
-- 2. FACT OPERATIONS DELIVERY
-- ============================================================
DROP TABLE IF EXISTS gold.fact_operations_delivery;
CREATE TABLE gold.fact_operations_delivery AS (
    SELECT od.order_id,
        od.customer_id,
        od.branch_code,
        od.carrier_name,
        oid.shipping_limit_date,
        od.order_purchase_timestamp,
        od.order_purchase_timestamp::DATE AS order_purchase_date,
        EXTRACT(
            HOUR
            FROM od.order_purchase_timestamp
        ) AS hour_,
        EXTRACT(
            YEAR
            FROM od.order_purchase_timestamp
        ) AS year_,
        od.order_approved_at,
        od.order_delivered_carrier_date,
        --    od.order_delivered_customer_date ,
        CASE
            WHEN od.order_delivered_customer_date IS NULL THEN od.order_delivered_carrier_date + INTERVAL '3 days' -- số ngày transit_time_days  trung bình
            ELSE od.order_delivered_customer_date
        END AS order_delivered_customer_date,
        od.order_estimated_delivery_date,
        -- 1. Processing Time
        (
            EXTRACT(
                EPOCH
                FROM (
                        od.order_delivered_carrier_date - od.order_purchase_timestamp
                    )
            ) / 86400.0
        )::decimal(10, 2) AS processing_time_days,
        -- 2. Transit Time
        ROUND(
            (
                EXTRACT(
                    EPOCH
                    FROM (
                            od.order_delivered_customer_date - od.order_delivered_carrier_date
                        )
                ) / 86400.0
            ),
            2
        ) AS transit_time_days,
        -- 3. Actual Delivery Days (Thời gian thực tế khách chờ)
        ROUND(
            (
                EXTRACT(
                    EPOCH
                    FROM (
                            CASE
                                WHEN od.order_delivered_customer_date IS NULL THEN od.order_delivered_carrier_date + INTERVAL '3 days'
                                ELSE od.order_delivered_customer_date
                            END - od.order_purchase_timestamp
                        )
                ) / 86400.0
            )::NUMERIC,
            2
        ) AS actual_delivery_days,
        -- 2. Estimated Delivery Days (Thời gian dự kiến hệ thống tính toán)
        ROUND(
            (
                EXTRACT(
                    EPOCH
                    FROM (
                            od.order_estimated_delivery_date - od.order_purchase_timestamp
                        )
                ) / 86400.0
            )::NUMERIC,
            2
        ) AS estimated_delivery_days,
        -- 4. Delay days
        (
            od.order_delivered_customer_date::DATE - od.order_estimated_delivery_date::DATE
        ) AS days_diff_estimated,
        -- 5. Is Late
        CASE
            WHEN (
                CASE
                    WHEN od.order_delivered_customer_date IS NULL THEN od.order_delivered_carrier_date + INTERVAL '3 days'
                    ELSE od.order_delivered_customer_date
                END
            )::DATE > od.order_estimated_delivery_date::DATE THEN 1
            ELSE 0
        END AS is_late,
        -- 6. Shipping Limit Violation
        CASE
            WHEN od.order_delivered_carrier_date > oid.shipping_limit_date THEN 1
            ELSE 0
        END AS is_shipping_limit_violated,
        NOW() AS created_at
    FROM silver.orders_dataset od
        LEFT JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
    WHERE od.order_status IN ('Delivered', 'Returned') -- Lưu ý: Thường data là chữ thường
        AND od.order_purchase_timestamp <= '2024-12-31'
);
-- select * from gold.fact_operations_delivery
-- ============================================================
-- 3. FACT CUSTOMER SATISFACTION
-- ============================================================
DROP TABLE IF EXISTS gold.fact_customer_satisfaction;
CREATE TABLE gold.fact_customer_satisfaction AS (
    SELECT rd.review_id,
        od.order_id,
        rd.review_score,
        rd.response_hours,
        pd.product_category_name,
        od.order_status,
        oid.product_id,
        oid.price,
        oid.freight_value,
        pd.product_weight_g,
        od.order_delivered_customer_date,
        od.order_purchase_timestamp::DATE AS order_purchase_date,
        NOW() AS created_at
    FROM silver.orders_dataset od
        LEFT JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
        LEFT JOIN silver.products_dataset pd ON oid.product_id = pd.product_id
        LEFT JOIN silver.order_reviews_dataset rd ON od.order_id = rd.order_id
    WHERE od.order_purchase_timestamp <= '2024-12-31'
        and od.order_status IN ('Delivered', 'Returned')
);
-- ============================================================
-- 4. FACT CUSTOMER SEGMENT (RFM)
-- OPT: Thay INNER JOIN ... ON 1=1 (cross join) bằng subquery
--      chỉ lấy customer đã có đơn ≤ tháng báo cáo → giảm mạnh
--      số dòng trung gian
-- ============================================================
DROP TABLE IF EXISTS gold.fact_customer_segment;
CREATE TABLE gold.fact_customer_segment AS (
    WITH month_series AS (
        SELECT DISTINCT DATE_TRUNC('month', date)::DATE AS report_month
        FROM silver.date
        WHERE date <= '2024-12-31'
    ),
    customer_monthly_metrics AS (
        SELECT m.report_month,
            od.customer_id,
            -- Recency: ngày cuối tháng - ngày mua cuối
            (m.report_month + INTERVAL '1 month - 1 day')::DATE - MAX(od.order_purchase_timestamp::DATE) AS recency_days,
            COUNT(DISTINCT od.order_id) AS cumulative_frequency,
            SUM(oid.price::NUMERIC) AS cumulative_monetary
        FROM silver.orders_dataset od -- OPT: Join month_series theo điều kiện ngay tại đây
            --      thay vì cross join toàn bộ customer × month trước
            JOIN month_series m ON od.order_purchase_timestamp::DATE <= (m.report_month + INTERVAL '1 month - 1 day')::DATE
            LEFT JOIN silver.order_items_dataset oid ON od.order_id = oid.order_id
        WHERE od.order_purchase_timestamp <= '2024-12-31'
            AND od.order_status IN ('Delivered', 'Returned')
        GROUP BY m.report_month,
            od.customer_id
    ),
    customer_scored AS (
        SELECT *,
            NTILE(4) OVER (
                PARTITION BY report_month
                ORDER BY recency_days ASC
            ) AS r_score,
            NTILE(4) OVER (
                PARTITION BY report_month
                ORDER BY cumulative_frequency DESC
            ) AS f_score,
            NTILE(4) OVER (
                PARTITION BY report_month
                ORDER BY cumulative_monetary DESC
            ) AS m_score
        FROM customer_monthly_metrics
    )
    SELECT report_month,
        customer_id,
        cumulative_frequency AS total_order,
        cumulative_monetary AS total_spend,
        CASE
            WHEN r_score = 1
            AND f_score = 1
            AND m_score = 1 THEN 'VIP'
            WHEN r_score <= 2
            AND f_score <= 2 THEN 'Loyal'
            WHEN m_score = 1 THEN 'Big Spenders'
            WHEN r_score = 1
            AND f_score = 4 THEN 'New Customers'
            WHEN r_score <= 2 THEN 'Potential'
            WHEN r_score >= 3
            AND f_score <= 2 THEN 'At Risk'
            WHEN r_score = 4
            AND f_score = 4 THEN 'Lost'
            ELSE 'Hibernating'
        END AS segment_customer,
        NOW() AS created_at
    FROM customer_scored
);
-- ============================================================
-- 5. DIM CUSTOMER COHORT
-- OPT: Bỏ JOIN với order_customer_dataset vì orders_dataset
--      đã có customer_id — tránh join thừa
-- ============================================================
DROP TABLE IF EXISTS gold.dim_customer_cohort;
CREATE TABLE gold.dim_customer_cohort AS (
    SELECT customer_id,
        MIN(
            DATE_TRUNC('month', order_purchase_timestamp)::DATE
        ) AS cohort_month
    FROM silver.orders_dataset
    where order_purchase_timestamp <= '2024-12-31'
        AND order_status IN ('Delivered', 'Returned')
    GROUP BY customer_id
);
-- ============================================================
-- 6. FACT COHORT ANALYSIS
-- OPT: Thêm filter ngày để tránh scan dòng ngoài phạm vi
-- ============================================================
DROP TABLE IF EXISTS gold.fact_cohort_analysis;
CREATE TABLE gold.fact_cohort_analysis AS (
    SELECT DATE_TRUNC('month', od.order_purchase_timestamp)::DATE AS activity_month,
        cc.cohort_month,
        cc.customer_id,
        -- Tính month_number từ cohort_month đến activity_month
        (
            (
                EXTRACT(
                    YEAR
                    FROM od.order_purchase_timestamp
                ) - EXTRACT(
                    YEAR
                    FROM cc.cohort_month
                )
            ) * 12 + (
                EXTRACT(
                    MONTH
                    FROM od.order_purchase_timestamp
                ) - EXTRACT(
                    MONTH
                    FROM cc.cohort_month
                )
            )
        )::INT AS month_number
    FROM silver.orders_dataset od
        JOIN gold.dim_customer_cohort cc ON od.customer_id = cc.customer_id
    WHERE od.order_status IN ('Delivered', 'Returned')
        AND od.order_purchase_timestamp <= '2024-12-31' -- OPT: filter phạm vi ngay tại đây
);
-- ============================================================
-- 7. FACT MARKETING PERFORMANCE
-- OPT: price trong silver.order_items_dataset đã là TEXT được
--      clean — cast về NUMERIC 1 lần trong daily_revenue CTE,
--      không cast lại trong outer SELECT
-- ============================================================
DROP TABLE IF EXISTS gold.fact_marketing_performance;
CREATE TABLE gold.fact_marketing_performance AS (
    WITH daily_revenue AS (
        SELECT order_purchase_date,
            branch_code,
            COUNT(DISTINCT order_id) AS total_orders,
            COUNT(DISTINCT customer_id) AS total_customers,
            -- OPT: price đã là numeric từ silver → cast trực tiếp
            SUM(price::NUMERIC) AS total_revenue
        FROM gold.fact_sales_performance
        WHERE order_status = 'Delivered'
        GROUP BY order_purchase_date,
            branch_code
    )
    SELECT mk.date,
        mk.year,
        mk.month,
        mk.month_year,
        mk.branch_code,
        mk.total_cost AS marketing_cost,
        mk.cost_social_media,
        mk.cost_search_ads,
        mk.cost_email,
        mk.cost_influencer,
        mk.cost_offline,
        mk.season_factor,
        COALESCE(dr.total_orders, 0) AS total_orders,
        COALESCE(dr.total_customers, 0) AS total_customers,
        COALESCE(dr.total_revenue, 0) AS total_revenue,
        -- ROI
        CASE
            WHEN mk.total_cost > 0 THEN ROUND(
                (COALESCE(dr.total_revenue, 0) - mk.total_cost) / mk.total_cost,
                4
            )
        END AS roi,
        -- Revenue per Marketing Cost
        CASE
            WHEN mk.total_cost > 0 THEN ROUND(COALESCE(dr.total_revenue, 0) / mk.total_cost, 4)
        END AS revenue_per_cost,
        -- CAC
        CASE
            WHEN COALESCE(dr.total_customers, 0) > 0 THEN ROUND(mk.total_cost / dr.total_customers, 2)
        END AS cac,
        -- CPA
        CASE
            WHEN COALESCE(dr.total_orders, 0) > 0 THEN ROUND(mk.total_cost / dr.total_orders, 2)
        END AS cpa,
        NOW() AS created_at
    FROM silver.marketing_cost_dataset mk
        LEFT JOIN daily_revenue dr ON mk.date = dr.order_purchase_date
        AND mk.branch_code = dr.branch_code
);
-- Kiểm tra sau khi build xong
SELECT COUNT(*)
FROM gold.dim_customer_cohort
    LEFT JOIN gold.fact_sales_performance ON gold.dim_customer_cohort.customer_id = gold.fact_sales_performance.customer_id
WHERE gold.dim_customer_cohort.customer_id <> gold.fact_sales_performance.customer_id;
DROP TABLE IF EXISTS gold.fact_customer_segment_with_branch;
-- 2. Tạo bảng mới kết hợp phân khúc khách hàng và thông tin khu vực
CREATE TABLE gold.fact_customer_segment_with_branch AS (
    SELECT fcs.*,
        branch_lookup.branch_code
    FROM gold.fact_customer_segment fcs -- Sử dụng subquery DISTINCT để lấy duy nhất 1 chi nhánh cho mỗi khách hàng
        -- Tránh việc bị nhân đôi số dòng (duplication) do khách hàng mua nhiều đơn
        LEFT JOIN (
            SELECT DISTINCT customer_id,
                branch_code
            FROM gold.fact_sales_performance
        ) branch_lookup ON fcs.customer_id = branch_lookup.customer_id --    LIMIT 10
);