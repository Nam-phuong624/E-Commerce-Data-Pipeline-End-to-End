from collections import deque
import pandas as pd
import random
from faker import Faker
from datetime import datetime, timedelta
import shared_customers
from sqlalchemy import create_engine
import os
import numpy as np
import uuid
from config import SOURCE_DB_URL, MASTER_PRODUCTS_FILE, SHARED_CUSTOMERS_FILE

# =========================
# CONFIG
# =========================
fake = Faker("vi_VN")
engine = create_engine(SOURCE_DB_URL)

HCM_CONF = {
    "daily_range": (450, 550),
    "price_scale": 1.2,
    "carriers": ["GHN", "GHTK", "GrabExpress", "Viettel Post"],
    "cancel_rate": 0.03,
    # HCM - Thị trường Đầu tàu: marketing tăng mạnh theo năm (cạnh tranh bidding ads)
    # Được tính để LTV/CAC nằm trong 1.3–4.5 → tìm insight rõ ràng
    "marketing_daily_range": (90_000_000, 160_000_000),  # fallback (2020)
    "marketing_daily_range_by_year": {
        2020: (90_000_000,  160_000_000),   # thị trường ít cạnh tranh, dịch bệnh
        2021: (90_000_000,  180_000_000),   # hồi phục, bắt đầu đẩy ads
        2022: (120_000_000, 220_000_000),   # cạnh tranh tăng, bid tăng
        2023: (150_000_000, 240_000_000),   # đỉnh điểm cạnh tranh TMĐT
        2024: (180_000_000, 280_000_000),   # chi phí cao nhất, CAC khó giảm
    },
    # Price: điều chỉnh range xuống để cân bằng với marketing cost
    "price_range": (50_000, 800_000),
    "price_year_multiplier": {
        2020: 0.85,
        2021: 0.85,
        2022: 1.10,
        2023: 1.35,
        2024: 1.55,
    },
    # Seasonal price factor: mùa cao điểm giá trung bình cao hơn (hàng premium, bundle)
    "price_seasonal_factor": {
        1: 0.75, 2: 0.72, 3: 0.84,   # Q1: sau Tết, thấp điểm
        4: 0.90, 5: 0.95, 6: 1.08,   # Q2: mid-year sale 6/6
        7: 1.00, 8: 0.97, 9: 1.10,   # Q3: tháng 9 back-to-school
        10: 1.20, 11: 1.50, 12: 1.70, # Q4: 10/10, 11/11 Black Friday, Giáng sinh
    },
}
# Tập trung vào 12h trưa và bùng nổ vào 20h-22h đêm
HOURLY_WEIGHTS_HCM = [
    10, 5, 2, 1, 1, 2,       # 0h - 5h
    10, 25, 45, 60, 70, 90,  # 6h - 11h
    120, 100, 80, 70, 75, 90, # 12h - 17h (Cao điểm trưa)
    130, 180, 200, 150, 90, 40 # 18h - 23h (Đỉnh cao nhất lúc 20h)
]
# Hệ số ngày trong tuần — HCM năng động, cuối tuần mua sắm rất mạnh
# 0=Thứ 2, 1=Thứ 3, ..., 5=Thứ 7, 6=Chủ nhật
DOW_FACTORS_HCM = {
    0: 0.70,  # Thứ 2 — thấp nhất
    1: 0.78,  # Thứ 3
    2: 0.88,  # Thứ 4
    3: 0.97,  # Thứ 5
    4: 1.15,  # Thứ 6
    5: 1.35,  # Thứ 7 — HCM mua cuối tuần rất mạnh
    6: 1.22,  # Chủ nhật
}
MASTER_FILE = str(MASTER_PRODUCTS_FILE)


def get_price_multiplier_hcm(years: np.ndarray, months: np.ndarray) -> np.ndarray:
    """Tính hệ số giá theo năm × seasonal cho từng đơn hàng."""
    year_mults  = np.array([HCM_CONF["price_year_multiplier"].get(y, 1.0) for y in years])
    month_mults = np.array([HCM_CONF["price_seasonal_factor"].get(m, 1.0) for m in months])
    return year_mults * month_mults

