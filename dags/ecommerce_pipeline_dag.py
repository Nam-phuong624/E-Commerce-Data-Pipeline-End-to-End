"""
dags/ecommerce_pipeline_dag.py
══════════════════════════════════════════════════════════════════
Airflow DAG — E-Commerce Data Pipeline
- Retry 2 lần khi task thất bại, delay 5 phút giữa mỗi lần
- Gửi email khi task thất bại SAU KHI đã hết retry
- Gửi email tổng kết khi TOÀN BỘ pipeline hoàn thành thành công

── Cấu hình SMTP (2 cách) ──────────────────────────────────────
Cách 1 — Biến môi trường trong file .env (docker-compose tự nạp):
  AIRFLOW__SMTP__SMTP_HOST=smtp.gmail.com
  AIRFLOW__SMTP__SMTP_PORT=587
  AIRFLOW__SMTP__SMTP_USER=your_email@gmail.com
  AIRFLOW__SMTP__SMTP_PASSWORD=your_app_password
  AIRFLOW__SMTP__SMTP_MAIL_FROM=your_email@gmail.com
  AIRFLOW__SMTP__SMTP_SSL=False
  AIRFLOW__SMTP__SMTP_STARTTLS=True
  PIPELINE_ALERT_EMAIL=recipient@gmail.com

Cách 2 — Airflow UI: Admin → Connections → smtp_default
  Conn Type : Email / SMTP
  Host      : smtp.gmail.com
  Port      : 587
  Login     : your_email@gmail.com
  Password  : Google App Password (không phải mật khẩu thường)

── Cấu hình PostgreSQL Connection ──────────────────────────────
  Conn Id  : postgres_central
  Host     : db_central
  Port     : 5432
  Schema   : postgres
  Login    : ${POSTGRES_USER}   |   Password : ${POSTGRES_PASSWORD}  (xem .env)
══════════════════════════════════════════════════════════════════
"""

from __future__ import annotations

import os
import sys
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.utils.dates import days_ago
from airflow.utils.email import send_email

# ──────────────────────────────────────────────────────────────
# ĐƯỜNG DẪN GỐC PROJECT
# ──────────────────────────────────────────────────────────────
PROJECT_ROOT = Path(os.getenv("PROJECT_ROOT", "/app"))
SCRIPTS_DIR  = PROJECT_ROOT / "scripts"
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(SCRIPTS_DIR))

from config import SOURCE_DB_URL, DEST_DB_URL  # noqa: E402

# ──────────────────────────────────────────────────────────────
# EMAIL NHẬN THÔNG BÁO — đổi tại đây hoặc qua env
# ──────────────────────────────────────────────────────────────
ALERT_EMAILS = [
    os.getenv("PIPELINE_ALERT_EMAIL", "your_email@gmail.com"),
]


# ══════════════════════════════════════════════════════════════
# EMAIL CALLBACKS
# ══════════════════════════════════════════════════════════════

