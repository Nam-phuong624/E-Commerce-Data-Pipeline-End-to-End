import random
from faker import Faker

fake = Faker("vi_VN")


def generate_customer_pool(n_total_customers):
    # Chỉ tạo ra một danh sách ID duy nhất cho toàn bộ hệ thống
    unique_ids = [str(fake.uuid4()) for _ in range(n_total_customers)]
    pool = [{"customer_id": u_id} for u_id in unique_ids]
    return pool