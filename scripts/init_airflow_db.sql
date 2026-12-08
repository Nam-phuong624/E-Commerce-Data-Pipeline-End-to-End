-- Được chạy tự động bởi postgres entrypoint khi lần đầu khởi tạo db_central
-- Tạo database riêng cho Airflow metadata, tránh lẫn với data warehouse
SELECT 'CREATE DATABASE airflow_db'
WHERE NOT EXISTS (
    SELECT FROM pg_database WHERE datname = 'airflow_db'
)\gexec