def on_task_failure(context: dict) -> None:
    """
    Gọi sau khi task thất bại VÀ ĐÃ HẾT retry (retry = 2).
    Gửi email báo lỗi chi tiết kèm link log.
    """
    ti         = context["task_instance"]
    dag_id     = context["dag"].dag_id
    task_id    = ti.task_id
    run_id     = context["run_id"]
    exec_date  = context["execution_date"].strftime("%Y-%m-%d %H:%M:%S UTC")
    exception  = str(context.get("exception", "Không rõ nguyên nhân"))
    log_url    = ti.log_url
    tried      = ti.try_number - 1   # số lần đã thử thực tế

    subject = f"❌ [Airflow] THẤT BẠI sau {tried} lần thử — {dag_id} / {task_id}"
    html = f"""
    <html><body style="font-family:Arial,sans-serif;color:#333;max-width:640px;margin:auto;">
      <h2 style="color:#c0392b;border-bottom:2px solid #c0392b;padding-bottom:8px;">
        ❌ Pipeline Task Thất Bại
      </h2>

      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
        <tr style="background:#fdf2f2;">
          <td style="padding:9px 12px;border:1px solid #e0c0c0;font-weight:bold;width:130px;">DAG</td>
          <td style="padding:9px 12px;border:1px solid #e0c0c0;">{dag_id}</td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Task</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{task_id}</td>
        </tr>
        <tr style="background:#fafafa;">
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Run ID</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{run_id}</td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Thời gian</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{exec_date}</td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Số lần thử</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{tried} / 3 (đã hết retry)</td>
        </tr>
        <tr style="background:#fdf2f2;">
          <td style="padding:9px 12px;border:1px solid #e0c0c0;font-weight:bold;vertical-align:top;">Lỗi</td>
          <td style="padding:9px 12px;border:1px solid #e0c0c0;color:#c0392b;">
            <pre style="margin:0;white-space:pre-wrap;font-size:13px;">{exception}</pre>
          </td>
        </tr>
      </table>

      <p>
        <a href="{log_url}"
           style="background:#e74c3c;color:white;padding:9px 20px;text-decoration:none;
                  border-radius:5px;font-weight:bold;display:inline-block;">
          📋 Xem Log Chi Tiết
        </a>
      </p>

      <p style="margin-top:20px;padding:12px;background:#fff8e1;border-left:4px solid #f39c12;
                border-radius:3px;font-size:13px;">
        ⚠️ Pipeline đã dừng tại task <strong>{task_id}</strong>.
        Các task phía sau sẽ ở trạng thái <em>upstream_failed</em>.
        Vui lòng kiểm tra log và re-run từ task bị lỗi.
      </p>

      <hr style="margin-top:24px;border:none;border-top:1px solid #eee;">
      <p style="font-size:11px;color:#aaa;">
        Email tự động từ Apache Airflow — E-Commerce Data Pipeline
      </p>
    </body></html>
    """
    send_email(to=ALERT_EMAILS, subject=subject, html_content=html)


def on_retry(context: dict) -> None:
    """
    Gọi MỖI LẦN task retry (trước khi hết retry).
    Gửi email cảnh báo ngắn gọn.
    """
    ti         = context["task_instance"]
    dag_id     = context["dag"].dag_id
    task_id    = ti.task_id
    try_number = ti.try_number          # lần retry hiện tại (1-based)
    max_tries  = ti.max_tries + 1       # tổng số lần cho phép
    exec_date  = context["execution_date"].strftime("%Y-%m-%d %H:%M:%S UTC")
    exception  = str(context.get("exception", "Không rõ"))

    subject = f"⚠️ [Airflow] Retry {try_number}/{max_tries} — {dag_id} / {task_id}"
    html = f"""
    <html><body style="font-family:Arial,sans-serif;color:#333;max-width:640px;margin:auto;">
      <h2 style="color:#e67e22;border-bottom:2px solid #e67e22;padding-bottom:8px;">
        ⚠️ Task đang được thử lại ({try_number}/{max_tries})
      </h2>

      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
        <tr style="background:#fffbf0;">
          <td style="padding:9px 12px;border:1px solid #f0d9a0;font-weight:bold;width:130px;">DAG / Task</td>
          <td style="padding:9px 12px;border:1px solid #f0d9a0;">{dag_id} / <strong>{task_id}</strong></td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Thời gian</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{exec_date}</td>
        </tr>
        <tr style="background:#fffbf0;">
          <td style="padding:9px 12px;border:1px solid #f0d9a0;font-weight:bold;vertical-align:top;">Lỗi</td>
          <td style="padding:9px 12px;border:1px solid #f0d9a0;">
            <pre style="margin:0;white-space:pre-wrap;font-size:13px;">{exception}</pre>
          </td>
        </tr>
      </table>

      <p style="padding:12px;background:#e8f5e9;border-left:4px solid #27ae60;
                border-radius:3px;font-size:13px;">
        🔄 Pipeline sẽ tự động thử lại sau <strong>5 phút</strong>.
        {"Đây là lần thử cuối cùng." if try_number == max_tries - 1 else f"Còn {max_tries - try_number} lần thử nữa."}
      </p>

      <hr style="margin-top:24px;border:none;border-top:1px solid #eee;">
      <p style="font-size:11px;color:#aaa;">
        Email tự động từ Apache Airflow — E-Commerce Data Pipeline
      </p>
    </body></html>
    """
    send_email(to=ALERT_EMAILS, subject=subject, html_content=html)