# =========================
# COHORT RETENTION CONFIG - PER YEAR
# =========================

def _build_curve(m1: float, m12: float) -> dict:
    decay = (m12 / m1) ** (1 / 11)
    curve = {0: 1.0}
    for t in range(1, 25):
        val = m1 * (decay ** (t - 1))
        curve[t] = round(max(val, 0.005), 4)
    return curve

RETENTION_BY_YEAR = {
    2020: _build_curve(m1=0.25, m12=0.05),
    2021: _build_curve(m1=0.35, m12=0.02),
    2022: _build_curve(m1=0.20, m12=0.06),
    2023: _build_curve(m1=0.28, m12=0.10),
    2024: _build_curve(m1=0.32, m12=0.15),
}

def get_retention_weight(diff_months: int, cohort_year: int) -> float:
    if diff_months <= 0:
        return 1.0
    curve = RETENTION_BY_YEAR.get(cohort_year, RETENTION_BY_YEAR[2020])
    if diff_months in curve:
        return curve[diff_months]
    return max(0.005, curve[24] * (0.90 ** (diff_months - 24)))

def get_seasonal_factor(month: int) -> float:
    factors = {
        1: 0.65, 2: 0.50, 3: 0.85,
        4: 0.95, 5: 1.05, 6: 1.20,
        7: 1.10, 8: 1.00, 9: 1.30,
        10: 1.70, 11: 2.50, 12: 3.20,
    }
    return factors.get(month, 1.0)

# =========================
# MARKETING COST GENERATOR
# =========================

def generate_marketing_cost(date_range: pd.DatetimeIndex, branch_code: str,
                             marketing_daily_range: tuple,
                             seasonal_fn,
                             marketing_daily_range_by_year: dict = None) -> pd.DataFrame:
    """
    Sinh bảng chi phí marketing theo ngày.
    - Chi phí nền: random trong range theo NĂM (marketing_daily_range_by_year)
      để phản ánh tăng ngân sách marketing qua các năm
    - Nhân thêm seasonal_factor để phản ánh tăng chi tiêu vào mùa cao điểm
    - Phân bổ chi phí theo kênh: social_media, search_ads, email, influencer, offline
    """
    channels    = ["social_media", "search_ads", "email", "influencer", "offline"]
    base_ratios = np.array([0.30, 0.25, 0.10, 0.20, 0.15])

    rows = []
    for date in date_range:
        year = date.year
        # Lấy range theo năm nếu có, fallback về default range
        if marketing_daily_range_by_year and year in marketing_daily_range_by_year:
            low, high = marketing_daily_range_by_year[year]
        else:
            low, high = marketing_daily_range

        s_factor   = seasonal_fn(date.month)
        base_cost  = np.random.uniform(low, high)
        total_cost = int(round(base_cost * s_factor, 0))

        noise         = np.random.dirichlet(base_ratios * 20)
        channel_costs = np.round(total_cost * noise, 0).astype(int)

        row = {
            "date":          date.strftime("%Y/%m/%d"),
            "branch_code":   branch_code,
            "total_cost":    total_cost,
            "season_factor": round(float(s_factor), 2),
        }
        for ch, cost in zip(channels, channel_costs):
            row[f"cost_{ch}"] = int(cost)
        rows.append(row)

    return pd.DataFrame(rows)


