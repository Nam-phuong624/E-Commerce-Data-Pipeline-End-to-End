# E-Commerce Data Pipeline — End-to-End

Pipeline dữ liệu end-to-end cho **3 chi nhánh thương mại điện tử** (TP.HCM, Hà Nội, Đà Nẵng):
sinh dữ liệu → hợp nhất vào kho dữ liệu theo kiến trúc **Medallion (Bronze / Silver / Gold)** →
dự báo **Q1/2025** bằng ensemble **Prophet + XGBoost** → trực quan hoá trên **Power BI**.
Toàn bộ được điều phối bởi **Apache Airflow** và chạy trong **Docker**.

```
 HCM (PostgreSQL) ─┐
 HN  (CSV)        ─┼─► Bronze ─► Silver ─► Gold ─► Forecast (Prophet+XGBoost) ─► Power BI
 DN  (CSV)        ─┘   (thô)     (sạch)   (fact)   gold.forecast_q1_2025          Dashboard.pbix
```

| Thành phần | Công nghệ |
|---|---|
| Orchestration | Apache Airflow 2.10.4 |
| Database | PostgreSQL 15 (2 instance: chi nhánh HCM + kho trung tâm) |
| Xử lý dữ liệu | Python 3.10, Pandas, SQLAlchemy, SQL |
| Machine Learning | Prophet 1.1.5, XGBoost 2.0.3, scikit-learn |
| Dashboard | Power BI (định dạng PBIP) |
| Hạ tầng | Docker, Docker Compose |

## Cấu trúc thư mục

```
├── dags/
│   └── ecommerce_pipeline_dag.py   # Airflow DAG (10 task, retry + email cảnh báo)
├── scripts/
│   ├── config.py                   # Cấu hình tập trung: DB URL, đường dẫn (đọc từ .env)
│   ├── main.py                     # Chạy toàn bộ pipeline không cần Airflow
│   ├── connect.py                  # Tạo database, schema, bảng logging
│   ├── shared_customers.py         # Sinh pool khách hàng dùng chung
│   ├── generate_shared_customers.py
│   ├── generate_hcm_data.py        # Chi nhánh HCM → ghi thẳng PostgreSQL
│   ├── generate_hn_data.py         # Chi nhánh Hà Nội → CSV
│   ├── generate_dn_data.py         # Chi nhánh Đà Nẵng → CSV
│   ├── merge_table.py              # Gộp 3 chi nhánh → Bronze
│   ├── master_products.py          # Sinh danh mục sản phẩm chuẩn
│   ├── create_tables_hcm.sql       # Schema DB HCM
│   ├── create_tables_source.sql    # Schema Bronze (kho trung tâm)
│   ├── silver.sql                  # Làm sạch, chuẩn hoá → Silver
│   ├── gold.sql                    # Fact tables → Gold
│   ├── gold_forecast_features.sql  # Feature engineering cho ML
│   ├── train_forecast.py           # Train + dự báo Q1/2025
│   └── init_airflow_db.sql         # Tạo DB metadata cho Airflow
├── Dashboard.pbix                  # ⇦ Dashboard Power BI kèm dữ liệu (Git LFS)
├── dashboard/                      # Bản PBIP (text) của Dashboard.pbix
│   ├── Dashboard.pbip
│   ├── Dashboard.Report/           # Định nghĩa report (7 trang, PBIR)
│   └── Dashboard.SemanticModel/    # Semantic model (TMDL: bảng, measure, quan hệ)
├── src_data/                       # CSV do pipeline sinh ra (không commit)
├── output/forecast_q1_2025.xlsx    # Kết quả dự báo mẫu (4 sheet)
├── notebooks/eda.ipynb             # Phân tích khám phá
├── docs/
│   ├── PROJECT_SUMMARY.md          # Tổng quan chi tiết dự án
│   ├── forecast_q1_2025_blueprint.md  # Thiết kế mô hình dự báo
│   └── data_profiling_report.csv
├── master_products_reference.csv   # Danh mục sản phẩm dùng chung cho 3 chi nhánh
├── docker-compose.yml
├── Dockerfile                      # Image chạy pipeline thủ công
├── Dockerfile.airflow              # Image Airflow
├── requirements.txt / requirements-airflow.txt
└── .env.example                    # Mẫu biến môi trường (copy thành .env)
```