def notify_pipeline_success(context: dict) -> None:
    """
    Gọi khi task CUỐI CÙNG (train_forecast) thành công
    = toàn bộ pipeline hoàn thành.
    Gửi email tổng kết với thời gian và trạng thái từng task.
    """
    dag_run   = context["dag_run"]
    dag_id    = context["dag"].dag_id
    run_id    = dag_run.run_id                              # FIX: lấy từ dag_run
    exec_date = context["execution_date"].strftime("%Y-%m-%d %H:%M:%S UTC")
    end_time  = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Lấy danh sách task instances trong run này
    try:
        task_instances = dag_run.get_task_instances()
    except Exception:
        task_instances = []
    total_duration = 0
    rows = ""
    _EPOCH = datetime.min.replace(tzinfo=timezone.utc)  # FIX: timezone-aware sentinel
    now    = datetime.now(tz=timezone.utc)
    current_task_id = context["task_instance"].task_id  # task đang chạy callback
    for ti in sorted(task_instances, key=lambda x: x.start_date or _EPOCH):
        state_icon = {"success": "✅", "failed": "❌", "skipped": "⏭️",
                      "upstream_failed": "🔴"}.get(ti.state, "❓")
        duration_str = "—"
        # Task hiện tại chưa có end_date trong DB khi callback chạy → dùng now
        end_date_ti = ti.end_date or (now if ti.task_id == current_task_id else None)
        if ti.start_date and end_date_ti:
            secs = int((end_date_ti - ti.start_date).total_seconds())
            total_duration += secs
            m, s = divmod(secs, 60)
            duration_str = f"{m}m {s}s"
        bg = "#f0fff4" if ti.state == "success" else "#fff"
        rows += f"""
        <tr style="background:{bg};">
          <td style="padding:7px 12px;border:1px solid #ddd;">{state_icon} {ti.task_id}</td>
          <td style="padding:7px 12px;border:1px solid #ddd;text-align:center;">{ti.state}</td>
          <td style="padding:7px 12px;border:1px solid #ddd;text-align:right;font-family:monospace;">
            {duration_str}
          </td>
        </tr>"""

    total_m, total_s = divmod(total_duration, 60)
    total_h, total_m = divmod(total_m, 60)
    total_str = f"{total_h}h {total_m}m {total_s}s" if total_h else f"{total_m}m {total_s}s"

    subject = f"✅ [Airflow] Pipeline HOÀN THÀNH — {dag_id}"
    html = f"""
    <html><body style="font-family:Arial,sans-serif;color:#333;max-width:640px;margin:auto;">
      <h2 style="color:#27ae60;border-bottom:2px solid #27ae60;padding-bottom:8px;">
        ✅ E-Commerce Data Pipeline Hoàn Thành
      </h2>

      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
        <tr style="background:#f0fff4;">
          <td style="padding:9px 12px;border:1px solid #b0ddb0;font-weight:bold;width:130px;">DAG</td>
          <td style="padding:9px 12px;border:1px solid #b0ddb0;">{dag_id}</td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Run ID</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{run_id}</td>
        </tr>
        <tr style="background:#fafafa;">
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Bắt đầu</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{exec_date}</td>
        </tr>
        <tr>
          <td style="padding:9px 12px;border:1px solid #ddd;font-weight:bold;">Kết thúc</td>
          <td style="padding:9px 12px;border:1px solid #ddd;">{end_time}</td>
        </tr>
        <tr style="background:#f0fff4;">
          <td style="padding:9px 12px;border:1px solid #b0ddb0;font-weight:bold;">Tổng thời gian</td>
          <td style="padding:9px 12px;border:1px solid #b0ddb0;font-weight:bold;color:#27ae60;">
            ⏱ {total_str}
          </td>
        </tr>
      </table>

      <h3 style="color:#2c3e50;margin-bottom:8px;">Chi tiết từng task</h3>
      <table style="width:100%;border-collapse:collapse;margin-bottom:20px;">
        <thead>
          <tr style="background:#2c3e50;color:white;">
            <th style="padding:9px 12px;text-align:left;">Task</th>
            <th style="padding:9px 12px;text-align:center;">Trạng thái</th>
            <th style="padding:9px 12px;text-align:right;">Thời gian chạy</th>
          </tr>
        </thead>
        <tbody>{rows}</tbody>
      </table>

      <p style="padding:14px;background:#e8f5e9;border-left:4px solid #27ae60;
                border-radius:3px;font-size:14px;">
        🎉 Dữ liệu đã sẵn sàng tại: <strong>gold.forecast_q1_2025</strong>
      </p>

      <hr style="margin-top:24px;border:none;border-top:1px solid #eee;">
      <p style="font-size:11px;color:#aaa;">
        Email tự động từ Apache Airflow — E-Commerce Data Pipeline
      </p>
    </body></html>
    """
    send_email(to=ALERT_EMAILS, subject=subject, html_content=html)


