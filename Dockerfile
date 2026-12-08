# Sử dụng Python làm base image
FROM python:3.10-slim

# Cài system dependencies cần cho Prophet / cmdstanpy
RUN apt-get update && apt-get install -y \
    gcc g++ make curl \
    && rm -rf /var/lib/apt/lists/*

# Thiết lập thư mục làm việc trong container
WORKDIR /app

# Copy và cài Python dependencies trước (tận dụng Docker layer cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Cài cmdstan binary (Prophet cần binary này để compile model Bayesian)
# install_cmdstan() tải về ~200MB, chỉ chạy 1 lần khi build image
RUN python -c "import cmdstanpy; cmdstanpy.install_cmdstan()"

# Copy toàn bộ code vào container
COPY . .

# Lệnh mặc định khi chạy container
CMD ["python", "scripts/main.py"]