## Cài đặt & chạy

**Yêu cầu:** Docker Desktop, Power BI Desktop (để xem dashboard).

```bash
# 1. Tạo file cấu hình (điền mật khẩu DB, SMTP...)
cp .env.example .env

# 2. Khởi động 2 PostgreSQL
docker compose up -d db_hcm db_central
```

**Cách A — chạy qua Airflow (khuyến nghị)**

```bash
docker compose --profile init run --rm airflow_init     # chỉ lần đầu
docker compose up -d airflow_webserver airflow_scheduler
# Mở http://localhost:8080 → trigger DAG "ecommerce_data_pipeline"
```

**Cách B — chạy thủ công một lệnh**

```bash
docker compose --profile manual run --rm data_app        # chạy scripts/main.py
```

Kết quả: các schema `bronze`, `silver`, `gold` trong kho trung tâm (`localhost:5434`),
bảng `gold.forecast_q1_2025` và file `output/forecast_q1_2025.xlsx`.

| Service | Cổng |
|---|---|
| PostgreSQL chi nhánh HCM | `localhost:5433` |
| PostgreSQL kho trung tâm | `localhost:5434` |
| Airflow Web UI | `localhost:8080` |

## Dashboard Power BI

Dashboard chính là **`Dashboard.pbix`** ở thư mục gốc (bản text PBIP: `dashboard/Dashboard.pbip`), gồm 7 trang:

1. Executive Overview
2. Customer Behavior & Retention
3. Segmentation & Scoring
4. Marketing & Channel
5. Operations & Partners
6. Forecast Q1-2025
7. KPI Dictionary

Có 2 cách mở dashboard:

**Cách 1 — file `Dashboard.pbix` ở thư mục gốc (đã kèm dữ liệu, mở là xem được ngay)**

File `.pbix` gốc (~500 MB vì chứa dữ liệu import) được lưu bằng **Git LFS**. Cần cài
[Git LFS](https://git-lfs.com) trước khi clone, nếu không bạn chỉ nhận được một file con trỏ nhỏ:

```bash
git lfs install
git clone https://github.com/Nam-phuong624/E-Commerce-Data-Pipeline-End-to-End.git
# Nếu đã clone trước khi cài Git LFS:
git lfs pull
```

**Cách 2 — file `dashboard/Dashboard.pbip` (bản text, không kèm dữ liệu)**

1. Chạy pipeline để có dữ liệu trong kho trung tâm (`localhost:5434`, database `postgres`).
2. Mở `dashboard/Dashboard.pbip` bằng Power BI Desktop (bật *File → Options → Preview features →
   Power BI Project (.pbip) save option* nếu bản Power BI cũ).
3. Nhập thông tin đăng nhập PostgreSQL khi được hỏi → **Refresh**.

> Khi sửa dashboard, hãy lưu cả `.pbix` và `.pbip` (*File → Save as*) để hai bản luôn khớp nhau.

## Bảo mật

- Mọi mật khẩu (PostgreSQL, Airflow admin, Gmail App Password cho SMTP) nằm trong `.env`,
  file này đã được `.gitignore` — **không bao giờ commit `.env`**.
- `scripts/config.py` là nơi duy nhất ghép chuỗi kết nối DB từ biến môi trường.

## Tài liệu thêm

- [docs/PROJECT_SUMMARY.md](docs/PROJECT_SUMMARY.md) — luồng dữ liệu chi tiết, các fact table, DAG
- [docs/forecast_q1_2025_blueprint.md](docs/forecast_q1_2025_blueprint.md) — thiết kế mô hình dự báo