# ══════════════════════════════════════════════════════════════
# DEFAULT ARGS — áp dụng cho TẤT CẢ task
# ══════════════════════════════════════════════════════════════
DEFAULT_ARGS = {
    "owner"                    : "data_team",
    "depends_on_past"          : False,
    "email"                    : ALERT_EMAILS,
    "email_on_failure"         : False,   # tắt email mặc định, dùng callback riêng
    "email_on_retry"           : False,
    "retries"                  : 2,       # retry tối đa 2 lần
    "retry_delay"              : timedelta(minutes=5),
    "retry_exponential_backoff": False,
    "execution_timeout"        : timedelta(hours=2),
    "on_failure_callback"      : on_task_failure,   # sau khi hết retry
    "on_retry_callback"        : on_retry,          # mỗi lần retry
}


# ──────────────────────────────────────────────────────────────
# HELPER: CHẠY FILE SQL
# ──────────────────────────────────────────────────────────────
def _run_sql_file(sql_path: str) -> None:
    from sqlalchemy import create_engine, text
    # SQLAlchemy 2.x: dùng begin() thay vì connect() + commit() thủ công
    engine = create_engine(DEST_DB_URL, pool_pre_ping=True)
    sql    = Path(sql_path).read_text(encoding="utf-8")
    with engine.begin() as conn:          # begin() tự commit khi thoát block
        conn.execute(text(sql))
    print(f"✅ SQL executed: {sql_path}")


# ══════════════════════════════════════════════════════════════
# TASK FUNCTIONS
# ══════════════════════════════════════════════════════════════

def task_generate_shared_customers(**ctx):
    import pandas as pd
    from shared_customers import generate_customer_pool
    out_dir = PROJECT_ROOT / "src_data" / "shared"
    out_dir.mkdir(parents=True, exist_ok=True)
    customers = pd.DataFrame(generate_customer_pool(n_total_customers=500_000))
    customers.to_csv(out_dir / "shared_customers.csv", index=False)
    print(f"✅ Sinh {len(customers)} khách hàng")


def task_infrastructure_setup(**ctx):
    from sqlalchemy import create_engine, text
    engine_hcm     = create_engine(SOURCE_DB_URL, pool_pre_ping=True)
    engine_central = create_engine(DEST_DB_URL,   pool_pre_ping=True)
    try:
        from connect import setup_project_database
        setup_project_database()
    except ImportError:
        print("⚠️  connect.py không tìm thấy, bỏ qua")
    for sql_file, engine, label in [
        (SCRIPTS_DIR / "create_tables_hcm.sql",    engine_hcm,     "HCM tables"),
        (SCRIPTS_DIR / "create_tables_source.sql", engine_central, "Central tables"),
    ]:
        if sql_file.exists():
            # SQLAlchemy 2.x: engine.begin() tự commit khi thoát block
            with engine.begin() as conn:
                conn.execute(text(sql_file.read_text(encoding="utf-8")))
            print(f"✅ {label}")
        else:
            print(f"⚠️  Không tìm thấy {sql_file}")


def task_generate_hcm(**ctx):
    from generate_hcm_data import generate_and_import_data_v2
    generate_and_import_data_v2()


def task_generate_hanoi(**ctx):
    from generate_hn_data import generate_hanoi_branch_data_final
    generate_hanoi_branch_data_final()


def task_generate_danang(**ctx):
    from generate_dn_data import generate_danang_branch_data_final
    generate_danang_branch_data_final()


def task_merge_branches(**ctx):
    from merge_table import prepare_dest_db, pure_ingest_and_merge
    prepare_dest_db()
    pure_ingest_and_merge()


def task_build_silver(**ctx):
    _run_sql_file(str(SCRIPTS_DIR / "silver.sql"))


def task_build_gold(**ctx):
    _run_sql_file(str(SCRIPTS_DIR / "gold.sql"))


