import os
import subprocess
import sys
import time
from sqlalchemy import text

from config import PROJECT_ROOT, SCRIPTS_DIR

# Import các hàm sinh dữ liệu chi nhánh
from generate_hcm_data import generate_and_import_data_v2
from generate_hn_data import generate_hanoi_branch_data_final
from generate_dn_data import generate_danang_branch_data_final

# Import các hàm hạ tầng và gộp dữ liệu
from merge_table import (
    prepare_dest_db,
    pure_ingest_and_merge,
    engine_hcm,
    engine_central,
)
from connect import setup_project_database

# =========================
# UTILS: HÀM THỰC THI SQL
# =========================
def run_script(script_name):
    """Chạy một script Python trong scripts/ như tiến trình con, dừng nếu lỗi."""
    subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name)],
        cwd=str(PROJECT_ROOT),
        check=True,
    )


def execute_sql_file(file_path, engine):
    """Đọc và thực thi file .sql để khởi tạo cấu trúc bảng"""
    if not os.path.exists(file_path):
        print(f"   ⚠️ Cảnh báo: Không tìm thấy file {file_path}")
        return

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            sql_commands = f.read()

        with engine.connect() as conn:
            conn.execute(text(sql_commands))
            conn.commit()
        print(f"   ✅ Đã thực thi cấu trúc từ: {file_path}")
    except Exception as e:
        print(f"   ❌ Lỗi khi chạy file SQL {file_path}: {e}")
        raise

# =========================
# MAIN PIPELINE
# =========================
def main():
    print("🚀 STARTING E-COMMERCE DATA PIPELINE (Full Lifecycle)\n")

    try:
        # --- BƯỚC 0: SINH DỮ LIỆU DÙNG CHUNG (SHARED POOL) ---
        # Đây là bước quan trọng nhất để đảm bảo không trùng ID
        print("🔹 STEP 0.1: Generating Shared Customer Pool")
        run_script("generate_shared_customers.py")
        print("✅ DONE: Shared customer pool created at src_data/shared/\n")

        # --- BƯỚC 0.2: KHỞI TẠO HẠ TẦNG DB ---
        print("🔹 STEP 0.2: Infrastructure Setup")
        setup_project_database()
        time.sleep(5) 
        
        execute_sql_file(SCRIPTS_DIR / "create_tables_hcm.sql", engine_hcm)
        execute_sql_file(SCRIPTS_DIR / "create_tables_source.sql", engine_central)
        print("✅ DONE: Infrastructure is ready\n")

        # --- STEP 1: HỒ CHÍ MINH ---
        print("🔹 STEP 1: Generate Hồ Chí Minh data (PostgreSQL)")
        generate_and_import_data_v2()
        print("✅ DONE: HCM data loaded\n")

        # --- STEP 2: HÀ NỘI ---
        print("🔹 STEP 2: Generate Hà Nội data (CSV)")
        generate_hanoi_branch_data_final()
        print("✅ DONE: Hà Nội (Excluded HCM IDs)\n")

        # --- STEP 3: ĐÀ NẴNG ---
        print("🔹 STEP 3: Generate Đà Nẵng data (CSV)")
        generate_danang_branch_data_final()
        print("✅ DONE: Đà Nẵng (Excluded HCM & HN IDs)\n")

        # --- STEP 4: HỢP NHẤT DỮ LIỆU ---
        print("🔹 STEP 4: Merge all branches into Central DB")
        prepare_dest_db()
        pure_ingest_and_merge() 
        print("✅ DONE: All data merged into Central DW\n")

        # --- STEP 5: TRANSFORM SILVER LAYER ---
        print("🔹 STEP 5: Building Silver Layer (silver.sql)")
        execute_sql_file(SCRIPTS_DIR / "silver.sql", engine_central)
        print("✅ DONE: Silver layer ready\n")

        # --- STEP 6: TRANSFORM GOLD LAYER ---
        print("🔹 STEP 6: Building Gold Layer (gold.sql)")
        execute_sql_file(SCRIPTS_DIR / "gold.sql", engine_central)
        print("✅ DONE: Gold layer ready\n")

        # --- STEP 7: FORECAST FEATURES ---
        print("🔹 STEP 7: Building Forecast Features (gold_forecast_features.sql)")
        execute_sql_file(SCRIPTS_DIR / "gold_forecast_features.sql", engine_central)
        print("✅ DONE: gold.forecast_features ready\n")

        # --- STEP 8: TRAIN & PREDICT Q1/2025 ---
        print("🔹 STEP 8: Training model & predicting Q1/2025 (train_forecast.py)")
        run_script("train_forecast.py")
        print("✅ DONE: gold.forecast_q1_2025 ready\n")

        print("🏁 PIPELINE COMPLETED SUCCESSFULLY!")

    except Exception as e:
        print(f"💥 PIPELINE FAILED: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()