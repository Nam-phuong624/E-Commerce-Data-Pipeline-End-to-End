import pandas as pd
from shared_customers import generate_customer_pool
import os
from config import SHARED_DIR, SHARED_CUSTOMERS_FILE

# Tạo thư mục chứa nếu chưa có
os.makedirs(SHARED_DIR, exist_ok=True)

# GỌI HÀM ĐÚNG: Chỉ truyền 1 tham số n_total_customers
customers_list = generate_customer_pool(n_total_customers=500000)

# Chuyển list thành DataFrame
customers = pd.DataFrame(customers_list)

# Xuất ra file CSV
customers.to_csv(SHARED_CUSTOMERS_FILE, index=False)
print(f"✅ Đã sinh {len(customers)} khách hàng dùng chung tại {SHARED_CUSTOMERS_FILE}")