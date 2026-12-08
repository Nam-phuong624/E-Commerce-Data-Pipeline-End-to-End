from collections import deque
import pandas as pd
import numpy as np
import random
from faker import Faker
from datetime import datetime, timedelta
import os
import uuid
import shared_customers
from sqlalchemy import create_engine
from config import SOURCE_DB_URL, MASTER_PRODUCTS_FILE, SHARED_CUSTOMERS_FILE, BRANCH_HN_DIR

fake = Faker("vi_VN")

HN_CONF = {
    "daily_range": (90, 110),
    "price_scale": 1.0,
    "carriers": ["GHTK", "Viettel Post", "GHN", "VNPost"],
    "cancel_rate": 0.05,
    # HN - Thị trường Ổn định: marketing tăng đều theo năm, ít biến động hơn HCM
    # Được tính để LTV/CAC nằm trong 1.3–4.5
    "marketing_daily_range": (9_000_000, 14_000_000),   # fallback (2020)
    "marketing_daily_range_by_year": {
        2020: (9_000_000,  14_000_000),   # thị trường ổn định, dịch bệnh
        2021: (8_500_000,  17_000_000),   # hồi phục nhẹ
        2022: (12_000_000, 23_000_000),   # cạnh tranh tăng
        2023: (16_000_000, 27_000_000),   # tăng mạnh sau dịch
        2024: (19_000_000, 32_000_000),   # đỉnh ngân sách
    },
    # Price: điều chỉnh range xuống để cân bằng LTV/CAC
    "price_range": (50_000, 550_000),
    "price_year_multiplier": {
        2020: 0.80,
        2021: 0.80,
        2022: 1.00,
        2023: 1.15,
        2024: 1.25,
    },
    "price_seasonal_factor": {
        1: 0.75, 2: 0.70, 3: 0.82,   # Q1: tháng sau Tết mua sắm thấp
        4: 0.88, 5: 0.92, 6: 1.05,   # Q2: tăng dần, tháng 6 sale mid-year
        7: 0.98, 8: 0.95, 9: 1.08,   # Q3: tháng 8 thấp, tháng 9 bắt đầu mùa
        10: 1.18, 11: 1.45, 12: 1.65, # Q4: cao điểm 11/11, Giáng Sinh, Tết
    },
}
# Đỉnh cực cao vào 12h trưa và 21h tối
HOURLY_WEIGHTS_HN = [
    5, 2, 1, 1, 1, 2,        # 0h - 5h
    15, 30, 50, 70, 90, 150, # 6h - 11h
    200, 120, 80, 70, 80, 100, # 12h - 17h (Đỉnh mạnh lúc nghỉ trưa)
    140, 160, 170, 120, 60, 20 # 18h - 23h
]
# Hệ số ngày trong tuần — đầu tuần thấp hơn rõ rệt, cuối tuần tăng mạnh
# 0=Thứ 2, 1=Thứ 3, ..., 5=Thứ 7, 6=Chủ nhật
DOW_FACTORS_HN = {
    0: 0.72,  # Thứ 2 — thấp nhất, đầu tuần người bận trở lại sau nghỉ
    1: 0.80,  # Thứ 3
    2: 0.90,  # Thứ 4
    3: 0.98,  # Thứ 5
    4: 1.12,  # Thứ 6 — bắt đầu tăng, chuẩn bị cuối tuần
    5: 1.30,  # Thứ 7 — đỉnh cao nhất
    6: 1.18,  # Chủ nhật — cao, nhưng nhiều người chuẩn bị tuần mới
}
# =========================
# COHORT RETENTION CONFIG - PER YEAR
# =========================

def _build_curve(m1: float, m12: float) -> dict:
    decay = (m12 / m1) ** (1 / 11)
    curve = {0: 1.0}
    for t in range(1, 25):
        curve[t] = round(max(m1 * (decay ** (t - 1)), 0.005), 4)
    return curve

