# E-Commerce Data Pipeline — Tổng Quan Dự Án

## Mục Tiêu

Xây dựng một **Data Pipeline end-to-end** tích hợp dữ liệu bán hàng từ **3 chi nhánh thương mại điện tử** tại Việt Nam (TP.HCM, Hà Nội, Đà Nẵng) vào một kho dữ liệu tập trung, sau đó dùng Machine Learning để **dự báo Q1/2025** cho:

- Doanh thu (revenue)
- Khách hàng mới (new customers)
- Số lượng sản phẩm bán (items sold)
- Tỷ lệ rời bỏ (churn rate)
- 5 danh mục sản phẩm: Electronics, Home, Fashion, Toys, Tools

---

## Kiến Trúc Tổng Thể

```
[3 Chi Nhánh]          [Xử Lý Dữ Liệu]              [Đầu Ra]
   HCM (SQL)    ─┐
   HN  (CSV)   ──┼─→  Bronze  →  Silver  →  Gold  →  ML Forecast  →  Power BI
   DN  (CSV)   ─┘     (Raw)     (Sạch)   (Tổng hợp)  (Dự báo)     (Dashboard)
```

### Medallion Architecture (3 tầng dữ liệu)

| Tầng | Vị trí | Nội dung |
|------|--------|----------|
| **Bronze** | `bronze.*` (central DB) | Dữ liệu thô từ 3 chi nhánh, chưa xử lý |
| **Silver** | `silver.*` | Chuẩn hóa timestamp, giá tiền, danh mục |
| **Gold** | `gold.*` | Fact tables: sales, delivery, customer segment, marketing |

---

## Stack Công Nghệ

| Thành Phần | Công Nghệ |
|-----------|-----------|
| Orchestration | Apache Airflow 2.10.4 |
| Database | PostgreSQL 15 (2 instance) |
| Data Processing | Python 3.10, Pandas, SQLAlchemy |
| ML Models | XGBoost 2.0.3 + Prophet 1.1.5 |
| Visualization | Power BI |
| Containerization | Docker + Docker Compose |
| Synthetic Data | Faker 22.6.0 |

---

## Cấu Trúc Thư Mục