def task_build_forecast_features(**ctx):
    _run_sql_file(str(SCRIPTS_DIR / "gold_forecast_features.sql"))


def task_train_forecast(**ctx):
    script = str(SCRIPTS_DIR / "train_forecast.py")
    result = subprocess.run(
        [sys.executable, script],
        capture_output=True,   # ← đổi từ False → True
        text=True,
        cwd=str(PROJECT_ROOT)
    )
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print("STDERR:\n", result.stderr)
    if result.returncode != 0:
        raise RuntimeError(
            f"train_forecast.py thất bại (exit {result.returncode})\n"
            f"STDERR: {result.stderr[-3000:]}"  # in 3000 ký tự cuối của stderr
        )
    print("✅ Forecast model trained, gold.forecast_q1_2025 ready")


# ══════════════════════════════════════════════════════════════
# DAG DEFINITION
# ══════════════════════════════════════════════════════════════
with DAG(
    dag_id="ecommerce_data_pipeline",
    description="Full E-Commerce Data Pipeline: raw → bronze → silver → gold → forecast",
    default_args=DEFAULT_ARGS,
    start_date=days_ago(1),
    schedule_interval=None,
    catchup=False,
    max_active_runs=1,
    tags=["ecommerce", "pipeline", "etl", "forecast"],
) as dag:

    t_shared_customers = PythonOperator(
        task_id="generate_shared_customers",
        python_callable=task_generate_shared_customers,
        execution_timeout=timedelta(minutes=30),
    )

    t_infrastructure = PythonOperator(
        task_id="infrastructure_setup",
        python_callable=task_infrastructure_setup,
        execution_timeout=timedelta(minutes=10),
    )

    t_hcm = PythonOperator(
        task_id="generate_hcm_data",
        python_callable=task_generate_hcm,
        execution_timeout=timedelta(hours=1),
    )

    t_hanoi = PythonOperator(
        task_id="generate_hanoi_data",
        python_callable=task_generate_hanoi,
        execution_timeout=timedelta(hours=1),
    )

    t_danang = PythonOperator(
        task_id="generate_danang_data",
        python_callable=task_generate_danang,
        execution_timeout=timedelta(hours=1),
    )

    t_merge = PythonOperator(
        task_id="merge_branches",
        python_callable=task_merge_branches,
        execution_timeout=timedelta(hours=1),
    )

    t_silver = PythonOperator(
        task_id="build_silver_layer",
        python_callable=task_build_silver,
        execution_timeout=timedelta(hours=2),
    )

    t_gold = PythonOperator(
        task_id="build_gold_layer",
        python_callable=task_build_gold,
        execution_timeout=timedelta(hours=2),
    )

    t_forecast_features = PythonOperator(
        task_id="build_forecast_features",
        python_callable=task_build_forecast_features,
        execution_timeout=timedelta(hours=2),
    )

    # Task cuối — thêm on_success_callback để gửi email tổng kết
    t_train = PythonOperator(
        task_id="train_forecast_model",
        python_callable=task_train_forecast,
        execution_timeout=timedelta(hours=3),
        on_success_callback=notify_pipeline_success,   # ← email khi pipeline xong
    )

    # ══════════════════════════════════════════════════════════
    # DEPENDENCY GRAPH
    #
    #  generate_shared_customers
    #            │
    #   infrastructure_setup
    #            │
    #   ┌────────┼────────┐
    #   ▼        ▼        ▼
    #  hcm     hanoi   danang   (song song)
    #   └────────┴────────┘
    #            │
    #       merge_branches
    #            │
    #      build_silver_layer
    #            │
    #       build_gold_layer
    #            │
    #    build_forecast_features
    #            │
    #     train_forecast_model
    #            │
    #      📧 email tổng kết (on_success_callback)
    #
    # Nếu bất kỳ task nào fail sau 2 retry:
    #      📧 email báo lỗi (on_failure_callback)
    # Mỗi lần retry:
    #      📧 email cảnh báo (on_retry_callback)
    # ══════════════════════════════════════════════════════════

    t_shared_customers >> t_infrastructure
    t_infrastructure   >> [t_hcm, t_hanoi, t_danang]
    [t_hcm, t_hanoi, t_danang] >> t_merge
    t_merge >> t_silver >> t_gold >> t_forecast_features >> t_train