RETENTION_BY_YEAR = {
    2020: _build_curve(m1=0.25 * 0.80, m12=0.05 * 0.80),
    2021: _build_curve(m1=0.35 * 0.80, m12=0.02 * 0.80),
    2022: _build_curve(m1=0.20 * 0.80, m12=0.06 * 0.80),
    2023: _build_curve(m1=0.28 * 0.80, m12=0.10 * 0.80),
    2024: _build_curve(m1=0.32 * 0.80, m12=0.15 * 0.80),
}

def get_retention_weight_hn(diff_months: int, cohort_year: int) -> float:
    if diff_months <= 0:
        return 1.0
    curve = RETENTION_BY_YEAR.get(cohort_year, RETENTION_BY_YEAR[2020])
    if diff_months in curve:
        return curve[diff_months]
    return max(0.005, curve[24] * (0.90 ** (diff_months - 24)))


def get_price_multiplier_hn(years: np.ndarray, months: np.ndarray) -> np.ndarray:
    """Tính hệ số giá theo năm × seasonal cho từng đơn hàng (HN)."""
    year_mults  = np.array([HN_CONF["price_year_multiplier"].get(y, 1.0) for y in years])
    month_mults = np.array([HN_CONF["price_seasonal_factor"].get(m, 1.0) for m in months])
    return year_mults * month_mults

