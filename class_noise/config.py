from dataclasses import dataclass


@dataclass
# thiết kế 1 lượt phát hiện class noise
class ClassNoiseConfig:
    label_column: str # cột nhãn
    feature_columns: list[str]# danh sách cột quan trọng
    n_estimators: int = 300 # số cây của RF
    cv_folds: int = 5  # dùng để ính sác xuất out of fold
    random_state: int = 42
    min_samples_leaf: int = 5 # Kích thước tối thiểu của lá
    balanced: bool = False
    # true : bù lớp hiếm   : phù hợp khi model cần đoán được lớp hiếm
    #  Failse : Phù hợp khi cần xác suất đáng tin để so với nhãn ghi