def generate_and_import_data_v2():
    # =========================
    # 1. LOAD MASTER PRODUCTS
    # =========================
    if not os.path.exists(MASTER_FILE):
        print(f"❌ Không tìm thấy file {MASTER_FILE}")
        return
    products = pd.read_csv(MASTER_FILE)
    print("📖 Loaded Master Products")

    # =========================
    # 2. MASTER DATA - HCM
    # =========================
    hcm_districts = ["Quận 1", "Quận 3", "Quận 7", "Bình Thạnh", "Thủ Đức", "Tân Bình", "Gò Vấp"]

    geo = pd.DataFrame([
        {
            "geolocation_zip_code_prefix": i,
            "geolocation_lat": round(random.uniform(10.70, 10.85), 8),
            "geolocation_lng": round(random.uniform(106.60, 106.75), 8),
            "geolocation_city": random.choice(hcm_districts),
            "geolocation_state": "HCMC",
        }
        for i in range(1000, 1050)
    ])

    shared_df = pd.read_csv(SHARED_CUSTOMERS_FILE)
    customers_hcm = shared_df.iloc[:290000].copy()
    customers_hcm["customer_city"] = "TP. Hồ Chí Minh"
    customers_hcm["customer_zip_code_prefix"] = np.random.choice(
        geo["geolocation_zip_code_prefix"].values, size=len(customers_hcm)
    )
    customers_hcm["branch_code"] = "HCM"

    sellers = pd.DataFrame([
        {
            "seller_id": f"SELL_{i}",
            "seller_zip_code_prefix": random.choice(geo["geolocation_zip_code_prefix"].values),
            "seller_city": "Thành phố Hồ Chí Minh",
            "seller_state": "HCMC",
        }
        for i in range(50)
    ])

    # =========================
    # 3. TÍNH SỐ ĐƠN MỖI NGÀY (VECTORIZED)
    # =========================
    start_date = datetime(2020, 1, 1)
    end_date   = datetime(2025, 1, 1)
    days = (end_date - start_date).days

    date_range = pd.date_range(start_date, periods=days, freq="D")
    months_arr = date_range.month.values
    years_arr  = date_range.year.values

    season_factors = np.array([get_seasonal_factor(m) for m in months_arr])
    year_growth    = 1 + (years_arr - 2020) * 0.12
    dow_facts      = np.array([DOW_FACTORS_HCM[d] for d in date_range.dayofweek])
    base_counts    = np.random.randint(HCM_CONF["daily_range"][0], HCM_CONF["daily_range"][1] + 1, size=days)
    daily_counts   = (base_counts * season_factors * year_growth * dow_facts).astype(int)
    total_orders   = int(daily_counts.sum())
    print(f"📊 Tổng số đơn dự kiến HCM: {total_orders:,}")

    order_dates = np.repeat(date_range.values, daily_counts)
    order_dates_pd = pd.DatetimeIndex(order_dates)

    # =========================
    # 4. SINH CUSTOMER IDs
    # =========================
    n = total_orders
    all_cids_pool = list(customers_hcm["customer_id"].unique())
    np.random.shuffle(all_cids_pool)
    available_cids = deque(all_cids_pool)

    active_customers = {}
    total_months   = 60
    new_per_month  = len(all_cids_pool) / total_months

    cids_result = []
    order_months = order_dates_pd.to_period("M")

    for period, grp_idx in pd.Series(np.arange(n)).groupby(order_months):
        curr_year  = period.year
        curr_month = period.month
        count_this_period = len(grp_idx)

        if curr_year == 2020 and curr_month == 1:
            print(f"⏳ Bắt đầu sinh dữ liệu HCM...")

        if curr_month == 1:
            print(f"  📅 Năm {curr_year}...")

        s_factor = get_seasonal_factor(curr_month)
        new_customers_this_month = int(new_per_month * min(s_factor, 1.5))
        new_customers_this_month = min(new_customers_this_month, len(available_cids))

        for _ in range(new_customers_this_month):
            if available_cids:
                new_cid = available_cids.popleft()
                first_dt = datetime(curr_year, curr_month, 1)
                active_customers[new_cid] = first_dt

        if not active_customers:
            cids_result.extend([all_cids_pool[0]] * count_this_period)
            continue

        candidates = list(active_customers.keys())
        curr_dt    = datetime(curr_year, curr_month, 15)

        weights = []
        for c in candidates:
            f_date      = active_customers[c]
            cohort_year = f_date.year
            diff_months = (curr_dt.year - f_date.year) * 12 + (curr_dt.month - f_date.month)
            weights.append(get_retention_weight(diff_months, cohort_year))

        weights_arr = np.array(weights, dtype=float)
        weights_arr = weights_arr / weights_arr.sum()

        chosen = np.random.choice(candidates, size=count_this_period, replace=True, p=weights_arr)
        cids_result.extend(chosen.tolist())

    print(f"✅ Đã phân bổ {len(cids_result):,} customer IDs")

    # =========================
    # 5. SINH CÁC CỘT VECTORIZED
    # =========================
    cids_arr = np.array(cids_result)

    is_crisis = (order_dates_pd.year == 2023) & (order_dates_pd.month == 11)

    status_rand  = np.random.random(n)
    cancel_lim   = HCM_CONF["cancel_rate"]
    return_lim   = cancel_lim + np.where(is_crisis, 0.08, 0.02)
    statuses     = np.where(status_rand < cancel_lim, "canceled",
                   np.where(status_rand < return_lim, "returned", "delivered"))

    hw_hcm       = np.array(HOURLY_WEIGHTS_HCM, dtype=float)
    hw_hcm_prob  = hw_hcm / hw_hcm.sum()
    rh_buy       = np.random.choice(np.arange(24), size=n, p=hw_hcm_prob)
    rm_buy       = np.random.randint(0, 60, size=n)
    buy_ts       = order_dates_pd + pd.to_timedelta(rh_buy * 60 + rm_buy, unit="min")

    s_factors_order  = np.array([get_seasonal_factor(m) for m in order_dates_pd.month])
    proc_delay       = np.where(is_crisis | (s_factors_order > 1.5), 2, 0)
    processing_days  = np.random.randint(1, 3, size=n) + proc_delay
    transit_days     = np.random.randint(1, 5, size=n)
    rh_extra         = np.random.randint(1, 13, size=n)

    # --- EVENING PROCESSING DELAY ---
    # Đơn đặt từ 20h trở đi: kho không xử lý buổi tối
    # → bắt đầu đóng gói lúc 6-7h sáng hôm sau
    EVENING_CUTOFF    = 20
    morning_start     = np.random.choice([6, 7], size=n)
    is_evening        = rh_buy >= EVENING_CUTOFF
    hours_to_midnight = np.where(is_evening, 24 - rh_buy, 0)
    evening_extra     = np.where(is_evening, hours_to_midnight + morning_start, 0)

    carrier_ts        = buy_ts + pd.to_timedelta(processing_days * 24 + rh_extra + evening_extra, unit="h")
    delivered_ts      = carrier_ts + pd.to_timedelta(transit_days * 24 + rh_extra, unit="h")
    estimated_ts      = buy_ts + pd.to_timedelta(7 * 24, unit="h")
    approved_min      = np.random.randint(10, 61, size=n)
    approved_ts       = buy_ts + pd.to_timedelta(approved_min, unit="min")

    carriers     = np.random.choice(HCM_CONF["carriers"], size=n)
    product_ids  = np.random.choice(products["product_id"].values, size=n)
    seller_ids   = np.random.choice(sellers["seller_id"].values, size=n)

    # Giá có hệ số năm (lạm phát/biến động thị trường) × seasonal (cao điểm giá cao hơn)
    price_mults  = get_price_multiplier_hcm(order_dates_pd.year.values, order_dates_pd.month.values)
    base_prices  = np.random.uniform(HCM_CONF["price_range"][0], HCM_CONF["price_range"][1], size=n) * HCM_CONF["price_scale"]
    prices       = np.round(base_prices * price_mults, 2)
    dirty_mask   = np.random.random(n) < 0.01
    prices[dirty_mask] = -50.0

    order_ids = [str(uuid.uuid4())[:16] for _ in range(n)]

    fmt = "%Y/%m/%d %H:%M"
    buy_ts_str        = buy_ts.strftime(fmt)
    approved_ts_str   = approved_ts.strftime(fmt)
    carrier_ts_str    = carrier_ts.strftime(fmt)
    delivered_ts_str  = delivered_ts.strftime(fmt)
    estimated_ts_str  = estimated_ts.strftime(fmt)

    # =========================
    # 6. TẠO DATAFRAMES
    # =========================
    orders_df = pd.DataFrame({
        "order_id":                       order_ids,
        "customer_id":                    cids_arr,
        "order_status":                   statuses,
        "carrier_name":                   carriers,
        "order_purchase_timestamp":       buy_ts_str,
        "order_approved_at":              approved_ts_str,
        "order_delivered_carrier_date":   np.where(statuses != "canceled", carrier_ts_str, None),
        "order_delivered_customer_date":  np.where(statuses == "delivered", delivered_ts_str, None),
        "order_estimated_delivery_date":  estimated_ts_str,
        "branch_code":                    "HCM",
    })

    items_df = pd.DataFrame({
        "order_id":            order_ids,
        "order_item_id":       1,
        "product_id":          product_ids,
        "seller_id":           seller_ids,
        "price":               prices,
        "freight_value":       20.0,
        "shipping_limit_date": (buy_ts + pd.to_timedelta(3 * 24, unit="h")).strftime(fmt),
    })

    payment_types = np.random.choice(
        ["credit_card", "bank_transfer", "cod", "e_wallet"],
        size=n, p=[0.30, 0.40, 0.20, 0.10]
    )
    payments_df = pd.DataFrame({
        "order_id":             order_ids,
        "payment_sequential":   1,
        "payment_type":         payment_types,
        "payment_installments": 1,
        "payment_value":        prices + 20,
    })

    review_del_mask  = (statuses == "delivered") & (np.random.random(n) < 0.20)
    review_ret_mask  = (statuses == "returned")  & (np.random.random(n) < 0.30)
    review_mask      = review_del_mask | review_ret_mask
    n_reviews        = review_mask.sum()

    scores_del = np.random.choice([1, 2, 3, 4, 5], size=n, p=[0.05, 0.10, 0.20, 0.30, 0.35])
    scores_ret = np.random.choice([1, 2],           size=n, p=[0.50, 0.50])
    scores     = np.where(review_del_mask, scores_del, scores_ret)

    rev_delivered_ts = delivered_ts[review_mask]
    reviews_df = pd.DataFrame({
        "review_id":              [str(uuid.uuid4())[:16] for _ in range(n_reviews)],
        "order_id":               np.array(order_ids)[review_mask],
        "review_score":           scores[review_mask],
        "review_creation_date":   (rev_delivered_ts + pd.to_timedelta(24, unit="h")).strftime(fmt),
        "review_answer_timestamp":(rev_delivered_ts + pd.to_timedelta(48, unit="h")).strftime(fmt),
    })

    print(f"  Orders: {len(orders_df):,} | Items: {len(items_df):,} | Reviews: {n_reviews:,}")

    # =========================
    # 7. SINH BẢNG MARKETING COST
    # =========================
    print("📣 Sinh bảng marketing cost HCM...")
    marketing_df = generate_marketing_cost(
        date_range=date_range,
        branch_code="HCM",
        marketing_daily_range=HCM_CONF["marketing_daily_range"],
        seasonal_fn=get_seasonal_factor,
        marketing_daily_range_by_year=HCM_CONF["marketing_daily_range_by_year"],
    )
    print(f"  Marketing rows: {len(marketing_df):,}")

    # =========================
    # 8. LOAD TO BRONZE
    # =========================
    data_map = {
        "olist_geolocation_dataset":     geo,
        "olist_order_customer_dataset":  customers_hcm,
        "olist_sellers_dataset":         sellers,
        "olist_products_dataset":        products,
        "olist_orders_dataset":          orders_df,
        "olist_order_items_dataset":     items_df,
        "olist_order_payments_dataset":  payments_df,
        "olist_order_reviews_dataset":   reviews_df,
        "olist_marketing_cost_dataset":  marketing_df,   # ← bảng mới
    }

    # SQLAlchemy 2.x: to_sql() cần connection, không nhận Engine trực tiếp
    for table, df in data_map.items():
        with engine.begin() as conn:
            df.to_sql(table, conn, schema="bronze", if_exists="replace", index=False,
                    chunksize=50000, method="multi")
        print(f"✅ Loaded {len(df):,} rows → bronze.{table}")


if __name__ == "__main__":
    generate_and_import_data_v2()
