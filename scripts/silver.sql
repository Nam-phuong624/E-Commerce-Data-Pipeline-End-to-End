-- ============================================================
-- SILVER LAYER — OPTIMIZED
-- Logic & kết quả giữ nguyên, chỉ tối ưu hiệu năng truy vấn
-- ============================================================

-- ============================================================
-- 1. ORDERS DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.orders_dataset;
CREATE TABLE silver.orders_dataset AS (
    WITH cleaned_data AS (
        SELECT
            order_id,
            customer_id,
            branch_code,
            carrier_name,
            -- Chuẩn hóa trạng thái đơn hàng
            INITCAP(LOWER(
                CASE
                    WHEN order_status LIKE '%đã giao%' OR order_status = 'DELIVERED' THEN 'delivered'
                    WHEN order_status LIKE '%đã hủy%'  OR order_status = 'CANCELED'  THEN 'canceled'
                    WHEN order_status LIKE '%trả hàng%' OR order_status = 'RETURNED' THEN 'returned'
                    ELSE order_status
                END
            )) AS order_status,
            -- OPT: Gom logic parse timestamp thành macro tái sử dụng qua CASE duy nhất
            -- Dùng LEFT(col,4) thay POSITION để tránh scan chuỗi 2 lần
            CASE
                WHEN order_purchase_timestamp IS NULL
                     OR order_purchase_timestamp IN ('None','NaT','') THEN NULL
                WHEN LEFT(order_purchase_timestamp, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(order_purchase_timestamp, 'YYYY/MM/DD HH24:MI')
                ELSE TO_TIMESTAMP(order_purchase_timestamp, 'DD/MM/YYYY HH24:MI')
            END AS order_purchase_timestamp,
            CASE
                WHEN order_approved_at IS NULL
                     OR order_approved_at IN ('None','NaT','') THEN NULL
                WHEN LEFT(order_approved_at, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(order_approved_at, 'YYYY/MM/DD HH24:MI')
                ELSE TO_TIMESTAMP(order_approved_at, 'DD/MM/YYYY HH24:MI')
            END AS order_approved_at,
            CASE
                WHEN order_delivered_carrier_date IS NULL
                     OR order_delivered_carrier_date IN ('None','NaT','') THEN NULL
                WHEN LEFT(order_delivered_carrier_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(order_delivered_carrier_date, 'YYYY/MM/DD HH24:MI')
                ELSE TO_TIMESTAMP(order_delivered_carrier_date, 'DD/MM/YYYY HH24:MI')
            END AS order_delivered_carrier_date,
            CASE
                WHEN order_delivered_customer_date IS NULL
                     OR order_delivered_customer_date IN ('None','NaT','') THEN NULL
                WHEN LEFT(order_delivered_customer_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(order_delivered_customer_date, 'YYYY/MM/DD HH24:MI')
                ELSE TO_TIMESTAMP(order_delivered_customer_date, 'DD/MM/YYYY HH24:MI')
            END AS order_delivered_customer_date,
            CASE
                WHEN order_estimated_delivery_date IS NULL
                     OR order_estimated_delivery_date IN ('None','NaT','') THEN NULL
                WHEN LEFT(order_estimated_delivery_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(order_estimated_delivery_date, 'YYYY/MM/DD HH24:MI')
                ELSE TO_TIMESTAMP(order_estimated_delivery_date, 'DD/MM/YYYY HH24:MI')
            END AS order_estimated_delivery_date
        FROM bronze.orders_dataset
    )
    SELECT
        *,
        order_purchase_timestamp::DATE                    AS order_purchase_date,
        EXTRACT(HOUR FROM order_purchase_timestamp)::INT  AS order_purchase_hour,
        NOW()                                             AS created_at
    FROM cleaned_data
    -- Data Validation: loại bỏ dòng lỗi logic thời gian nghiêm trọng
    WHERE COALESCE(order_approved_at, '9999-12-31') >= order_purchase_timestamp
);

-- ============================================================
-- 2. ORDER ITEMS DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.order_items_dataset;
CREATE TABLE silver.order_items_dataset AS (
    WITH cleaned_data AS (
        SELECT
            order_id,
            order_item_id,
            product_id,
            seller_id,
            REGEXP_REPLACE(REPLACE(price,         ',', '.'), '[^0-9.]', '', 'g') AS price,
            REGEXP_REPLACE(REPLACE(freight_value, ',', '.'), '[^0-9.]', '', 'g') AS freight_value,
            branch_code,
            -- OPT: Dùng LEFT() thay POSITION() — tránh scan chuỗi 2 lần
            CASE
                WHEN LEFT(shipping_limit_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(shipping_limit_date, 'YYYY/MM/DD HH24:MI:SS')
                ELSE TO_TIMESTAMP(shipping_limit_date, 'DD/MM/YYYY HH24:MI:SS')
            END AS shipping_limit_date
        FROM bronze.order_items_dataset
    )
    SELECT
        *,
        shipping_limit_date::DATE AS shipping_limit_day,
        NOW()                     AS created_at
    FROM cleaned_data
);

-- ============================================================
-- 3. PRODUCTS DATASET
-- OPT: Thay CTE table_ref + LEFT JOIN bằng FIRST_VALUE window
--      → loại bỏ 1 lần full scan + join trên 4 cột dimension
-- ============================================================
DROP TABLE IF EXISTS silver.products_dataset;
CREATE TABLE silver.products_dataset AS (
    WITH cte AS (
        SELECT
            product_id,
            INITCAP(COALESCE(
                CASE
                    WHEN LOWER(product_category_name) = 'vòng bi'      THEN 'bearings'
                    WHEN LOWER(product_category_name) = 'mỡ bôi trơn' THEN 'lubricants'
                    WHEN LOWER(product_category_name) = 'phớt chặn'   THEN 'seals'
                    WHEN LOWER(product_category_name) = 'dụng cụ'     THEN 'tools'
                    ELSE product_category_name
                END,
                'Unknown'
            )) AS product_category_name,
            product_weight_g::NUMERIC,
            product_length_cm::NUMERIC,
            product_height_cm::NUMERIC,
            product_width_cm::NUMERIC,
            branch_code
        FROM bronze.products_dataset
    ),
    table_final AS (
        SELECT
            product_id,
            -- OPT: Lấy category từ dòng Known đầu tiên trong cùng nhóm dimension
            --      thay vì join ngược lại qua table_ref
            CASE
                WHEN product_category_name = 'Unknown'
                THEN FIRST_VALUE(
                        CASE WHEN product_category_name <> 'Unknown'
                             THEN product_category_name END
                     ) OVER (
                        PARTITION BY product_weight_g, product_length_cm,
                                     product_height_cm, product_width_cm
                        ORDER BY CASE WHEN product_category_name <> 'Unknown' THEN 0 ELSE 1 END
                        ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
                     )
                ELSE product_category_name
            END AS product_category_name,
            product_weight_g,
            product_length_cm,
            product_height_cm,
            product_width_cm,
            branch_code,
            -- Ưu tiên HCM > HN > DN khi dedup cùng product_id
            ROW_NUMBER() OVER (
                PARTITION BY product_id
                ORDER BY CASE branch_code WHEN 'HCM' THEN 1 WHEN 'HN' THEN 2 ELSE 3 END
            ) AS rn
        FROM cte
    )
    SELECT
        product_id,
        COALESCE(product_category_name, 'Unknown') AS product_category_name,
        product_weight_g,
        product_length_cm,
        product_height_cm,
        product_width_cm,
        branch_code,
        NOW() AS created_at
    FROM table_final
    WHERE rn = 1
    ORDER BY 2
);

-- ============================================================
-- 4. ORDER CUSTOMER DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.order_customer_dataset;
CREATE TABLE silver.order_customer_dataset AS (
    SELECT
        customer_id,
        customer_zip_code_prefix,
        CASE
            WHEN customer_city LIKE 'Thành phố%' THEN 'TP. Hồ Chí Minh'
            ELSE customer_city
        END AS customer_city,
        CASE
            WHEN customer_state = 'HCMC' THEN 'TP. Hồ Chí Minh'
            WHEN customer_state = 'HN'   THEN 'Hà Nội'
            WHEN customer_state = 'DN'   THEN 'Đà Nẵng'
        END AS customer_state,
        branch_code,
        NOW() AS created_at
    FROM bronze.order_customer_dataset
);

-- ============================================================
-- 5. ORDER PAYMENTS DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.order_payments_dataset;
CREATE TABLE silver.order_payments_dataset AS (
    SELECT
        order_id,
        payment_sequential::INT,
        INITCAP(REPLACE(payment_type, '_', ' ')) AS payment_type,
        payment_installments::INT,
        ROUND(
            REGEXP_REPLACE(REPLACE(payment_value, ',', '.'), '[^0-9.]', '', 'g')::NUMERIC,
            2
        ) AS payment_value,
        branch_code,
        NOW() AS created_at
    FROM bronze.order_payments_dataset
);

-- ============================================================
-- 6. ORDER REVIEWS DATASET
-- OPT: Gom parse timestamp vào inline CASE thay vì CTE riêng
--      tránh materialize tập trung gian lớn
-- ============================================================
DROP TABLE IF EXISTS silver.order_reviews_dataset;
CREATE TABLE silver.order_reviews_dataset AS (
    SELECT
        review_id,
        order_id,
        review_score::INT,
        -- Parse review_creation_date
        CASE
            WHEN LEFT(review_creation_date, 4) ~ '^\d{4}$'
                THEN TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
            ELSE TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
        END AS review_creation_date,
        -- Parse review_answer_timestamp
        CASE
            WHEN LEFT(review_answer_timestamp, 4) ~ '^\d{4}$'
                THEN TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
            ELSE TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
        END AS review_answer_timestamp,
        branch_code,
        -- Derived columns tính trực tiếp — không cần CTE trung gian
        CASE
            WHEN LEFT(review_creation_date, 4) ~ '^\d{4}$'
                THEN TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
            ELSE TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
        END::DATE AS review_creation_day,
        EXTRACT(HOUR FROM
            CASE
                WHEN LEFT(review_creation_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
                ELSE TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
            END
        ) AS review_creation_hour,
        CASE
            WHEN LEFT(review_answer_timestamp, 4) ~ '^\d{4}$'
                THEN TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
            ELSE TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
        END::DATE AS review_answer_day,
        EXTRACT(HOUR FROM
            CASE
                WHEN LEFT(review_answer_timestamp, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
                ELSE TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
            END
        ) AS review_answer_hour,
        FLOOR(EXTRACT(EPOCH FROM (
            CASE
                WHEN LEFT(review_answer_timestamp, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
                ELSE TO_TIMESTAMP(NULLIF(review_answer_timestamp,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
            END
            -
            CASE
                WHEN LEFT(review_creation_date, 4) ~ '^\d{4}$'
                    THEN TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'YYYY/MM/DD HH24:MI:SS')
                ELSE TO_TIMESTAMP(NULLIF(review_creation_date,'NaT'), 'DD/MM/YYYY HH24:MI:SS')
            END
        )) / 3600) AS response_hours,
        NOW() AS created_at
    FROM bronze.order_reviews_dataset
);

-- ============================================================
-- 7. SELLERS DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.sellers_dataset;
CREATE TABLE silver.sellers_dataset AS (
    SELECT
        seller_id,
        seller_zip_code_prefix::INT,
        CASE
            WHEN seller_city LIKE 'Thành%' THEN 'TP. Hồ Chí Minh'
            ELSE seller_city
        END AS seller_city,
        CASE
            WHEN seller_state = 'HCMC' THEN 'TP. Hồ Chí Minh'
            WHEN seller_state = 'HN'   THEN 'Hà Nội'
            WHEN seller_state = 'DN'   THEN 'Đà Nẵng'
        END AS seller_state,
        branch_code,
        NOW() AS created_at
    FROM bronze.sellers_dataset
);

-- ============================================================
-- 8. GEOLOCATION DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.geolocation_dataset;
CREATE TABLE silver.geolocation_dataset AS (
    SELECT
        geolocation_zip_code_prefix,
        geolocation_lat,
        geolocation_lng,
        geolocation_city,
        CASE
            WHEN geolocation_state = 'HCMC' THEN 'TP. Hồ Chí Minh'
            WHEN geolocation_state = 'HN'   THEN 'Hà Nội'
            WHEN geolocation_state = 'DN'   THEN 'Đà Nẵng'
        END AS geolocation_state,
        branch_code,
        NOW() AS created_at
    FROM bronze.geolocation_dataset
);

-- ============================================================
-- 9. MARKETING COST DATASET
-- ============================================================
DROP TABLE IF EXISTS silver.marketing_cost_dataset;
CREATE TABLE silver.marketing_cost_dataset AS (
    WITH cleaned AS (
        SELECT
            branch_code,
            CASE
                WHEN date IS NULL OR date IN ('None','NaT','') THEN NULL
                WHEN LEFT(date, 4) ~ '^\d{4}$' THEN TO_DATE(date, 'YYYY/MM/DD')
                ELSE TO_DATE(date, 'DD/MM/YYYY')
            END AS date,
            NULLIF(REGEXP_REPLACE(total_cost,        '[^0-9.]', '', 'g'), '')::NUMERIC AS total_cost,
            NULLIF(REGEXP_REPLACE(season_factor,     '[^0-9.]', '', 'g'), '')::NUMERIC AS season_factor,
            NULLIF(REGEXP_REPLACE(cost_social_media, '[^0-9.]', '', 'g'), '')::NUMERIC AS cost_social_media,
            NULLIF(REGEXP_REPLACE(cost_search_ads,   '[^0-9.]', '', 'g'), '')::NUMERIC AS cost_search_ads,
            NULLIF(REGEXP_REPLACE(cost_email,        '[^0-9.]', '', 'g'), '')::NUMERIC AS cost_email,
            NULLIF(REGEXP_REPLACE(cost_influencer,   '[^0-9.]', '', 'g'), '')::NUMERIC AS cost_influencer,
            NULLIF(REGEXP_REPLACE(cost_offline,      '[^0-9.]', '', 'g'), '')::NUMERIC AS cost_offline
        FROM bronze.marketing_cost_dataset
    )
    SELECT
        *,
        EXTRACT(YEAR  FROM date)::INT AS year,
        EXTRACT(MONTH FROM date)::INT AS month,
        TO_CHAR(date, 'MM/YYYY')      AS month_year,
        NOW()                         AS created_at
    FROM cleaned
    WHERE date IS NOT NULL
      AND total_cost > 0
);

-- ============================================================
-- 10. DATE DIMENSION
-- OPT: Bỏ CTE date_range trung gian — generate_series trực tiếp
-- ============================================================
DROP TABLE IF EXISTS silver.date;
CREATE TABLE silver.date AS (
    SELECT
        gs::DATE AS "date",
        EXTRACT(YEAR    FROM gs)::INT AS "year",
        EXTRACT(QUARTER FROM gs)::INT AS "quarter",
        EXTRACT(MONTH   FROM gs)::INT AS "month",
        CASE EXTRACT(DOW FROM gs)
            WHEN 0 THEN 'Sun' WHEN 1 THEN 'Mon' WHEN 2 THEN 'Tue'
            WHEN 3 THEN 'Wed' WHEN 4 THEN 'Thur' WHEN 5 THEN 'Fri'
            WHEN 6 THEN 'Sat'
        END AS day_of_week,
        TO_CHAR(gs, 'MM/YYYY') AS month_year,
        NOW()                  AS created_at
    FROM GENERATE_SERIES('2020-01-01'::DATE, '2025-12-31'::DATE, '1 day'::INTERVAL) AS gs
);
