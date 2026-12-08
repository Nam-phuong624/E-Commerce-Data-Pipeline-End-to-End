"""
scripts/config.py
──────────────────────────────────────────────────────────────────
Cấu hình tập trung cho toàn bộ pipeline.

Mọi thông tin kết nối / đường dẫn đều đọc từ biến môi trường
(nạp từ file `.env` qua docker-compose). Không hard-code mật khẩu
trong code — xem `.env.example` để biết danh sách biến.
"""

import os
from pathlib import Path

# ── Đường dẫn gốc project ───────────────────────────────────────
# Trong container: /app. Chạy local: thư mục cha của scripts/.
PROJECT_ROOT = Path(os.getenv("PROJECT_ROOT", Path(__file__).resolve().parent.parent))

SCRIPTS_DIR = PROJECT_ROOT / "scripts"
SRC_DATA_DIR = PROJECT_ROOT / "src_data"
SHARED_DIR = SRC_DATA_DIR / "shared"
BRANCH_HN_DIR = SRC_DATA_DIR / "branch_hn"
BRANCH_DN_DIR = SRC_DATA_DIR / "branch_dn"
OUTPUT_DIR = PROJECT_ROOT / "output"

SHARED_CUSTOMERS_FILE = SHARED_DIR / "shared_customers.csv"
MASTER_PRODUCTS_FILE = PROJECT_ROOT / "master_products_reference.csv"

# ── PostgreSQL ──────────────────────────────────────────────────
POSTGRES_USER = os.getenv("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "")


def _pg_url(host: str, port: str, db: str) -> str:
    return f"postgresql+psycopg2://{POSTGRES_USER}:{POSTGRES_PASSWORD}@{host}:{port}/{db}"


# DB chi nhánh HCM (nguồn) và DB trung tâm / Data Warehouse (đích)
SOURCE_DB_URL = os.getenv("SOURCE_DB_URL") or _pg_url(
    os.getenv("HCM_DB_HOST", "db_hcm"), os.getenv("HCM_DB_PORT", "5432"), "branch_hcm"
)
DEST_DB_URL = os.getenv("DEST_DB_URL") or _pg_url(
    os.getenv("CENTRAL_DB_HOST", "db_central"), os.getenv("CENTRAL_DB_PORT", "5432"), "postgres"
)