Xem [README.md](../README.md#cấu-trúc-thư-mục).

---

## Luồng Dữ Liệu Chi Tiết

### Bước 1 — Sinh Dữ Liệu Tổng Hợp

Vì đây là dự án demo, dữ liệu được **sinh nhân tạo** bằng Faker với các đặc tính thực tế:
- **500,000 khách hàng dùng chung** — đảm bảo không trùng ID giữa chi nhánh
- **HCM** (chi nhánh lớn nhất): Có cohort retention, mô hình mua theo giờ trong ngày (peak 21:00), giá theo mùa
- **HN** (chi nhánh vừa): Volume thấp hơn, seasonal pattern khác
- **DN** (chi nhánh nhỏ nhất): Volume thấp nhất, customer pool riêng

### Bước 2 — Bronze Layer (Ingestion)

`merge_table.py` đọc dữ liệu từ:
- DB HCM (PostgreSQL trực tiếp)
- CSV files của HN và DN

Ghi vào **Central DB** (`bronze.*`) gồm 9 bảng:

| Bảng | Nội dung |
|------|----------|
| `orders_dataset` | Đơn hàng, trạng thái, ngày giao |
| `order_items_dataset` | Chi tiết sản phẩm, giá, phí ship |
| `order_customer_dataset` | Thông tin khách hàng |
| `order_payments_dataset` | Phương thức thanh toán |
| `order_reviews_dataset` | Đánh giá và nhận xét |
| `products_dataset` | Danh mục, kích thước, trọng lượng |
| `sellers_dataset` | Thông tin người bán |
| `geolocation_dataset` | Tọa độ địa lý |
| `marketing_cost_dataset` | Chi phí marketing theo kênh |

### Bước 3 — Silver Layer (Cleaning)

`silver.sql` chuẩn hóa:
- **Timestamp**: Xử lý 2 định dạng `DD/MM/YYYY` và `YYYY/MM/DD`
- **Giá tiền**: Loại bỏ "VND", dấu phẩy → parse thành số
- **Trạng thái đơn hàng**: Normalize → `Delivered` / `Canceled` / `Returned`
- **Danh mục sản phẩm**: Dịch từ tiếng Việt sang tiếng Anh

### Bước 4 — Gold Layer (Aggregation)

`gold.sql` tạo 4 fact tables:

| Fact Table | Nội dung |
|-----------|----------|
| `fact_sales_performance` | KPI đơn hàng: doanh thu, số lượng, ngày trong tuần |
| `fact_operations_delivery` | Logistics: thời gian xử lý, transit, tỷ lệ giao trễ |
| `fact_customer_segment` | RFM scoring: Recency, Frequency, Monetary |
| `fact_marketing_cost` | Chi phí theo kênh: social media vs. search ads |

### Bước 5 — Feature Engineering

`gold_forecast_features.sql` tạo bảng `gold.forecast_features`:
- Granularity: **Monthly × Branch** (60 tháng × 3 chi nhánh = 180 hàng)
- Features: lag t-1/t-2/t-3, rolling mean 3 tháng, YoY so sánh, seasonality index, marketing ROI

### Bước 6 — ML Training & Dự Báo

`train_forecast.py` sử dụng **Ensemble Model**:

```
Dự báo cuối = 60% Prophet  +  40% XGBoost
```

| Model | Vai Trò |
|-------|---------|
| **Prophet** | Bắt pattern mùa vụ dài hạn (Tết, 10/10, 11/11, 12/12) |
| **XGBoost** | Bắt quan hệ phi tuyến giữa các features |

**Targets được dự báo:**
- `target_new_customers` — khách hàng mới/tháng
- `target_revenue` — tổng doanh thu (VNĐ)
- `target_items_sold` — số sản phẩm bán
- `target_churn_rate` — tỷ lệ khách rời bỏ
- `target_orders_{category}` — đơn hàng theo 5 danh mục

**Validation:** TimeSeriesSplit 5 folds — ngăn data leakage  
**Backtest:** Q4/2024 làm hold-out để đo độ chính xác  
**Confidence level** dựa trên MAPE: <10% = High, 10-20% = Medium, >20% = Low

---

## Infrastructure: Docker

### 2 PostgreSQL Instances

| Instance | Port | Vai Trò |
|---------|------|---------|
| `db_hcm` | 5433 | DB chi nhánh HCM (cũng chứa bảng logging) |
| `db_central` | 5434 | Kho dữ liệu trung tâm (Bronze/Silver/Gold) |

### Airflow Services

| Service | Port | Vai Trò |
|---------|------|---------|
| `airflow_webserver` | 8080 | Web UI để monitor/trigger DAG |
| `airflow_scheduler` | — | Lên lịch và chạy tasks |

**Credentials:** cấu hình trong file `.env` (copy từ `.env.example`) — không commit lên Git.

---

## Airflow DAG — 10 Tasks

```
generate_shared_customers
        ↓
infrastructure_setup
        ↓
    ┌───┼───┐
  HCM   HN  DN   (parallel)
    └───┴───┘
        ↓
   merge_branches
        ↓
  build_silver_layer
        ↓
   build_gold_layer
        ↓
build_forecast_features
        ↓
 train_forecast_model   →  output/forecast_q1_2025.xlsx
```

**Retry policy:** 2 lần, delay 5 phút  
**Email alerts:** Retry warning → Failure details → Success summary  
**Max concurrent runs:** 1

---

## Output

### File Excel: `forecast_q1_2025.xlsx`

| Sheet | Nội dung |
|-------|----------|
| Sheet 1 | Dự báo tổng hợp: revenue, items, new_customers theo tháng + chi nhánh |
| Sheet 2 | Dự báo theo 5 danh mục sản phẩm |
| Sheet 3 | Dự báo churn rate |
| Sheet 4 | Backtest metrics, MAPE, confidence level |

### Database: `gold.forecast_q1_2025`
Kết nối trực tiếp với Power BI để visualize.

### Power BI Dashboard — `dashboard/Dashboard.pbip`
Dashboard chính thức của dự án (bản gốc: `Dashboard.pbix` ở thư mục gốc), lưu dưới dạng **PBIP** (text, version-control được).
7 trang: Executive Overview · Customer Behavior & Retention · Segmentation & Scoring ·
Marketing & Channel · Operations & Partners · Forecast Q1-2025 · KPI Dictionary.

---

## Cách Chạy Dự Án

### Option 1: Chạy thủ công

```bash
cp .env.example .env          # điền mật khẩu
docker compose up -d db_hcm db_central
docker compose --profile manual run --rm data_app
```

### Option 2: Chạy qua Airflow

```bash
# Lần đầu: khởi tạo metadata DB + tài khoản admin
docker compose --profile init run --rm airflow_init

# Khởi động toàn bộ hệ thống
docker compose up -d airflow_webserver airflow_scheduler db_hcm db_central

# Mở Web UI
# http://localhost:8080

# Trigger DAG: ecommerce_data_pipeline
```

### Kết nối Database trực tiếp

```
HCM Branch:     postgresql://<POSTGRES_USER>:<POSTGRES_PASSWORD>@localhost:5433/branch_hcm
Central DWH:    postgresql://<POSTGRES_USER>:<POSTGRES_PASSWORD>@localhost:5434/postgres
```

---

## Những Kỹ Thuật Nổi Bật

1. **Cohort Retention Modeling** — Mô phỏng vòng đời khách hàng thực tế theo từng cohort năm
2. **Seasonality Encoding** — Mã hóa pattern theo giờ, ngày trong tuần, tháng, quý
3. **Lag Feature Engineering** — Tự hồi quy t-1, t-2, t-3 + rolling mean 3 tháng
4. **Cross-branch Deduplication** — Pool khách hàng chung ngăn trùng ID nhưng cho phép mua ở nhiều chi nhánh
5. **Time Series Validation** — TimeSeriesSplit tránh data leakage trong cross-validation
6. **Ensemble Forecasting** — Kết hợp điểm mạnh của Prophet (seasonality) và XGBoost (non-linear patterns)
7. **Confidence Intervals** — Backtest-based MAPE để đánh giá độ tin cậy dự báo

---

## Tóm Tắt Một Câu

> Dự án xây dựng pipeline dữ liệu end-to-end: sinh dữ liệu tổng hợp cho 3 chi nhánh thương mại điện tử Việt Nam, xử lý theo kiến trúc Bronze/Silver/Gold, sau đó dùng ensemble ML (Prophet + XGBoost) để dự báo doanh thu, khách hàng và tỷ lệ churn cho Q1/2025, toàn bộ được điều phối bởi Apache Airflow và trực quan hóa qua Power BI.