def get_seasonal_factor_hn(month: int) -> float:
    factors = {
        1: 0.6, 2: 0.4, 3: 0.8,
        4: 0.9, 5: 1.0, 6: 1.1,
        7: 1.0, 8: 1.0, 9: 1.2,
        10: 1.6, 11: 2.1, 12: 2.8,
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
    - Chi phí nền: random trong range theo NĂM để phản ánh tăng ngân sách qua các năm
    - Nhân thêm seasonal_factor để phản ánh tăng chi tiêu vào mùa cao điểm
    - Phân bổ chi phí theo kênh: social_media, search_ads, email, influencer, offline
    """
    channels    = ["social_media", "search_ads", "email", "influencer", "offline"]
    base_ratios = np.array([0.30, 0.25, 0.10, 0.20, 0.15])

    rows = []
    for date in date_range:
        year = date.year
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
            "date":          date.strftime("%d/%m/%Y"),   # HN dùng format DD/MM/YYYY
            "branch_code":   branch_code,
            "total_cost":    total_cost,
            "season_factor": round(float(s_factor), 2),
        }
        for ch, cost in zip(channels, channel_costs):
            row[f"cost_{ch}"] = int(cost)
        rows.append(row)

    return pd.DataFrame(rows)


def generate_hanoi_branch_data_final():
    output_path = str(BRANCH_HN_DIR)
    os.makedirs(output_path, exist_ok=True)

    # =========================
    # 1. LOAD MASTER PRODUCTS
    # =========================
    MASTER_FILE = str(MASTER_PRODUCTS_FILE)
    if not os.path.exists(MASTER_FILE):
        print(f"❌ Lỗi: Không tìm thấy file {MASTER_FILE}")
        return
    df_master = pd.read_csv(MASTER_FILE)

    # =========================
    # 2. MASTER DATA HÀ NỘI
    # =========================
    hn_districts = [
        "Quận Ba Đình", "Quận Hoàn Kiếm", "Quận Hai Bà Trưng",
        "Quận Đống Đa", "Quận Cầu Giấy", "Quận Long Biên",
    ]
    geo = pd.DataFrame([
        {
            "geolocation_zip_code_prefix": i,
            "geolocation_lat": round(random.uniform(20.95, 21.05), 6),
            "geolocation_lng": round(random.uniform(105.75, 105.85), 6),
            "geolocation_city": random.choice(hn_districts),
            "geolocation_state": "HN",
        }
        for i in range(2000, 2020)
    ])

    engine_hcm = create_engine(SOURCE_DB_URL)
    try:
        # SQLAlchemy 2.x: pd.read_sql cần connection, không nhận Engine trực tiếp
        with engine_hcm.connect() as conn:
            hcm_ids = pd.read_sql("SELECT customer_id FROM bronze.olist_order_customer_dataset", conn)["customer_id"].tolist()
    except Exception as e:
        print(f"⚠️ Không lấy được ID HCM: {e}")
        hcm_ids = []

    shared_df = pd.read_csv(SHARED_CUSTOMERS_FILE)
    available_for_hn = shared_df[~shared_df["customer_id"].isin(hcm_ids)]
    customers_hn = shared_df.iloc[290000:420000].copy()
    customers_hn = available_for_hn[available_for_hn["customer_id"].isin(customers_hn["customer_id"])].copy()
    customers_hn["customer_city"] = "Hà Nội"
    customers_hn["customer_zip_code_prefix"] = np.random.choice(
        geo["geolocation_zip_code_prefix"].values, size=len(customers_hn)
    )
    customers_hn["branch_code"] = "HN"

    sellers = pd.DataFrame([
        {
            "seller_id": f"SELL_HN_{i}",
            "seller_zip_code_prefix": random.choice(geo["geolocation_zip_code_prefix"].values),
            "seller_city": "Hà Nội",
            "seller_state": "HN",
        }
        for i in range(10)
    ])

    # =========================
    # 3. PRODUCTS - VN CATEGORY
    # =========================
    product_map_vn = {
        "Bearings": "vòng bi",
        "Lubricants": "mỡ bôi trơn",
        "Seals": "phớt chặn",
        "Tools": "dụng cụ",
    }
    products_hn = df_master.copy()
    products_hn["product_category_name"] = products_hn["product_category_name"].map(product_map_vn)

    # =========================
    # 4. TÍNH SỐ ĐƠN MỖI NGÀY
    # =========================
    start_date = datetime(2020, 1, 1)
    end_date   = datetime(2025, 1, 1)
    days       = (end_date - start_date).days

    date_range   = pd.date_range(start_date, periods=days, freq="D")
    months_arr   = date_range.month.values
    years_arr    = date_range.year.values
    season_facts = np.array([get_seasonal_factor_hn(m) for m in months_arr])
    y_growth     = 1 + (years_arr - 2020) * 0.10
    dow_facts    = np.array([DOW_FACTORS_HN[d] for d in date_range.dayofweek])
    base_counts  = np.random.randint(HN_CONF["daily_range"][0], HN_CONF["daily_range"][1] + 1, size=days)
    daily_counts = (base_counts * season_facts * y_growth * dow_facts).astype(int)
    total_orders = int(daily_counts.sum())
    print(f"📊 Tổng số đơn dự kiến HN: {total_orders:,}")

    order_dates    = np.repeat(date_range.values, daily_counts)
    order_dates_pd = pd.DatetimeIndex(order_dates)
    n              = total_orders

    # =========================
    # 5. COHORT RETENTION - PHÂN BỔ CUSTOMER IDs
    # =========================
    all_cids_pool = list(customers_hn["customer_id"].unique())
    np.random.shuffle(all_cids_pool)
    available_cids = deque(all_cids_pool)

    total_months  = 60
    new_per_month = len(all_cids_pool) / total_months

    active_customers = {}
    cids_result = []
    order_months = order_dates_pd.to_period("M")

    for period, grp_idx in pd.Series(np.arange(n)).groupby(order_months):
        curr_year  = period.year
        curr_month = period.month
        count_this = len(grp_idx)

        if curr_month == 1:
            print(f"  📅 Năm {curr_year}...")

        s_factor  = get_seasonal_factor_hn(curr_month)
        new_count = int(new_per_month * min(s_factor, 1.5))
        new_count = min(new_count, len(available_cids))
        for _ in range(new_count):
            if available_cids:
                cid    = available_cids.popleft()
                active_customers[cid] = datetime(curr_year, curr_month, 1)

        if not active_customers:
            cids_result.extend([all_cids_pool[0]] * count_this)
            continue

        candidates = list(active_customers.keys())
        curr_dt    = datetime(curr_year, curr_month, 15)
        weights    = []
        for c in candidates:
            f = active_customers[c]
            diff = (curr_dt.year - f.year) * 12 + (curr_dt.month - f.month)
            weights.append(get_retention_weight_hn(diff, f.year))

        w_arr = np.array(weights, dtype=float)
        w_arr = w_arr / w_arr.sum()
        chosen = np.random.choice(candidates, size=count_this, replace=True, p=w_arr)
        cids_result.extend(chosen.tolist())

    print(f"✅ Đã phân bổ {len(cids_result):,} customer IDs (HN)")

    # =========================
    # 6. SINH CÁC CỘT VECTORIZED
    # =========================
    cids_arr  = np.array(cids_result)

    status_rand = np.random.random(n)
    statuses    = np.where(status_rand < HN_CONF["cancel_rate"], "canceled",
                  np.where(status_rand < HN_CONF["cancel_rate"] + 0.03, "returned", "delivered"))

    fmt = "%d/%m/%Y %H:%M"
    hw_hn       = np.array(HOURLY_WEIGHTS_HN, dtype=float)
    hw_hn_prob  = hw_hn / hw_hn.sum()
    rh_buy      = np.random.choice(np.arange(24), size=n, p=hw_hn_prob)
    rm_buy      = np.random.randint(0, 60, size=n)
    buy_ts      = order_dates_pd + pd.to_timedelta(rh_buy * 60 + rm_buy, unit="min")

    winter_delay    = np.where(order_dates_pd.month.isin([11, 12]), 1, 0)
    proc_days       = np.random.randint(1, 4, size=n) + winter_delay
    transit_days    = np.random.randint(2, 7, size=n)
    rh_extra        = np.random.randint(1, 13, size=n)

    # --- EVENING PROCESSING DELAY ---
    # Đơn đặt từ 20h trở đi: kho không xử lý buổi tối
    # → bắt đầu đóng gói lúc 6-7h sáng hôm sau
    # Extra delay = (24 - giờ đặt) + giờ bắt đầu sáng hôm sau (6 hoặc 7h)
    EVENING_CUTOFF = 20
    morning_start   = np.random.choice([6, 7], size=n)          # kho mở 6h hoặc 7h
    is_evening      = rh_buy >= EVENING_CUTOFF
    hours_to_midnight = np.where(is_evening, 24 - rh_buy, 0)
    evening_extra   = np.where(is_evening, hours_to_midnight + morning_start, 0)

    carrier_ts   = buy_ts + pd.to_timedelta(proc_days * 24 + rh_extra + evening_extra, unit="h")
    delivered_ts = carrier_ts + pd.to_timedelta(transit_days * 24 + rh_extra, unit="h")
    estimated_ts = buy_ts + pd.to_timedelta(np.random.randint(5, 11, size=n) * 24, unit="h")
    approved_min = np.random.randint(10, 61, size=n)
    approved_ts  = buy_ts + pd.to_timedelta(approved_min, unit="min")

    carriers    = np.random.choice(HN_CONF["carriers"], size=n)
    product_ids = np.random.choice(products_hn["product_id"].values, size=n)
    seller_ids  = np.random.choice(sellers["seller_id"].values, size=n)

    # Giá có hệ số năm × seasonal
    price_mults = get_price_multiplier_hn(order_dates_pd.year.values, order_dates_pd.month.values)
    base_prices = np.random.uniform(HN_CONF["price_range"][0], HN_CONF["price_range"][1], size=n) * HN_CONF["price_scale"]
    prices      = np.round(base_prices * price_mults, 2)
    order_ids   = [str(uuid.uuid4())[:16] for _ in range(n)]

    buy_ts_str       = buy_ts.strftime(fmt)
    approved_ts_str  = approved_ts.strftime(fmt)
    carrier_ts_str   = carrier_ts.strftime(fmt)
    delivered_ts_str = delivered_ts.strftime(fmt)
    estimated_ts_str = estimated_ts.strftime(fmt)

    # =========================
    # 7. TẠO DATAFRAMES
    # =========================
    not_canceled = statuses != "canceled"
    is_delivered = statuses == "delivered"

    orders_df = pd.DataFrame({
        "order_id":                       order_ids,
        "customer_id":                    cids_arr,
        "order_status":                   statuses,
        "carrier_name":                   carriers,
        "order_purchase_timestamp":       buy_ts_str,
        "order_approved_at":              approved_ts_str,
        "order_delivered_carrier_date":   np.where(not_canceled, carrier_ts_str, None),
        "order_delivered_customer_date":  np.where(is_delivered, delivered_ts_str, None),
        "order_estimated_delivery_date":  estimated_ts_str,
        "branch_code":                    "HN",
    })

    nc_mask = not_canceled
    items_df = pd.DataFrame({
        "order_id":            np.array(order_ids)[nc_mask],
        "order_item_id":       1,
        "product_id":          product_ids[nc_mask],
        "seller_id":           seller_ids[nc_mask],
        "price":               prices[nc_mask],
        "freight_value":       15.0,
        "shipping_limit_date": (buy_ts[nc_mask] + pd.to_timedelta(3 * 24, unit="h")).strftime(fmt),
    })

    payments_df = pd.DataFrame({
        "order_id":             np.array(order_ids)[nc_mask],
        "payment_sequential":   1,
        "payment_type":         np.random.choice(["credit_card", "bank_transfer", "cod", "e_wallet"], size=nc_mask.sum()),
        "payment_installments": 1,
        "payment_value":        [f"{v:.0f} VND" for v in (prices[nc_mask] + 15)],
    })

    rev_del  = is_delivered & (np.random.random(n) < 0.20)
    rev_ret  = (statuses == "returned") & (np.random.random(n) < 0.30)
    rev_mask = rev_del | rev_ret
    n_rev    = rev_mask.sum()

    sc_del = np.random.choice([1, 2, 3, 4, 5], size=n, p=[0.05, 0.10, 0.20, 0.30, 0.35])
    sc_ret = np.random.choice([1, 2], size=n)
    scores = np.where(rev_del, sc_del, sc_ret)

    rev_del_ts = delivered_ts[rev_mask]
    reviews_df = pd.DataFrame({
        "review_id":              [str(uuid.uuid4())[:16] for _ in range(n_rev)],
        "order_id":               np.array(order_ids)[rev_mask],
        "review_score":           scores[rev_mask],
        "review_creation_date":   (rev_del_ts + pd.to_timedelta(24, unit="h")).strftime(fmt),
        "review_answer_timestamp":(rev_del_ts + pd.to_timedelta(np.random.randint(2, 5, n_rev) * 24, unit="h")).strftime(fmt),
    })

    print(f"  Orders: {len(orders_df):,} | Items: {len(items_df):,} | Reviews: {n_rev:,}")

    # =========================
    # 8. SINH BẢNG MARKETING COST
    # =========================
    print("📣 Sinh bảng marketing cost HN...")
    marketing_df = generate_marketing_cost(
        date_range=date_range,
        branch_code="HN",
        marketing_daily_range=HN_CONF["marketing_daily_range"],
        seasonal_fn=get_seasonal_factor_hn,
        marketing_daily_range_by_year=HN_CONF["marketing_daily_range_by_year"],
    )
    print(f"  Marketing rows: {len(marketing_df):,}")

    # =========================
    # 9. EXPORT CSV
    # =========================
    export_map = {
        "geolocation_dataset":     geo,
        "order_customer_dataset":  customers_hn,
        "sellers_dataset":         sellers,
        "products_dataset":        products_hn,
        "orders_dataset":          orders_df,
        "order_items_dataset":     items_df,
        "order_payments_dataset":  payments_df,
        "order_reviews_dataset":   reviews_df,
        "marketing_cost_dataset":  marketing_df,   # ← bảng mới
    }
    for name, df in export_map.items():
        df.to_csv(os.path.join(output_path, f"HN_{name}.csv"), index=False, encoding="utf-8-sig")

    print("✅ Đã hoàn tất Hà Nội.")


if __name__ == "__main__":
    generate_hanoi_branch_data_final()
