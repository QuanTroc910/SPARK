import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

import pandas as pd

from .config import ColumnDType, ColumnNoiseConfig, NoiseType

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^0\d{9}$")
INTEGER_RE = re.compile(r"^[+-]?\d+$")

#HAM PHU
def _is_missing(text: str, cfg: ColumnNoiseConfig) -> bool:
    """Kiểm tra 1 chuỗi (đã ép về str) có phải là giá trị 'thiếu' hay không.
    null,n/a ..... cac cai thuoc missing_palceholdes deu coi la trong
    """
    normalized = text.strip().lower()
    return normalized in [p.lower() for p in cfg.missing_placeholders]

#HAM 1 : Loại noise 1: MISSING VALUE
def detect_missing_value(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    """
    Trả về Series bool cùng index với series đầu vào: True = ô đó bị thiếu.
    """
    return series.astype(str).apply(lambda v: _is_missing(v, cfg))

#HAM PHU 2.1
def _is_valid_format(value: str, cfg: ColumnNoiseConfig) -> bool:
    """Kiểm tra 1 giá trị có ĐÚNG định dạng kỳ vọng theo cfg.dtype hay không.

    Trả về True nghĩa là hợp lệ (không phải format noise); ô đang thiếu cũng
    được coi là "hợp lệ" ở đây vì nó đã được xử lý riêng bởi detect_missing_value.
    """
    text = str(value).strip()
    if _is_missing(text, cfg):
        return True

    if cfg.dtype == ColumnDType.INTEGER:
        return bool(INTEGER_RE.match(text))
    if cfg.dtype == ColumnDType.FLOAT:
        try:
            float(text)
            return True
        except ValueError:
            return False
    if cfg.dtype == ColumnDType.EMAIL:
        return bool(EMAIL_RE.match(text))
    if cfg.dtype == ColumnDType.PHONE:
        return bool(PHONE_RE.match(text))
    if cfg.dtype == ColumnDType.DATE:
        fmt = cfg.date_format or "%Y-%m-%d"
        try:
            # strptime tự validate luôn cả ngày/tháng vô lý (vd ngày 45, tháng 13)
            datetime.strptime(text, fmt)
            return True
        except ValueError:
            return False
    if cfg.dtype == ColumnDType.CATEGORY:
        if not cfg.valid_categories:
            return True
        return text in cfg.valid_categories
    return True  # TEXT: không ràng buộc định dạng


# HAM 2 : Loại noise 2: FORMAT / TYPE NOISE (sai định dạng, sai kiểu dữ liệu).
def detect_format_noise(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    return ~series.astype(str).apply(lambda v: _is_valid_format(v, cfg))



#HAM PHU 3.1
def _to_numeric_or_nan(value: str) -> float:
    """Cố ép 1 chuỗi về số thực; không ép được thì trả về NaN.

    Dùng cho các detector cần tính toán trên số (out_of_range, outlier) --
    những ô không parse được số coi như bỏ qua ở đây (đã có format_noise
    lo phần báo lỗi định dạng riêng).
    """
    try:
        return float(str(value).strip())
    except ValueError:
        return float("nan")

# HAM 3 : Loại noise 3: OUT OF RANGE -  so với min_value/max_value đã khai báo
def detect_out_of_range(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    if cfg.min_value is None and cfg.max_value is None:
        return pd.Series(False, index=series.index)

    numeric = series.astype(str).apply(_to_numeric_or_nan)
    lower_bound = cfg.min_value if cfg.min_value is not None else float("-inf")
    upper_bound = cfg.max_value if cfg.max_value is not None else float("inf")
    # numeric.notna(): chỉ tính out_of_range cho các ô ĐÃ parse được thành số.
    return numeric.notna() & ((numeric < lower_bound) | (numeric > upper_bound))


# HAM PHU 4.1 : Z-score + IQR
def outlier_bounds(valid_numeric: pd.Series, method: str, threshold: float) -> Optional[tuple[float, float]]:
    """Biên [dưới, trên] của vùng "bình thường" theo 1 phương pháp, tính từ các giá trị số hợp lệ của cột.
    Trả None nếu phương pháp suy biến (z-score mà mọi giá trị giống hệt nhau -> độ lệch chuẩn 0, không có biên có nghĩa).
    Dùng CHUNG cho detect_outlier() và cho bước "kéo về biên" (attribute_handling._resolve_cap_bounds) để 2 nơi luôn ra cùng
    1 công thức -- cap đúng ngay tại biên đã dùng để báo lỗi."""
    if method == "zscore":
        mean = valid_numeric.mean()
        std = valid_numeric.std()
        if std == 0:
            return None
        return mean - threshold * std, mean + threshold * std
        # ô nào cách trung binh 3 độ lệch chuân thì gán cò
    # mặc định dùng "iqr"
    q1 = valid_numeric.quantile(0.25)
    q3 = valid_numeric.quantile(0.75)
    iqr = q3 - q1
    return q1 - threshold * iqr, q3 + threshold * iqr

#HAM PHU 4.2  : xem co suy bien hay khong
def iqr_degenerate_info(series: pd.Series) -> Optional[dict]:
    """
    Kiêm tra hàm có suy biến không, Q1 và Q3 có bàng nhau khong
    """
    numeric = series.astype(str).apply(_to_numeric_or_nan).dropna()
    if len(numeric) < 4:
        return None
    q1 = numeric.quantile(0.25)
    q3 = numeric.quantile(0.75)
    if q3 != q1:
        return None
    return {"value": float(q1), "share": float((numeric == q1).mean()), "valid_count": int(len(numeric))}

# HAM 4
def detect_outlier(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    """Loại noise 4: OUTLIER (giá trị đúng định dạng, trong khoảng hợp lệ,
    nhưng lệch bất thường so với PHÂN BỐ chung của cả cột).

    Hỗ trợ 2 phương pháp (xem outlier_bounds()):
      - "iqr": outlier nếu nằm ngoài [Q1 - k*IQR, Q3 + k*IQR], k = ngưỡng
               (thường dùng k = 1.5). Ưu điểm: không giả định phân phối chuẩn.
      - "zscore": outlier nếu |giá trị - mean| > k * độ lệch chuẩn (k thường = 3).
               Chỉ chính xác khi dữ liệu gần với phân phối chuẩn.
    Cột có thể kiểm NHIỀU phương pháp cùng lúc (cfg.get_outlier_rules()): ô bị gắn cờ nếu bất thường theo BẤT KỲ phương pháp nào.
    """
    numeric = series.astype(str).apply(_to_numeric_or_nan)
    valid_numeric = numeric.dropna()

    # Cần đủ số lượng điểm dữ liệu mới tính median/std đáng tin cậy.
    if len(valid_numeric) < 4:
        return pd.Series(False, index=series.index)

    flagged = pd.Series(False, index=series.index)
    for method, threshold in cfg.get_outlier_rules():
        bounds = outlier_bounds(valid_numeric, method, threshold)
        if bounds is None:  # phương pháp suy biến (z-score, mọi giá trị giống hệt nhau) -> không có outlier theo phương pháp này
            continue
        lower_bound, upper_bound = bounds
        flagged |= numeric.notna() & ((numeric < lower_bound) | (numeric > upper_bound))
    return flagged



# HAM 5  : INCONSISTENT CATEGORY (cùng 1 ý nghĩa nhưng viết khác  nhau, vd "Nam"/"nam"/"NAM "/"Sale" thay vì "Sales"
def detect_inconsistent_category(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    """
    Cần cfg.valid_categories = danh sách giá trị "chuẩn" (canonical). Với mỗi
    ô không khớp CHÍNH XÁC 1 giá trị chuẩn nào, ta thử:
      1) So khớp sau khi chuẩn hoá (strip + lowercase) -- bắt lỗi khác hoa/thường
         hoặc khoảng trắng thừa.
      2) Nếu vẫn không khớp, dùng SequenceMatcher (độ giống nhau chuỗi, 0..1)
         để bắt lỗi chính tả nhỏ (vd thiếu/thừa vài ký tự) so với 1 giá trị chuẩn.
    Nếu ô đó không giống bất kỳ giá trị chuẩn nào (kể cả sau chuẩn hoá/fuzzy),
    hàm này COI NHƯ KHÔNG PHẢI inconsistent_category (có thể là noise loại khác,
    hoặc dữ liệu thật sự không hợp lệ -- không thuộc phạm vi hàm này).
    """
    if not cfg.valid_categories:
        return pd.Series(False, index=series.index)

    canonical_exact = set(cfg.valid_categories)
    canonical_normalized = [c.strip().lower() for c in cfg.valid_categories]

    def is_inconsistent(value) -> bool:
        text = str(value).strip()
        if _is_missing(text, cfg):
            return False # việc cua miss_value

        if text in canonical_exact:
            return False  # khớp chính xác -> không có vấn đề gì

        normalized = text.lower()
        for canon_norm in canonical_normalized:
            if normalized == canon_norm:
                return True  # chỉ khác hoa/thường hoặc khoảng trắng
            similarity = SequenceMatcher(None, normalized, canon_norm).ratio() # ham do giong chuoi
            if similarity >= cfg.category_similarity_threshold:
                return True  # đủ giống -> nghi là lỗi chính tả của giá trị chuẩn này
        return False

    return series.astype(str).apply(is_inconsistent)

# HÀM 6 : WHITESPACE / SPECIAL CHARACTER NOISE
def detect_whitespace_noise(series: pd.Series, cfg: ColumnNoiseConfig) -> pd.Series:
    """
    Bắt các trường hợp:
      - Có khoảng trắng thừa ở đầu/cuối chuỗi (vd "  Ten Nguoi").
      - Có ký tự tab/xuống dòng lẫn trong giá trị.
      - Có 2 khoảng trắng liên tiếp trở lên ở giữa chuỗi.
      - (tuỳ chọn) Có ký tự nằm trong cfg.disallowed_chars_pattern, vd "###".
    """
    disallowed_pattern = (
        re.compile(cfg.disallowed_chars_pattern) if cfg.disallowed_chars_pattern else None
    )

    def has_issue(value) -> bool:
        text = str(value)
        stripped = text.strip()
        if _is_missing(stripped, cfg):
            return False
        if text != stripped:
            return True  # thừa khoảng trắng đầu/cuối
        if re.search(r"[\t\n\r]", text):
            return True  # có tab/xuống dòng
        if re.search(r" {2,}", text):
            return True  # có 2+ khoảng trắng liên tiếp ở giữa
        if disallowed_pattern and disallowed_pattern.search(text):
            return True  # có ký tự đặc biệt không cho phép
        return False

    return series.astype(str).apply(has_issue)

# HAM 7 : DUPLICATE ROW -- khác các hàm trên vì kiểm tra CẢ DÒNG (hoặc 1 nhóm cột) thay vì 1 cột đơn lẻ, nên nhận vào cả DataFrame.
def detect_duplicate_rows(df: pd.DataFrame, subset_columns: list[str] | None = None) -> pd.Series:
    """
    keep=False: đánh dấu True cho TẤT CẢ các dòng nằm trong 1 nhóm trùng nhau
    (kể cả dòng xuất hiện đầu tiên), để người dùng nhìn thấy đủ các bản sao
    và tự quyết định giữ lại dòng nào.
    """
    return df.duplicated(subset=subset_columns, keep=False)


# Registry: map noise_type -> hàm detect tương ứng.
# Lưu ý: DUPLICATE_ROW không nằm ở đây vì nó thao tác trên cả DataFrame,
# không theo khuôn signature (series, cfg) như các loại còn lại -- nó được
# xử lý riêng trong pipeline.detect_noise().
DETECTORS = {
    NoiseType.MISSING_VALUE: detect_missing_value,
    NoiseType.FORMAT_NOISE: detect_format_noise,
    NoiseType.OUT_OF_RANGE: detect_out_of_range,
    NoiseType.OUTLIER: detect_outlier,
    NoiseType.INCONSISTENT_CATEGORY: detect_inconsistent_category,
    NoiseType.WHITESPACE_NOISE: detect_whitespace_noise,
}
