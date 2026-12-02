"""Backend Flask -- lớp "cầu nối" giữa frontend và code logic attribute_noise/.

File này KHÔNG chứa logic detect noise gì cả -- nó chỉ làm 3 việc:
  1. Nhận request (file upload, JSON config) từ frontend qua HTTP.
  2. Gọi đúng hàm trong attribute_noise/ (code lõi đã viết từ trước).
  3. Đóng gói kết quả thành JSON, trả ngược lại cho frontend.

Chạy thử: python3 app.py -> server chạy ở http://localhost:5000
"""

import csv
import io
import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import replace
from functools import wraps
from io import StringIO
from pathlib import Path
from typing import Optional

import pandas as pd
from flask import Flask, Response, jsonify, request, session
from flask_cors import CORS

from accounts.db import init_db
from accounts.service import AccountError, authenticate, change_password, get_user, register
from attribute_noise.attribute_handling import (
    DuplicateKeep,
    HandlingAction,
    HandlingChoice,
    _resolve_cap_bounds,
    apply_handling,
    get_available_actions,
)
from attribute_noise.config import (
    ColumnDType,
    ColumnNoiseConfig,
    CrossFieldRuleConfig,
    NoiseType,
    RuleType,
)
from attribute_noise.cross_field_rules import analyze_functional_dependency, describe_rule
from attribute_noise.expression_rules import ExpressionError, column_value_counts, evaluate_conditional, evaluate_expression
from attribute_noise.detectors import INTEGER_RE, detect_outlier, iqr_degenerate_info
from attribute_noise.pipeline import (
    detect_noise,
    guess_column_dtype,
    guess_date_format,
    load_data,
)
from attribute_noise.quick_tools import (
    QuickToolError,
    auto_column_types,
    blank_column_summary,
    blank_rows_for_column,
    find_format_errors,
    quick_handle_blanks,
    quick_remove_duplicates,
    preview_blank_changes,
    preview_duplicate_rows,
    preview_format_errors,
    format_error_cells,
    preview_trim_changes,
    quick_fix_format_noise,
    quick_trim_whitespace,
)
from class_noise.combined import detect_class_noise_combined, method_findings
from class_noise.config import ClassNoiseConfig
from class_noise.confident_learning import detect_class_noise
from class_noise.distance_based import detect_class_noise_distance
from class_noise.feature_selection import cap_outliers, log_transform
from class_noise.preprocess import PreprocessConfig, PreprocessError, prepare_for_class_noise
from class_noise.web_adapter import (
    COMPONENT_LABELS,
    expand_findings,
    finite,
    method_list_json,
    preprocess_info,
    quality_assessment,
    string_frame,
)
from converters.transform import (
    DELIMITER_LABELS,
    ConversionError,
    convert_csv_delimiter,
    csv_text_to_json,
    json_text_to_csv,
)

# Phục vụ luôn frontend/ từ ĐÚNG Flask này (static_folder="frontend",
# static_url_path="" -- file frontend/style.css tự có sẵn ở URL "/style.css",
# khớp đúng đường dẫn tương đối workspace.html đang dùng, không cần sửa gì bên
# HTML/JS). LÝ DO bắt buộc phải làm vậy:
# đăng nhập dùng session (cookie) -- cookie chỉ gửi kèm request đáng tin cậy
# khi frontend VÀ backend nằm CÙNG 1 "origin" (cùng domain+port). Trước đây
# frontend mở riêng (file:// hoặc 1 static server khác port) nên LÀ 2 origin
# khác nhau với backend -- cookie đăng nhập sẽ không gửi kèm được 1 cách
# đáng tin cậy (trình duyệt hiện đại chặn/giới hạn cookie "cross-site" khá
# chặt). Gộp chung 1 origin giải quyết TẬN GỐC vấn đề này, không cần đụng
# tới hàng chục chỗ gọi fetch() rải rác trong frontend/*.js.
app = Flask(__name__, static_folder="frontend", static_url_path="")

# secret_key: Flask dùng để KÝ (sign) cookie session, chống giả mạo/sửa nội
# dung cookie phía trình duyệt. Thứ tự lấy key: (1) biến môi trường
# SPARK_SECRET_KEY nếu có; (2) file `.spark_secret_key` ở gốc repo (tự tạo ở
# lần chạy đầu, KHÔNG commit -- xem .gitignore) để key GIỮ NGUYÊN qua các lần
# khởi động lại server; (3) không ghi được file thì tự sinh ngẫu nhiên.
# LÝ DO có (2): trước đây key đổi mỗi lần server khởi động lại, mà Flask chạy
# debug=True nên tự khởi động lại mỗi khi 1 file .py đổi (vd sau `git pull`) ->
# cookie đăng nhập cũ hết hiệu lực -> lần tải file đầu tiên sau đó báo "Cần đăng
# nhập trước" và phải đăng nhập + tải lại lần 2 mới được.
SECRET_KEY_FILE = Path(__file__).resolve().parent / ".spark_secret_key"


def _load_secret_key():
    env_key = os.environ.get("SPARK_SECRET_KEY")
    if env_key:
        return env_key
    try:
        # O_EXCL: chỉ 1 tiến trình tạo được file (Flask debug chạy 2 tiến trình
        # cùng nạp app.py); tiến trình đến sau sẽ rơi xuống nhánh đọc bên dưới.
        fd = os.open(SECRET_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        new_key = os.urandom(32).hex()
        with os.fdopen(fd, "w") as f:
            f.write(new_key)
        return new_key
    except FileExistsError:
        pass
    except OSError:
        return os.urandom(32)  # thư mục chỉ-đọc...: dùng key tạm như trước
    # File đã có: đọc lại (chờ ngắn phòng khi tiến trình kia mới tạo, chưa kịp ghi xong).
    for _ in range(20):
        try:
            saved = SECRET_KEY_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            break
        if len(saved) >= 32:
            return saved
        time.sleep(0.05)
    return os.urandom(32)


app.secret_key = _load_secret_key()

# Giới hạn dung lượng file tải lên (50 MB): chặn file quá lớn làm treo máy / hết RAM. Chữ "tối đa 50 MB" trên giao diện
# (workspace.html) và hằng MAX_UPLOAD_BYTES ở workspace.js / workspace-flow.js phải KHỚP con số này.
MAX_UPLOAD_MB = 50
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024
# Werkzeug mặc định chỉ nhận trường chữ (không phải file) tối đa 500 KB trong 1 request: nối tiếp tool gửi cả bảng dưới dạng chữ
# (field "text") nên dữ liệu lớn hơn 500 KB bị từ chối 413. Nâng bằng đúng giới hạn tải lên.
app.config["MAX_FORM_MEMORY_SIZE"] = MAX_UPLOAD_MB * 1024 * 1024


@app.before_request
def _reject_oversized_upload():
    """Chặn sớm theo Content-Length, TRƯỚC khi route đọc file (một số route bọc mọi lỗi đọc file thành 400 nên câu báo sẽ sai)."""
    if request.content_length and request.content_length > app.config["MAX_CONTENT_LENGTH"]:
        return _file_too_large(None)


@app.errorhandler(413)
def _file_too_large(_err):
    """Request vượt MAX_CONTENT_LENGTH: trả JSON tiếng Việt thay vì trang lỗi HTML của Flask."""
    return jsonify({"error": f"File quá lớn: tối đa {MAX_UPLOAD_MB} MB mỗi lần tải lên."}), 413


# CORS: cho phép trình duyệt gọi API này dù frontend chạy ở 1 origin khác.
# Giờ frontend đã được phục vụ CÙNG origin (xem trên) nên về lý thuyết không
# còn bắt buộc nữa, nhưng vẫn giữ lại -- không hại gì, và lỡ có ai mở
# frontend/workspace.html trực tiếp bằng trình duyệt (kiểu file://) thì các API
# KHÔNG CẦN đăng nhập (vd health check) vẫn gọi được.
CORS(app)

init_db()  # tạo bảng users trong SQLite nếu chưa có -- an toàn gọi nhiều lần

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# Lưu tạm DataFrame đã upload trong RAM, key = file_id (uuid ngẫu nhiên).
# Đây là cách làm ĐƠN GIẢN CHO DEMO thôi -- app thật khi deploy nên lưu vào
# database/redis/cloud storage vì lưu trong biến Python thế này sẽ mất hết
# khi server restart, và không chạy được nếu có nhiều server cùng lúc.
UPLOADED_FILES: dict[str, "pd.DataFrame"] = {}

# Lưu tạm DataFrame sẵn sàng TẢI VỀ (do /api/export-working đóng gói), key =
# download_id -- tách riêng dict này với UPLOADED_FILES để không bao giờ ghi đè
# lên file gốc (người dùng có thể muốn thử nhiều phương án xử lý khác nhau trên
# cùng 1 file upload, không nên làm mất bản gốc).
CLEANED_FILES: dict[str, "pd.DataFrame"] = {}

# Bản "đang làm việc" của từng file -- khác UPLOADED_FILES (bản GỐC, không bao
# giờ đổi) ở chỗ WORKING_FILES bị SỬA DẦN qua nhiều lần gọi
# /api/class-noise/apply (bước Xử lý của hướng Nhãn sai: mỗi lần Áp dụng sửa nhãn /
# xoá một nhóm dòng nghi ngờ, rồi hoàn tác được). Chỉ tạo (copy từ UPLOADED_FILES) khi lần
# đầu người dùng bấm "Áp dụng" -- xem _get_working_df().
WORKING_FILES: dict[str, "pd.DataFrame"] = {}

# MỚI (tài khoản đăng nhập, multi-user THẬT): ghi nhớ "file_id/download_id
# này thuộc về tài khoản nào" -- cũng chỉ sống trong RAM (giống 3 dict trên,
# KHÔNG cần lưu lâu dài vì bản thân file cũng chỉ sống trong RAM), nhưng
# BẮT BUỘC phải có để kiểm tra quyền sở hữu (xem _require_file_owner() bên
# dưới) -- trước đây KHÔNG có khái niệm "chủ sở hữu" nào, ai biết đúng
# file_id cũng lấy/sửa được, đã giải thích rõ với người dùng đây là lỗ hổng
# cần tài khoản thật mới vá được.
FILE_OWNERS: dict[str, int] = {}
DOWNLOAD_OWNERS: dict[str, int] = {}


def _get_working_df(file_id: str):
    if file_id not in WORKING_FILES:
        original = UPLOADED_FILES.get(file_id)
        if original is None:
            return None
        WORKING_FILES[file_id] = original.copy()
    return WORKING_FILES[file_id]


def _peek_working_df(file_id: str):
    """Giống _get_working_df() nhưng KHÔNG tạo bản "đang làm việc" nếu chưa có
    (chỉ ĐỌC) -- dùng cho dry_run, vì chạy thử không được để lại bất kỳ dấu vết
    nào, kể cả việc sinh ra 1 bản copy mới của cả file trong RAM."""
    working = WORKING_FILES.get(file_id)
    return working if working is not None else UPLOADED_FILES.get(file_id)


# ---------------------------------------------------------------------------
# Tự xoá dữ liệu cũ khỏi RAM (24/11/2026 -> 25/11/2026).
#
# Trước đây UPLOADED_FILES / WORKING_FILES / CLEANED_FILES / FILE_OWNERS /
# DOWNLOAD_OWNERS / HANDLING_HISTORY chỉ lớn lên, không có chỗ nào xoá theo thời
# gian -> server chạy lâu là RAM đầy dần. Nay mỗi file_id / download_id có "lần
# dùng gần nhất"; không ai đụng tới trong SPARK_FILE_TTL_MINUTES phút (mặc định 60)
# thì bị xoá khỏi mọi dict nói trên. Người dùng quay lại sau đó sẽ gặp lỗi 404
# "hãy upload lại file" (đúng như khi server khởi động lại).
#
# "Lần dùng" được cập nhật ở _require_file_owner() / _require_download_owner()
# -- mọi route dùng file_id / download_id đều gọi 2 hàm này ở dòng đầu -- nên
# một file đang được thao tác liên tục không bao giờ bị xoá giữa chừng.
# Dọn chạy kèm mỗi request (không cần luồng nền), tối đa 1 lần / 60 giây.
# Request đang chạy dở (vd phát hiện nhãn sai kéo dài vài phút) giữ sẵn tham chiếu
# tới bảng của nó nên không bị hỏng nếu file bị dọn giữa chừng.
# ---------------------------------------------------------------------------
FILE_TTL_SECONDS = max(1, int(os.environ.get("SPARK_FILE_TTL_MINUTES", "60"))) * 60
PURGE_INTERVAL_SECONDS = 60
FILE_LAST_USED: dict[str, float] = {}
DOWNLOAD_LAST_USED: dict[str, float] = {}
_last_purge_at = 0.0
_PURGE_LOCK = threading.Lock()


def _purge_expired(now: Optional[float] = None) -> dict:
    """Xoá file_id / download_id không được dùng quá FILE_TTL_SECONDS. Trả số lượng đã xoá
    (để test). id chưa có mốc thời gian (vừa được thêm vào dict) thì bắt đầu tính từ bây giờ."""
    now = time.monotonic() if now is None else now
    removed_files = removed_downloads = 0
    with HANDLING_LOCK:  # không xoá giữa lúc một thao tác Áp dụng / Hoàn tác đang ghi
        for file_id in list(UPLOADED_FILES.keys() | WORKING_FILES.keys() | HANDLING_HISTORY.keys() | FILE_OWNERS.keys()):
            last = FILE_LAST_USED.setdefault(file_id, now)
            if now - last > FILE_TTL_SECONDS:
                for store in (UPLOADED_FILES, WORKING_FILES, HANDLING_HISTORY, FILE_OWNERS, FILE_LAST_USED):
                    store.pop(file_id, None)
                removed_files += 1
        for download_id in list(CLEANED_FILES.keys() | DOWNLOAD_OWNERS.keys()):
            last = DOWNLOAD_LAST_USED.setdefault(download_id, now)
            if now - last > FILE_TTL_SECONDS:
                for store in (CLEANED_FILES, DOWNLOAD_OWNERS, DOWNLOAD_LAST_USED):
                    store.pop(download_id, None)
                removed_downloads += 1
    return {"files": removed_files, "downloads": removed_downloads}


@app.before_request
def _purge_expired_before_request():
    """Gọi dọn kèm request, nhưng không quá PURGE_INTERVAL_SECONDS một lần."""
    global _last_purge_at
    now = time.monotonic()
    if now - _last_purge_at < PURGE_INTERVAL_SECONDS:
        return None
    if not _PURGE_LOCK.acquire(blocking=False):  # đã có request khác đang dọn
        return None
    try:
        _last_purge_at = now
        _purge_expired(now)
    finally:
        _PURGE_LOCK.release()
    return None


# ---------------------------------------------------------------------------
# Lịch sử xử lý của hướng Nhãn sai (bước Xử lý) -- phục vụ nút "Hoàn tác" +
# nhật ký thao tác.
#
# HANDLING_HISTORY[file_id] là danh sách (CŨ -> MỚI) các lần "Áp dụng" ĐÃ GHI
# THẬT lên bản đang làm việc (dry_run KHÔNG bao giờ ghi vào đây). Mỗi phần tử
# là 1 dict:
#   group_key    -- "class_noise" (nhãn của bước xử lý Nhãn sai)
#   column / noise_type -- cột nhãn vừa xử lý / "class_noise"
#   actions      -- {tên hành động: số dòng}, vd {"remove_row": 4, "relabel": 15}
#   rows_removed / cells_changed -- tác động THẬT đo được (không phải số dòng
#                   người dùng chọn), vd 1 dòng đã bị xoá từ lần trước sẽ không
#                   được tính lại
#   rows_before / rows_after -- tổng số dòng trước/sau
#   snapshot     -- DataFrame TRƯỚC khi áp dụng bước này (hoặc None nếu không
#                   còn hoàn tác được bước này nữa). Không bao giờ gửi cho FE.
#
# Vì sao lưu snapshot bằng THAM CHIẾU mà không cần .copy(): mọi lần sửa đều
# tạo ra DataFrame MỚI (đổi nhãn làm trên bản df.copy(), xoá dòng dùng
# df.drop() -- cả hai đều trả về object mới), không có chỗ nào sửa
# tại chỗ lên DataFrame đang nằm trong WORKING_FILES. Nên DataFrame "trước khi
# sửa" cứ giữ nguyên là được, không tốn thêm 1 bản copy riêng.
#
# Giới hạn bộ nhớ (3 lớp, vì file có thể lên tới hàng trăm nghìn dòng):
#   - MAX_UNDO_STEPS: chỉ giữ snapshot của N bước GẦN NHẤT.
#   - MAX_HISTORY_LOG: nhật ký chữ giữ tối đa N bước (rất nhẹ).
#   - UNDO_MAX_CELLS: bảng quá lớn (số dòng x số cột vượt ngưỡng) thì KHÔNG lưu
#     snapshot, chỉ còn nút "Về dữ liệu gốc" (luôn dùng được vì bản gốc
#     UPLOADED_FILES không bao giờ bị sửa).
# Giống UPLOADED_FILES/WORKING_FILES: nằm trong RAM, server restart là mất hết.
# ---------------------------------------------------------------------------
HANDLING_HISTORY: dict[str, list[dict]] = {}

# Khoá chung cho MỌI thao tác đọc-rồi-ghi lên WORKING_FILES/HANDLING_HISTORY (áp
# dụng thật, dry-run, hoàn tác, về dữ liệu gốc). Flask chạy threaded=True nên 2
# request có thể chạy chồng nhau: nếu cả hai cùng đọc bản đang làm việc rồi cùng
# ghi lại, bản ghi sau sẽ ĐÈ MẤT thay đổi của bản ghi trước (lost update). Có khoá
# thì mỗi lần Áp dụng thấy đúng kết quả của lần trước. RLock để route gọi lồng
# nhau không tự khoá chết mình. Chấp nhận được cho demo 1 người dùng.
HANDLING_LOCK = threading.RLock()

# Chỉ giữ lịch sử (kèm snapshot) của N file thao tác GẦN NHẤT -- mỗi lần upload
# sinh 1 file_id mới và server không có chỗ nào xoá file_id cũ, nếu không giới hạn
# thì snapshot của mọi file từng xử lý sẽ nằm mãi trong RAM.
MAX_FILES_WITH_HISTORY = 3
MAX_UNDO_STEPS = 5
MAX_HISTORY_LOG = 20
UNDO_MAX_CELLS = 5_000_000


def _as_bool(value) -> bool:
    """Đọc cờ true/false từ JSON một cách CHẶT: bool("false") trong Python là True
    (chuỗi không rỗng), nên không dùng bool() thẳng -- gửi nhầm "false" dạng chuỗi
    mà bị hiểu là "chạy thử" (hoặc ngược lại) sẽ làm sai hành vi xoá dữ liệu."""
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _record_history(file_id: str, entry: dict, snapshot_df) -> None:
    """Ghi 1 bước vừa áp dụng vào lịch sử, đồng thời dọn bớt snapshot cũ để
    không phình RAM. `snapshot_df` là DataFrame TRƯỚC khi áp dụng bước này."""
    # Chuyển file_id lên CUỐI dict (= "vừa dùng gần nhất"), rồi bỏ lịch sử của các
    # file cũ nhất nếu đang giữ quá MAX_FILES_WITH_HISTORY file.
    history = HANDLING_HISTORY.pop(file_id, [])
    HANDLING_HISTORY[file_id] = history
    while len(HANDLING_HISTORY) > MAX_FILES_WITH_HISTORY:
        HANDLING_HISTORY.pop(next(iter(HANDLING_HISTORY)))

    can_snapshot = snapshot_df.shape[0] * snapshot_df.shape[1] <= UNDO_MAX_CELLS
    entry["snapshot"] = snapshot_df if can_snapshot else None
    history.append(entry)

    if not can_snapshot:
        # Bước mới nhất không hoàn tác được -> các snapshot cũ hơn cũng không
        # còn "với tới" được (hoàn tác luôn lùi từng bước từ mới nhất), giữ
        # lại chỉ tốn RAM vô ích.
        for older in history[:-1]:
            older["snapshot"] = None

    # Chỉ giữ snapshot của MAX_UNDO_STEPS bước gần nhất.
    for older in history[:-MAX_UNDO_STEPS]:
        older["snapshot"] = None

    # Nhật ký chữ chỉ giữ MAX_HISTORY_LOG bước gần nhất.
    del history[:-MAX_HISTORY_LOG]


def _history_payload(file_id: str) -> dict:
    """Phần lịch sử gửi cho FE: bỏ snapshot (DataFrame không JSON hoá được và
    cũng không nên gửi), thêm cờ `undoable` cho từng bước và `can_undo` chung."""
    entries = HANDLING_HISTORY.get(file_id, [])
    return {
        "entries": [
            {**{k: v for k, v in e.items() if k != "snapshot"}, "undoable": e["snapshot"] is not None}
            for e in entries
        ],
        "can_undo": bool(entries) and entries[-1]["snapshot"] is not None,
        "undo_limit": MAX_UNDO_STEPS,
    }


def _summarize_change(before, after, column):
    """Đo tác động THẬT của 1 lần xử lý: (số dòng bị xoá, số ô bị sửa giá trị).
    Dùng cho dry_run của các tool Cần cấu hình (hiện "Sẽ xoá N dòng"). Ô "bị sửa"
    chỉ đếm trên cột `column` (None = không đếm ô nào, chỉ đo số dòng bị xoá) và
    chỉ trên các dòng CÒN LẠI sau xử lý."""
    rows_removed = len(before) - len(after)
    cells_changed = 0
    if column is not None and column in before.columns:
        common = after.index.intersection(before.index)
        before_values = before.loc[common, column].fillna("").astype(str)
        after_values = after.loc[common, column].fillna("").astype(str)
        cells_changed = int((before_values != after_values).sum())
    return rows_removed, cells_changed


@app.route("/")
def serve_frontend():
    """Trả về frontend/workspace.html -- giao diện "Denoise" mới, GỘP luôn
    trang chủ/Guide/Security/Privacy (công khai, khách xem được không cần
    đăng nhập) lẫn các công cụ (Cần cấu hình, Class Noise, Free Tools,
    Convert, Hồ sơ -- những mục này tự bật form đăng nhập nếu chưa có tài
    khoản). Đây là "mặt tiền" thật sự của web (giao diện cũ index.html /
    landing.html đã được dọn khỏi frontend/).
    Flask tự phục vụ các file tĩnh còn lại (workspace.css, workspace.js,
    style.css...) nhờ static_folder="frontend" đã khai báo ở trên, không cần
    route riêng cho từng file."""
    return app.send_static_file("workspace.html")


def login_required(view_func):
    """Decorator: route nào gắn @login_required sẽ trả lỗi 401 ngay nếu
    chưa đăng nhập, không chạy logic thật của route. Dùng cho route KHÔNG
    gắn với 1 file_id có sẵn (vd /api/upload -- lúc này CHƯA có file_id nào
    để kiểm tra chủ sở hữu, vì chính request này mới TẠO ra file_id)."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "Cần đăng nhập trước"}), 401
        return view_func(*args, **kwargs)

    return wrapped


def _require_file_owner(file_id):
    """Kiểm tra người đang đăng nhập có đúng là chủ sở hữu file_id này
    không. Trả về None nếu hợp lệ (route gọi tiếp bình thường); ngược lại
    trả (response, status_code) để route `return` thẳng luôn.

    Cố tình dùng CHUNG 1 thông báo lỗi cho CẢ 3 trường hợp (chưa đăng nhập /
    file_id không tồn tại / file_id tồn tại nhưng của người khác) -- không
    tiết lộ qua nội dung lỗi rằng 1 file_id "có tồn tại nhưng không phải
    của bạn" (giống cách CYD mô tả: "requests for another account's
    dataset are answered as if it did not exist", đã trao đổi với người dùng).
    """
    user_id = session.get("user_id")
    owner_id = FILE_OWNERS.get(file_id)
    if user_id is None or owner_id is None or owner_id != user_id:
        return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404
    FILE_LAST_USED[file_id] = time.monotonic()  # còn đang dùng -> hoãn việc tự xoá khỏi RAM
    return None


def _require_download_owner(download_id):
    """Giống _require_file_owner() nhưng cho download_id (CLEANED_FILES) --
    tách riêng vì đây là 2 "không gian" file_id khác nhau, không dùng
    chung FILE_OWNERS được."""
    user_id = session.get("user_id")
    owner_id = DOWNLOAD_OWNERS.get(download_id)
    if user_id is None or owner_id is None or owner_id != user_id:
        return jsonify({"error": "download_id không tồn tại hoặc đã hết hạn"}), 404
    DOWNLOAD_LAST_USED[download_id] = time.monotonic()
    return None


@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    """Đăng ký tài khoản mới -- đăng ký xong TỰ ĐỘNG đăng nhập luôn (đỡ phải
    đăng ký xong lại đăng nhập lại ngay, trải nghiệm phổ biến ở hầu hết web)."""
    payload = request.get_json() or {}
    try:
        user = register(payload.get("username", ""), payload.get("password", ""))
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    session["user_id"] = user.id
    # Trả lồng trong "user" (kèm created_at) giống /api/auth/me -- để frontend
    # dùng CHUNG 1 shape response cho cả 3 route (đăng ký/đăng nhập/kiểm tra
    # trạng thái), không phải nhớ 2 cách đọc response khác nhau.
    return jsonify({"user": {"id": user.id, "username": user.username, "created_at": user.created_at}})


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    payload = request.get_json() or {}
    try:
        user = authenticate(payload.get("username", ""), payload.get("password", ""))
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    session["user_id"] = user.id
    return jsonify({"user": {"id": user.id, "username": user.username, "created_at": user.created_at}})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/auth/me", methods=["GET"])
def auth_me():
    """Frontend gọi route này lúc tải trang để biết "ai đang đăng nhập"
    (hoặc chưa đăng nhập ai cả) -- quyết định hiện thẳng tên tài khoản hay
    hiện form đăng nhập. Trả {"user": null} thay vì lỗi 401 vì đây là trạng
    thái BÌNH THƯỜNG (chưa đăng nhập), không phải lỗi."""
    user_id = session.get("user_id")
    if user_id is None:
        return jsonify({"user": None})
    user = get_user(user_id)
    if user is None:
        # Tài khoản đã bị xoá khỏi DB (vd người dùng khác xoá CSDL thủ công)
        # nhưng cookie session cũ vẫn còn hợp lệ -- dọn sạch session để
        # tránh kẹt ở trạng thái "tưởng đã đăng nhập" nhưng không làm gì được.
        session.clear()
        return jsonify({"user": None})
    return jsonify({"user": {"id": user.id, "username": user.username, "created_at": user.created_at}})


@app.route("/api/auth/change-password", methods=["POST"])
@login_required
def auth_change_password():
    payload = request.get_json() or {}
    try:
        change_password(
            session["user_id"], payload.get("old_password", ""), payload.get("new_password", "")
        )
    except AccountError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True})


@app.route("/api/upload", methods=["POST"])
@login_required
def upload_file():
    """Hướng Nhãn sai, Bước 1: Frontend gửi file CSV/Excel lên đây.

    Trả về file_id (để các request sau tham chiếu tới đúng file này), danh
    sách tên cột, và `guessed_dtypes` -- đoán sẵn kiểu dữ liệu hợp lý nhất
    cho TỪNG cột (`guess_column_dtype()`, xem pipeline.py) để frontend biết
    cột nào là cột số (chỉ cột số mới tick được làm đặc trưng ở bước Nhãn &
    đặc trưng). Chỉ là gợi ý, backend không ép buộc gì.
    """
    file = request.files.get("file")
    if file is None:
        return jsonify({"error": "Thiếu file trong request"}), 400

    file_id = str(uuid.uuid4())
    save_path = UPLOAD_DIR / f"{file_id}_{file.filename}"
    file.save(save_path)
    try:
        df = load_data(str(save_path))  # hàm có sẵn trong attribute_noise/pipeline.py
    except Exception as exc:
        # File sai định dạng / rỗng / hỏng: báo 400 kèm lý do tiếng Việt (trước đây ra lỗi 500 không có nội dung,
        # giao diện chỉ hiện câu chung chung). Giống cách _read_df_for_noise_tool() của các tool khác.
        msg = str(exc)
        if "No columns to parse" in msg:
            return jsonify({"error": "File rỗng: không có tên cột hay dòng dữ liệu nào."}), 400
        return jsonify({"error": f"Không đọc được file: {msg}"}), 400
    finally:
        # Đọc xong là xoá tệp trên đĩa (giống _read_df_for_noise_tool): bảng chỉ còn nằm trong bộ nhớ,
        # đúng như trang Guide/Privacy mô tả ("không ghi ra đĩa", "khởi động lại server là file biến mất").
        save_path.unlink(missing_ok=True)
    UPLOADED_FILES[file_id] = df
    FILE_OWNERS[file_id] = session["user_id"]
    FILE_LAST_USED[file_id] = time.monotonic()

    return jsonify(
        {
            "file_id": file_id,
            "columns": list(df.columns),
            "row_count": len(df),
            "guessed_dtypes": {col: guess_column_dtype(df[col]) for col in df.columns},
        }
    )


def _config_from_json(item: dict) -> ColumnNoiseConfig:
    """Convert 1 object JSON (frontend gửi lên) thành ColumnNoiseConfig.

    Đây chính là "hàm nhỏ" mình nhắc ở tin nhắn trước -- nó khớp field JSON
    với đúng field của ColumnNoiseConfig trong attribute_noise/config.py.
    .get(...) dùng cho các field KHÔNG bắt buộc, để frontend không gửi cũng
    không lỗi (mặc định là None hoặc giá trị mặc định của dataclass).
    """
    return ColumnNoiseConfig(
        column=item["column"],
        dtype=ColumnDType(item["dtype"]),
        noise_types=[NoiseType(nt) for nt in item["noise_types"]],
        min_value=item.get("min_value"),
        max_value=item.get("max_value"),
        date_format=item.get("date_format"),
        valid_categories=item.get("valid_categories"),
        outlier_method=item.get("outlier_method", "iqr"),
        outlier_threshold=item.get("outlier_threshold", 1.5),
        # Nhiều phương pháp outlier trên 1 cột (danh sách (phương pháp, ngưỡng)); đã được _checked_outlier_rules() kiểm ở route tool.
        outlier_rules=item.get("outlier_rules"),
        category_similarity_threshold=item.get("category_similarity_threshold", 0.85),
        disallowed_chars_pattern=item.get("disallowed_chars_pattern"),
    )


def _cross_field_rule_from_json(item: dict) -> CrossFieldRuleConfig:
    """Convert 1 object JSON rule liên cột (frontend gửi lên) thành
    CrossFieldRuleConfig -- vai trò giống _config_from_json() ở trên, nhưng
    cho rule liên cột (expression / if_then / functional_dependency).

    Frontend chỉ gửi các field ỨNG VỚI rule_type đang chọn (vd rule "expression"
    thì không gửi if_expression/then_expression...), nên mọi field ở đây dùng
    .get(...) với default None/giá trị mặc định -- không bắt buộc phải có đủ.
    rule_type không hợp lệ (kể cả 3 kiểu cũ compare/conditional/formula đã xoá) -> RuleType() báo ValueError -> các route trả HTTP 400.
    """
    return CrossFieldRuleConfig(
        rule_type=RuleType(item["rule_type"]),
        label=item.get("label"),
        date_format=item.get("date_format"),
        # FE gửi null/"" khi người dùng để trống ô sai số -> dùng mặc định 0.01 (trước đây null làm hỏng phép so sánh)
        tolerance=0.01 if item.get("tolerance") in (None, "") else float(item["tolerance"]),
        expression=item.get("expression"),
        if_expression=item.get("if_expression"),
        then_expression=item.get("then_expression"),
        determinant_column=item.get("determinant_column"),
        dependent_column=item.get("dependent_column"),
    )


@app.route("/api/class-noise/detect", methods=["POST"])
def class_noise_detect_api():
    """Hướng Class Noise, bước phát hiện: frontend gửi lên file_id (từ /api/upload)
    + label_column + feature_columns + method (+ tham số riêng từng method).

    **method** (các giá trị còn dùng):
      - "single_learning" (mặc định, giữ nguyên hành vi cũ): Random Forest +
        5-fold CV + Confident Learning (class_noise/confident_learning.py).
        Tham số riêng: n_estimators, cv_folds.
      - "distance_based": Mutual k-Nearest Neighbor, N13
        (class_noise/distance_based.py) -- KHÔNG train model nào, chỉ xét
        khoảng cách. Tham số riêng: k.
      - "combined" (CÁCH DUY NHẤT giao diện Denoise gọi, từ 23/11/2026): bộ kết hợp
        (class_noise/combined.py) chạy Confident Learning + Mutual k-NN rồi gộp thành 1 danh sách
        Top-K. (Ensemble đã gỡ khỏi dự án 24/11/2026.)
        Tham số (đều tuỳ chọn, giao diện không gửi nên dùng mặc định): k (mặc định 5; null / "" /
        "auto" = chọn theo độ phủ), alpha (mặc định 0 = "công tắc", > 0 = "pha trộn"), n_estimators
        (mặc định 100), cv_folds (mặc định 5). Response thêm `method_findings` = danh sách RIÊNG
        của từng phương pháp thành phần (dòng nó tự gắn cờ + điểm nghi của nó) cho phần "Xem thêm".
        Đã chốt 24/11/2026: gộp = trung bình hạng, alpha = 0, K = số dòng Confident Learning gắn cờ
        (class_noise/combined.py::merge_scores_and_select_k).

    MỌI method đều đi qua BƯỚC CHUẨN BỊ CHUNG (class_noise/preprocess.py) trước khi chạy, trong đó có
    bước giảm số cột bằng BORUTA (luôn chạy, KHÔNG còn tham số `reduce_columns`; nếu client cũ vẫn gửi
    thì bị bỏ qua). Response có thêm `preprocess` (cột nào bị bỏ + lý do, thông tin Boruta
    `preprocess.label_reduction`, dòng bị loại/gộp, nhóm dòng mâu thuẫn) và
    `diagnostics.quality` (nhận xét độ tin cậy theo MỨC VƯỢT MỐC, xem class_noise/web_adapter.py).
    Route này CHỈ "phiên dịch" JSON <-> Python object + JSON-hoá kết quả,
    không có logic detect nào viết thêm ở đây -- logic thật nằm hết ở 3 module
    class_noise/confident_learning.py và class_noise/distance_based.py.

    feature_columns CHỈ nhận cột SỐ. Cột chữ (category/text) CHƯA được hỗ trợ -- quyết
    định có chủ đích (xem CLAUDE.md mục 35: chốt dùng Credit Card, toàn số; bỏ phần One-Hot
    khỏi web, ghi là hạn chế + hướng phát triển). Chọn cột chữ thì báo lỗi nêu đúng tên cột.

    Response LUÔN có field "method" ở gốc để frontend biết nên render kiểu
    diagnostics/findings nào (2 phương pháp có hình dạng diagnostics KHÁC
    NHAU -- distance-based không có khái niệm cv_accuracy/per_class_report/
    confusion_matrix vì không train model). Findings được CHUẨN HOÁ chung tên
    trường (`suggested_label`, `score`) cho cả 2 method để bảng "danh sách
    dòng nghi ngờ" ở frontend dùng chung được 1 cách render.

    Tiền xử lý đặc trưng THEO PHƯƠNG PHÁP (kế hoạch mục 3, 22/11/2026):
      - "distance_based": tự cap outlier (về biên IQR) + log-transform
        (`cap_outliers()` + `log_transform()`, class_noise/feature_selection.py) lên
        feature_columns, vì phương pháp này đo khoảng cách nên
        nhạy với giá trị cực đoan và phân phối lệch.
      - "single_learning" (cây quyết định): KHÔNG cap, KHÔNG log, dùng nguyên giá trị. Log là phép
        đơn điệu nên cây không đổi; cap thì có thể xoá tín hiệu thật nằm ở giá trị cực đoan. Đã đo
        trên Car, Adult, Credit Card (3 seed, cấy nhiễu có kiểm soát): ra y hệt nhau trong vòng dao
        động giữa các seed, nên bỏ cho gọn (xem CLAUDE.md, kế hoạch mục 3).

    CẢNH BÁO quan trọng cho người chạy thử: với file lớn (hàng trăm nghìn
    dòng), "single_learning" (train Random Forest qua Cross-Validation) có
    thể mất VÀI PHÚT; "distance_based" thường nhanh hơn nhiều vì không train
    model nào. Route này chạy ĐỒNG BỘ (block luôn request), không có thanh
    tiến trình -- chấp nhận được cho quy mô 1 công cụ demo khoá luận.
    """
    payload = request.get_json()
    file_id = payload.get("file_id")
    owner_error = _require_file_owner(file_id)
    if owner_error:
        return owner_error
    # Cách B (CLAUDE.md mục 37): phát hiện chạy trên BẢN ĐANG LÀM VIỆC nếu người dùng đã xử
    # lý Class Noise (xoá dòng / đổi nhãn), nếu chưa thì là bản gốc. Muốn chạy lại từ đầu
    # thì bấm "Về dữ liệu gốc" ở bước Xử lý.
    df = _peek_working_df(file_id)
    if df is None:
        return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404

    method = payload.get("method") or "single_learning"
    if method not in ("single_learning", "distance_based", "combined"):
        return jsonify({"error": f"method không hợp lệ: {method}"}), 400

    label_column = payload.get("label_column")
    feature_columns = payload.get("feature_columns") or []
    if not label_column:
        return jsonify({"error": "Thiếu label_column"}), 400
    if not feature_columns:
        return jsonify({"error": "Phải chọn ít nhất 1 cột đặc trưng"}), 400
    if label_column in feature_columns:
        return jsonify({"error": "Cột nhãn không được trùng với cột đặc trưng"}), 400
    missing_cols = [c for c in [label_column, *feature_columns] if c not in df.columns]
    if missing_cols:
        return jsonify({"error": f"Cột không tồn tại trong file: {', '.join(missing_cols)}"}), 400

    # Cột đặc trưng CHỈ nhận cột SỐ. Nếu lỡ chọn 1 cột CHỮ, bước lọc "dòng dùng được" của
    # cả 3 module sẽ ép TOÀN BỘ dòng thành NaN ở đúng cột đó -> không còn dòng nào dùng được
    # (sklearn báo lỗi tiếng Anh rất khó hiểu). Báo rõ TRƯỚC khi chạy, nêu đúng tên cột để
    # người dùng biết cần bỏ tick cột nào. (Hỗ trợ cột chữ = hướng phát triển, xem CLAUDE.md mục 35.)
    non_numeric_cols = [c for c in feature_columns if not _is_mostly_numeric(df[c])]
    if non_numeric_cols:
        return jsonify(
            {
                "error": (
                    "Cột đặc trưng phải là cột SỐ. Các cột sau là cột chữ, chưa được hỗ trợ: "
                    f"{', '.join(non_numeric_cols)}"
                )
            }
        ), 400

    cv_folds = int(payload.get("cv_folds") or 5)

    # BƯỚC CHUẨN BỊ CHUNG (class_noise/preprocess.py, CLAUDE.md "Kế hoạch cải tiến Class Noise" mục 1),
    # chạy TRƯỚC mọi phương pháp và KHÔNG dùng nhãn để chọn cột: bỏ cột hằng / gần như toàn ô trống /
    # định danh / tương quan >= 0,8; bỏ dòng còn ô trống; gộp dòng trùng đặc trưng cùng nhãn; báo dòng
    # mâu thuẫn; rồi giảm số cột theo nhãn bằng BORUTA (LUÔN chạy, người dùng không chọn; CLAUDE.md "Quyết định 24/11/2026").
    try:
        prepared = prepare_for_class_noise(
            df,
            PreprocessConfig(
                label_column=label_column,
                feature_columns=feature_columns,
                n_folds=cv_folds,
            ),
        )
    except (PreprocessError, ValueError, KeyError) as exc:
        return jsonify({"error": f"Không chuẩn bị được dữ liệu: {exc}"}), 400
    used_features = prepared.feature_columns
    report_json = preprocess_info(prepared.report)

    # Biến đổi RIÊNG từng phương pháp (kế hoạch mục 3, 22/11/2026):
    #  - Distance-based: cap outlier (về biên IQR) + log-transform
    #    (`cap_outliers()` + `log_transform()`), vì 2 phương pháp này đo khoảng cách / dùng mô hình
    #    tuyến tính nên nhạy với giá trị cực đoan và phân phối lệch.
    #  - Single learning (cây quyết định): KHÔNG cap, KHÔNG log. Log là phép đơn điệu nên cây không đổi;
    #    cap có thể xoá tín hiệu thật ở giá trị cực đoan. Đã đo trên Car, Adult, Credit Card (3 seed).
    #  - Bộ kết hợp: tự áp dụng đúng quy tắc trên cho từng thành phần.
    def _cap_and_log(frame, cols):
        text = frame.copy()
        text[list(cols)] = text[list(cols)].astype(str)  # 2 hàm này cần bảng dạng chuỗi
        return log_transform(cap_outliers(text, list(cols)), list(cols))

    def _respond(body: dict, findings: list):
        body["method"] = method
        body["source"] = _class_source_info(file_id)
        body["preprocess"] = report_json
        body["diagnostics"]["n_rows_total"] = prepared.report.n_rows_input  # tổng dòng của file, không phải sau khi gộp
        body["findings"] = expand_findings(findings, prepared)
        return jsonify(body)

    def _neighbors_from_payload() -> int | str:
        """k của Mutual k-NN: không gửi khoá "k" = 5 (mặc định); gửi null / "" / "auto" = tự chọn theo độ phủ;
        còn lại là số nguyên người gọi chọn."""
        if "k" not in payload:
            return 5
        if payload.get("k") in (None, "", "auto"):
            return "auto"
        return int(payload["k"])

    try:
        if method == "distance_based":
            dist_config = ClassNoiseConfig(label_column=label_column, feature_columns=used_features)
            k = _neighbors_from_payload()
            result = detect_class_noise_distance(_cap_and_log(prepared.df, used_features), dist_config, k=k)
            return _respond(
                {"diagnostics": _distance_diagnostics_json(result.diagnostics)},
                [
                    {
                        "row_number": f.row_number,
                        "recorded_label": f.recorded_label,
                        "suggested_label": f.suggested_label,
                        "score": f.disagreement_ratio,
                    }
                    for f in result.findings
                ],
            )

        if method == "combined":
            alpha = float(payload.get("alpha") or 0.0)
            if not 0.0 <= alpha <= 1.0:
                return jsonify({"error": "alpha phải nằm trong khoảng 0 đến 1"}), 400
            comb_config = ClassNoiseConfig(
                label_column=label_column,
                feature_columns=used_features,
                n_estimators=int(payload.get("n_estimators") or 100),
                cv_folds=cv_folds,
            )
            # Phương pháp thành phần để MẶC ĐỊNH (Confident Learning + Mutual k-NN).
            result = detect_class_noise_combined(
                prepared.df, comb_config, alpha=alpha, k_neighbors=_neighbors_from_payload(), cv_folds=cv_folds,
                prepare_features=_cap_and_log,
            )
            body, findings = _combined_json(result, prepared)
            return _respond(body, findings)

        # method == "single_learning" (hành vi gốc, Confident Learning + Random Forest)
        config = ClassNoiseConfig(
            label_column=label_column,
            feature_columns=used_features,
            n_estimators=int(payload.get("n_estimators") or 300),
            cv_folds=cv_folds,
        )
        result = detect_class_noise(prepared.df, config)
        return _respond(
            {"diagnostics": _single_diagnostics_json(result.diagnostics)},
            [
                {
                    "row_number": f.row_number,
                    "recorded_label": f.recorded_label,
                    "suggested_label": f.confident_label,
                    "score": f.margin,
                }
                for f in result.findings
            ],
        )
    except (ValueError, KeyError) as exc:
        # Hay gặp nhất: 1 lớp có quá ít dòng dùng được so với cv_folds (vd chọn cv_folds=5 nhưng lớp
        # hiếm chỉ có 3 dòng) -- StratifiedKFold của sklearn tự raise ValueError trong trường hợp này.
        return jsonify({"error": f"Không chạy được với cấu hình này: {exc}"}), 400


def _single_diagnostics_json(diag) -> dict:
    """Chẩn đoán của Confident Learning + Random Forest, thêm các chỉ số kế hoạch mục 3 (mức vượt mốc,
    MCC, PR-AUC, ước lượng tỷ lệ nhãn sai) và nhận xét độ tin cậy theo mức vượt mốc."""
    return {
        "n_rows_total": diag.n_rows_total,
        "n_rows_used": diag.n_rows_used,
        "class_names": diag.class_names,
        "class_counts": diag.class_counts,
        "cv_accuracy": diag.cv_accuracy,
        "majority_baseline_accuracy": diag.majority_baseline_accuracy,
        "excess_over_baseline": finite(diag.excess_over_baseline),
        "mcc": finite(diag.mcc),
        "pr_auc_macro": finite(diag.pr_auc_macro),
        "estimated_noise_rate": finite(diag.estimated_noise_rate),
        "estimated_label_errors": int(diag.estimated_label_errors),
        "params": diag.params,
        "warnings": diag.warnings,
        "quality": quality_assessment(diag.excess_over_baseline, "Random Forest"),
        "class_thresholds": diag.class_thresholds,
        "per_class_report": diag.per_class_report,
        "confusion_count_matrix": {
            "class_names": diag.class_names,
            # .tolist() tự ép numpy int64 (kiểu pandas hay dùng) thành int thường --
            # jsonify() không serialize được numpy int64.
            "rows": diag.confusion_count_matrix.values.tolist(),
        },
    }


def _distance_diagnostics_json(diag) -> dict:
    """Chẩn đoán của Mutual k-NN: không có mô hình nên không có mức vượt mốc; thay bằng độ phủ."""
    return {
        "n_rows_total": diag.n_rows_total,
        "n_rows_used": diag.n_rows_used,
        "k": diag.k,
        "k_mode": diag.k_mode,
        "coverage": finite(diag.coverage),
        "coverage_by_k": {str(k): finite(v) for k, v in diag.coverage_by_k.items()},
        "n_rows_with_mutual_neighbors": diag.n_rows_with_mutual_neighbors,
        "binary_columns": diag.binary_columns,
        "pca": diag.pca,
        "warnings": diag.warnings,
        "class_names": diag.class_names,
        "class_counts": diag.class_counts,
    }


def _combined_json(result, prepared) -> tuple[dict, list]:
    """Đóng gói kết quả bộ kết hợp.

    - `findings` (trả riêng): danh sách KẾT HỢP, mỗi dòng kèm lý do nghi ngờ: phương pháp nào cùng gắn cờ, tỉ lệ
      láng giềng bất đồng, xác suất mô hình cho nhãn đang ghi.
    - `diagnostics.methods`: bảng từng phương pháp thành phần (bật/tắt + lý do + trọng số + mức vượt mốc), kèm
      chẩn đoán riêng `single` (Confident Learning) / `distance` (Mutual k-NN).
    - `method_findings`: danh sách RIÊNG của từng phương pháp (dòng chính nó tự gắn cờ + điểm nghi của nó) cho
      phần "Xem thêm"; đã mở rộng ra cả nhóm dòng trùng như danh sách kết hợp.
    Chỉ đóng gói phương pháp THỰC SỰ có chạy (mặc định: Confident Learning + Mutual k-NN).
    """
    diag = result.diagnostics
    single = result.method_results.get("single_learning")
    dist = result.method_results.get("distance_based")

    # Điểm từng thành phần theo số dòng 1-based (đã bỏ NaN) để tra nhanh cho các dòng Top-K.
    dist_score = pd.Series(dist.scores.disagreement, index=dist.scores.row_numbers) if dist is not None else None
    p_recorded = pd.Series(1.0 - single.scores.suspicion, index=single.scores.row_numbers) if single is not None else None

    def _lookup(series, row: int):
        if series is None or row not in series.index:
            return None
        return finite(series.get(row))

    findings = [
        {
            "row_number": f.row_number,
            "recorded_label": f.recorded_label,
            "suggested_label": f.suggested_label,
            "score": f.score,
            "supporters": f.supporters,
            "ranks": f.ranks,
            "distance_disagreement": _lookup(dist_score, f.row_number),
            "model_probability_recorded": _lookup(p_recorded, f.row_number),
        }
        for f in result.findings
    ]

    # Danh sách riêng từng phương pháp (đã mở rộng ra nhóm dòng trùng).
    per_method = {
        name: method_list_json(method_findings(output, result.recorded_labels), prepared)
        for name, output in result.method_outputs.items()
    }

    # Độ tin cậy chung: mức vượt mốc tốt nhất trong các MÔ HÌNH còn bật. Không mô hình nào còn bật thì
    # kết quả chỉ dựa vào Mutual k-NN -- nói rõ để người dùng biết. Không có mô hình nào trong bộ thì không đo được.
    model_methods = {m: info for m, info in diag.methods.items() if m != "distance_based"}
    qualities_on = [info["quality"] for info in model_methods.values() if info["on"] and info["quality"] is not None]
    model_names = [COMPONENT_LABELS.get(m, m) for m in model_methods]
    if not model_methods:
        quality = None
    elif qualities_on:
        quality = quality_assessment(max(qualities_on), model_names[0] if len(model_names) == 1 else "Mô hình tốt nhất")
    else:
        best = max((i["quality"] for i in model_methods.values() if i["quality"] is not None), default=None)
        subject = (
            f"{model_names[0]} không hơn cách đoán toàn lớp đông nhất"
            if len(model_names) == 1
            else "Cả các mô hình học máy đều không hơn cách đoán toàn lớp đông nhất"
        )
        quality = {
            "level": "none",
            "excess": finite(best),
            "threshold": 0.0,
            "message": f"{subject}, nên kết quả chỉ dựa vào Mutual k-NN. Thử chọn lại cột đặc trưng.",
        }

    first = (single or dist or ens).diagnostics  # n_rows_used, class_names... giống nhau giữa các phương pháp
    body = {
        "diagnostics": {
            "n_rows_total": first.n_rows_total,
            "n_rows_used": first.n_rows_used,
            "alpha": diag.alpha,
            "k": diag.k,
            "k_method": diag.k_method,
            "methods": {
                m: {
                    **info,
                    "quality": finite(info["quality"]),
                    "weight": finite(info["weight"]),
                    # Số dòng phương pháp tự gắn cờ tính cả các dòng trùng đã gộp (khớp bảng "Xem thêm").
                    "n_flagged_rows": len(per_method.get(m, [])),
                }
                for m, info in diag.methods.items()
            },
            "warnings": diag.warnings,
            "quality": quality,
            "class_names": first.class_names,
            "class_counts": first.class_counts,
        },
        "method_findings": per_method,
    }
    if single is not None:
        body["diagnostics"]["single"] = _single_diagnostics_json(single.diagnostics)
    if dist is not None:
        body["diagnostics"]["distance"] = _distance_diagnostics_json(dist.diagnostics)
    return body, findings


def _is_mostly_numeric(series, min_ratio: float = 0.9) -> bool:
    """Coi 1 cột là "đủ số" để làm candidate cho Feature Importance nếu ít
    nhất `min_ratio` (mặc định 90%) các ô KHÔNG RỖNG của nó ép được thành số.

    Cần lọc TRƯỚC khi đưa vào các bước huấn luyện, vì chúng yêu cầu MỌI cột
    đặc trưng đều phải là số TRÊN CÙNG 1 DÒNG mới tính dòng đó "dùng được" --
    nếu lỡ đưa nguyên 1 cột CHỮ (vd "workclass") vào, cột đó luôn luôn NaN
    sau khi ép số, khiến TOÀN BỘ dòng bị loại (0 dòng dùng được).
    """
    non_empty = series.astype(str).str.strip()
    non_empty = non_empty[non_empty != ""]
    if non_empty.empty:
        return False
    numeric = pd.to_numeric(non_empty, errors="coerce")
    return numeric.notna().mean() >= min_ratio


# =============================================================================
# XỬ LÝ CLASS NOISE (Bước "Xử lý" của nhánh Class Noise) -- CLAUDE.md mục 37.
#
# Mỗi dòng bị nghi sai nhãn có 3 cách xử lý:
#   keep       -- giữ nguyên (coi là báo nhầm)
#   remove_row -- xoá cả dòng (nhóm "Filtering" trong Gupta & Gupta 2019)
#   relabel    -- đổi nhãn sang `new_label` (nhóm "Polishing"): FE gửi nhãn gợi ý của
#                 thuật toán hoặc nhãn người dùng tự chọn trong các nhãn ĐÃ CÓ của cột
#
# Dùng CHUNG bản "đang làm việc" (WORKING_FILES) + lịch sử hoàn tác (HANDLING_HISTORY)
# với nhánh Attribute -- file gốc (UPLOADED_FILES) không bao giờ đổi. Từ nay các route
# /api/class-noise/detect cũng đọc BẢN ĐANG LÀM VIỆC (cách B: phát
# hiện lại sau khi xử lý thì chạy trên dữ liệu đã xử lý, giống nhánh Attribute).
# Chỉ đổi CỘT NHÃN hoặc xoá dòng; các cột đặc trưng KHÔNG bao giờ bị sửa (bước cap
# outlier + log của lúc detect chạy trên bản sao, không ghi ngược vào file).
# =============================================================================
CLASS_NOISE_ACTIONS = ("keep", "remove_row", "relabel")


def _class_source_info(file_id: str) -> dict:
    """Cho FE biết lần phát hiện/giảm cột này chạy trên dữ liệu nào: bản gốc hay bản đã
    xử lý (và bao nhiêu bước). Dựa vào lịch sử, không phải việc WORKING_FILES có tồn tại
    hay không (hoàn tác hết các bước thì bản đang làm việc lại giống hệt bản gốc)."""
    steps = len(HANDLING_HISTORY.get(file_id, []))
    current = _peek_working_df(file_id)
    original = UPLOADED_FILES.get(file_id)
    return {
        "is_processed": steps > 0,
        "history_steps": steps,
        "rows": 0 if current is None else len(current),
        "original_rows": 0 if original is None else len(original),
    }


def _label_counts(df, label_column: str) -> dict:
    return {str(k): int(v) for k, v in df[label_column].astype(str).value_counts().items()}


def _class_noise_state_payload(file_id: str, label_column: str) -> dict:
    """Phần trạng thái FE cần sau mỗi lần áp dụng/hoàn tác/về gốc."""
    current = _peek_working_df(file_id)
    return {
        "history": _history_payload(file_id),
        "source": _class_source_info(file_id),
        "label_counts": _label_counts(current, label_column) if label_column in current.columns else {},
    }


@app.route("/api/class-noise/apply", methods=["POST"])
def class_noise_apply_api():
    """Áp dụng cách xử lý cho các dòng nghi sai nhãn (hoặc CHẠY THỬ).

    Payload: file_id, label_column, dry_run (tuỳ chọn), rows = [{row_number (1-based),
    action ∈ keep|remove_row|relabel, new_label (bắt buộc với relabel), expected_label
    (nhãn dòng đó lúc phát hiện, tuỳ chọn -- nếu nhãn hiện tại đã khác thì BỎ QUA dòng đó,
    tránh sửa nhầm dòng đã bị đổi ở lần xử lý trước)}].
    new_label phải là một nhãn ĐÃ CÓ trong cột nhãn (không cho gõ tự do: gõ sai chính tả sẽ
    âm thầm tạo ra một lớp mới).

    dry_run=true: tính đúng như thật trên bản sao, KHÔNG ghi gì (không tạo bản đang làm
    việc, không ghi lịch sử), chỉ trả tác động để FE hiện "Sẽ xoá N dòng, đổi nhãn M dòng"
    cho người dùng xác nhận.
    """
    payload = request.get_json() or {}
    owner_error = _require_file_owner(payload.get("file_id"))
    if owner_error:
        return owner_error
    with HANDLING_LOCK:
        return _class_noise_apply(payload)


def _class_noise_apply(payload: dict):
    file_id = payload.get("file_id")
    dry_run = _as_bool(payload.get("dry_run"))
    df = _peek_working_df(file_id) if dry_run else _get_working_df(file_id)
    if df is None:
        return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404

    label_column = payload.get("label_column")
    if not label_column or label_column not in df.columns:
        return jsonify({"error": f"Cột nhãn không tồn tại trong file: {label_column}"}), 400
    rows_payload = payload.get("rows")
    if not isinstance(rows_payload, list) or not rows_payload:
        return jsonify({"error": "Chưa chọn dòng nào để xử lý."}), 400

    labels = df[label_column].astype(str)
    valid_labels = {v for v in labels.unique() if v.strip() != ""}

    to_remove: list[int] = []
    to_relabel: dict[int, str] = {}
    seen: set[int] = set()
    skipped_rows: list[int] = []  # số dòng (1-based) bị bỏ qua vì đã xoá / nhãn đã đổi -> FE không đánh dấu "đã xử lý"
    kept = skipped_missing = skipped_stale = already_that_label = 0
    for item in rows_payload:
        try:
            idx = int(item["row_number"]) - 1
            action = item["action"]
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Mỗi dòng phải có row_number và action hợp lệ."}), 400
        if action not in CLASS_NOISE_ACTIONS:
            return jsonify({"error": f"Cách xử lý không hợp lệ: {action}"}), 400
        if idx in seen:
            return jsonify({"error": f"Dòng {idx + 1} bị chọn hai lần."}), 400
        seen.add(idx)

        if idx not in df.index:
            skipped_missing += 1  # dòng đã bị xoá từ lần xử lý trước
            skipped_rows.append(idx + 1)
            continue
        expected = item.get("expected_label")
        if expected is not None and labels.loc[idx] != str(expected):
            skipped_stale += 1  # nhãn đã đổi từ lúc phát hiện -> không sửa chồng lên
            skipped_rows.append(idx + 1)
            continue
        if action == "keep":
            kept += 1
        elif action == "remove_row":
            to_remove.append(idx)
        else:  # relabel
            new_label = item.get("new_label")
            if not isinstance(new_label, str) or new_label not in valid_labels:
                return jsonify(
                    {"error": f"Nhãn mới «{new_label}» không có trong cột nhãn (các nhãn hiện có: {', '.join(sorted(valid_labels))})."}
                ), 400
            if new_label == labels.loc[idx]:
                already_that_label += 1
            else:
                to_relabel[idx] = new_label

    # `df` KHÔNG bị sửa tại chỗ: đổi nhãn làm trên bản copy, xoá dòng bằng drop() (trả object
    # mới) -> dùng thẳng `df` làm snapshot hoàn tác được (xem HANDLING_HISTORY).
    new_df = df
    if to_relabel:
        new_df = df.copy()
        relabel_idx = list(to_relabel)
        new_df.loc[relabel_idx, label_column] = [to_relabel[i] for i in relabel_idx]
    if to_remove:
        new_df = new_df.drop(index=to_remove)

    directions: dict[str, int] = {}
    for i, new_label in to_relabel.items():
        key = f"{labels.loc[i]}→{new_label}"
        directions[key] = directions.get(key, 0) + 1
    removed_by_label: dict[str, int] = {}
    for i in to_remove:
        removed_by_label[labels.loc[i]] = removed_by_label.get(labels.loc[i], 0) + 1

    impact = {
        "rows_before": len(df),
        "rows_after": len(new_df),
        "rows_removed": len(to_remove),
        "labels_changed": len(to_relabel),
        "relabel_directions": directions,
        "removed_by_label": removed_by_label,
        "kept": kept,
        "skipped_missing": skipped_missing,
        "skipped_stale": skipped_stale,
        "skipped_rows": skipped_rows[:5000],
        "already_that_label": already_that_label,
        "label_counts_before": _label_counts(df, label_column),
        "label_counts_after": _label_counts(new_df, label_column),
    }

    if dry_run:
        return jsonify({"dry_run": True, **impact})

    # Chỉ ghi lịch sử khi bước này THẬT SỰ đổi dữ liệu (chọn "Giữ nguyên" hay xử lý dòng
    # đã bị xoá thì không có gì để hoàn tác).
    if to_remove or to_relabel:
        _record_history(
            file_id,
            {
                "group_key": "class_noise",
                "column": label_column,
                "noise_type": "class_noise",
                "actions": {
                    **({"remove_row": len(to_remove)} if to_remove else {}),
                    **({"relabel": len(to_relabel)} if to_relabel else {}),
                },
                "rows_removed": len(to_remove),
                "cells_changed": len(to_relabel),
                "relabel_directions": directions,
                "removed_by_label": removed_by_label,
                "rows_before": len(df),
                "rows_after": len(new_df),
            },
            snapshot_df=df,
        )
    WORKING_FILES[file_id] = new_df
    return jsonify({"dry_run": False, **impact, **_class_noise_state_payload(file_id, label_column)})


@app.route("/api/class-noise/undo", methods=["POST"])
def class_noise_undo_api():
    """Lùi 1 bước xử lý Class Noise (cùng cơ chế snapshot với nhánh Attribute)."""
    payload = request.get_json() or {}
    owner_error = _require_file_owner(payload.get("file_id"))
    if owner_error:
        return owner_error
    with HANDLING_LOCK:
        file_id = payload.get("file_id")
        label_column = payload.get("label_column")
        if file_id not in UPLOADED_FILES:
            return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404
        history = HANDLING_HISTORY.get(file_id, [])
        if not history:
            return jsonify({"error": "Chưa có bước xử lý nào để hoàn tác."}), 409
        last = history[-1]
        if last["snapshot"] is None:
            return jsonify(
                {
                    "error": (
                        "Không hoàn tác được bước này (bảng quá lớn, hoặc đã vượt quá "
                        f"{MAX_UNDO_STEPS} bước gần nhất). Hãy dùng \"Về dữ liệu gốc\"."
                    )
                }
            ), 409
        history.pop()
        WORKING_FILES[file_id] = last["snapshot"]
        return jsonify(_class_noise_state_payload(file_id, label_column))


@app.route("/api/class-noise/reset", methods=["POST"])
def class_noise_reset_api():
    """Bỏ mọi bước xử lý Class Noise, quay về đúng file đã upload (luôn dùng được)."""
    payload = request.get_json() or {}
    owner_error = _require_file_owner(payload.get("file_id"))
    if owner_error:
        return owner_error
    with HANDLING_LOCK:
        file_id = payload.get("file_id")
        label_column = payload.get("label_column")
        if UPLOADED_FILES.get(file_id) is None:
            return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404
        WORKING_FILES.pop(file_id, None)
        HANDLING_HISTORY.pop(file_id, None)
        return jsonify(_class_noise_state_payload(file_id, label_column))


@app.route("/api/export-working", methods=["POST"])
def export_working_api():
    """Nút "Xuất file CSV" ở bước Xử lý của Nhãn sai: đóng gói bản "đang làm việc"
    hiện tại (hoặc bản gốc nếu người dùng chưa xử lý gì) thành 1 download_id,
    rồi tải qua /api/download/<id>."""
    payload = request.get_json()
    file_id = payload.get("file_id")
    owner_error = _require_file_owner(file_id)
    if owner_error:
        return owner_error
    df = WORKING_FILES.get(file_id, UPLOADED_FILES.get(file_id))
    if df is None:
        return jsonify({"error": "file_id không tồn tại, hãy upload lại file"}), 404

    download_id = str(uuid.uuid4())
    CLEANED_FILES[download_id] = df
    DOWNLOAD_OWNERS[download_id] = session["user_id"]
    return jsonify({"final_row_count": len(df), "download_id": download_id})


@app.route("/api/download/<download_id>", methods=["GET"])
def download_cleaned_file(download_id: str):
    """Trả file CSV đã xử lý cho trình duyệt tải về, dựa trên download_id
    nhận được từ /api/export-working."""
    owner_error = _require_download_owner(download_id)
    if owner_error:
        return owner_error
    cleaned_df = CLEANED_FILES.get(download_id)
    if cleaned_df is None:
        return jsonify({"error": "download_id không tồn tại hoặc đã hết hạn"}), 404

    buffer = StringIO()
    cleaned_df.to_csv(buffer, index=False)
    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=spark_cleaned.csv"},
    )


# =============================================================================
# "Convert" -- 3 tool đổi ĐỊNH DẠNG file (đổi delimiter CSV, CSV<->JSON), KHÔNG
# liên quan gì tới detect/xử lý noise -- logic thật nằm ở converters/transform.py,
# 3 route dưới đây chỉ "phiên dịch" multipart/form-data <-> gọi hàm, giống triết
# lý app.py ở mọi route khác. CẢ 3 route đều @login_required (khác free tool
# công khai của trang tham khảo) -- và KHÔNG cần file_id/UPLOADED_FILES gì cả:
# xong trong ĐÚNG 1 request (đọc file/text -> convert -> trả kết quả luôn),
# không có bước "xem rồi xử lý tiếp" nhiều lượt như luồng Attribute/Class Noise.
# =============================================================================
_VALID_DELIMITERS = set(DELIMITER_LABELS.keys())


def _extract_convert_text(req) -> str:
    """Lấy nội dung văn bản cần convert -- chấp nhận file tải lên (field
    "file", tab FILE trên FE) HOẶC text dán tay (field "text", tab PASTE) --
    FE luôn gửi multipart/form-data cho cả 2 tab để route chỉ cần đọc 1 kiểu.
    utf-8-sig: tự bỏ BOM nếu Excel/Windows có thêm vào đầu file, không ảnh
    hưởng gì nếu file vốn không có BOM."""
    file = req.files.get("file")
    if file is not None and file.filename:
        try:
            return file.read().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ConversionError("File không phải văn bản UTF-8 hợp lệ")
    text = req.form.get("text", "")
    if text.strip():
        return text
    raise ConversionError("Thiếu file hoặc nội dung dán tay")


def _delimiter_param(form, field_name: str, allow_auto: bool) -> str:
    """Đọc 1 tham số delimiter từ form, validate CHẶT ở ranh giới API (route) --
    converters/transform.py không tự giới hạn delimiter là ký tự gì (nhận ký tự
    bất kỳ cũng chạy được), nhưng FE chỉ nên gửi đúng 1 trong 4 lựa chọn đã định
    nghĩa trước (xem DELIMITER_LABELS) -- validate ở đây để báo lỗi rõ ràng nếu
    có gì đó gửi sai, thay vì convert ra kết quả khó hiểu."""
    value = form.get(field_name, "auto" if allow_auto else ",")
    if allow_auto and value == "auto":
        return value
    if value not in _VALID_DELIMITERS:
        raise ConversionError(f"Giá trị '{field_name}' không hợp lệ")
    return value


# Số dòng DỮ LIỆU tối đa hiện ở các bảng xem trước của nhóm CHUYỂN ĐỔI (cả khung Đầu vào lẫn
# Kết quả). Phải KHỚP hằng số PREVIEW_ROWS trong frontend/workspace.js (khung Đầu vào được trình
# duyệt tự cắt theo số đó). Hai nhóm Tự động + Cần cấu hình KHÔNG còn bị cắt: trình duyệt đọc đủ
# dòng từ result_text rồi chia trang, các danh sách "Xem ..." và /inspect (include_all_rows) trả đủ
# dòng; `preview_rows` của chúng chỉ còn là dữ liệu phụ cho client cũ.
# Chỉ giới hạn việc HIỂN THỊ -- xử lý và file tải xuống luôn đủ toàn bộ dòng.
PREVIEW_DATA_ROWS = 100


def _csv_preview_rows(csv_text: str, delimiter: str, limit: int = PREVIEW_DATA_ROWS + 1) -> list:
    """Đọc trước tối đa `limit` dòng đầu (mặc định 1 header + PREVIEW_DATA_ROWS dòng
    dữ liệu) của 1 CSV text để trả cho FE hiện bảng xem trước -- tránh FE phải tự viết
    1 bộ phân tích CSV bằng JS (đúng quyết định kiến trúc đã chốt: mọi phân
    tích dữ liệu luôn làm ở backend thật, xem CLAUDE.md phần frontend/)."""
    reader = csv.reader(io.StringIO(csv_text), delimiter=delimiter)
    rows = []
    for i, row in enumerate(reader):
        if i >= limit:
            break
        rows.append(row)
    return rows


@app.route("/api/convert/delimiter", methods=["POST"])
@login_required
def convert_delimiter_api():
    """Tool 1: đổi delimiter của 1 file/đoạn CSV (vd ; -> ,)."""
    try:
        text = _extract_convert_text(request)
        from_delimiter = _delimiter_param(request.form, "from_delimiter", allow_auto=True)
        to_delimiter = _delimiter_param(request.form, "to_delimiter", allow_auto=False)
        result_text, used_from = convert_csv_delimiter(text, from_delimiter, to_delimiter)
    except ConversionError as exc:
        return jsonify({"error": str(exc)}), 400

    preview = _csv_preview_rows(result_text, to_delimiter)
    return jsonify(
        {
            "result_text": result_text,
            "used_from_delimiter": used_from,
            "row_count": result_text.count("\n") + (0 if result_text.endswith("\n") else 1),
            "preview_rows": preview,
        }
    )


@app.route("/api/convert/csv-to-json", methods=["POST"])
@login_required
def convert_csv_to_json_api():
    """Tool 2: CSV -> JSON."""
    try:
        text = _extract_convert_text(request)
        delimiter = _delimiter_param(request.form, "delimiter", allow_auto=True)
        result_text, used_delimiter = csv_text_to_json(
            text,
            has_header=_as_bool(request.form.get("has_header", "true")),
            delimiter=delimiter,
            as_array_of_arrays=request.form.get("shape") == "arrays",
            convert_types=_as_bool(request.form.get("convert_types", "true")),
            indent=_as_bool(request.form.get("indent", "true")),
        )
    except ConversionError as exc:
        return jsonify({"error": str(exc)}), 400

    # result_text luôn là JSON hợp lệ do chính json.dumps() ở converters/transform.py
    # sinh ra -- parse lại để đếm số record cho FE hiện số liệu, không phải đếm ký tự.
    parsed = json.loads(result_text)
    return jsonify(
        {
            "result_text": result_text,
            "used_delimiter": used_delimiter,
            "record_count": len(parsed) if isinstance(parsed, list) else 1,
        }
    )


@app.route("/api/convert/json-to-csv", methods=["POST"])
@login_required
def convert_json_to_csv_api():
    """Tool 3: JSON (array object hoặc JSON Lines) -> CSV."""
    try:
        text = _extract_convert_text(request)
        output_delimiter = _delimiter_param(request.form, "output_delimiter", allow_auto=False)
        result_text, columns = json_text_to_csv(text, output_delimiter)
    except ConversionError as exc:
        return jsonify({"error": str(exc)}), 400

    preview = _csv_preview_rows(result_text, output_delimiter)
    return jsonify(
        {
            "result_text": result_text,
            "columns": columns,
            "row_count": result_text.count("\n") + (0 if result_text.endswith("\n") else 1),
            "preview_rows": preview,
        }
    )


# =============================================================================
# Nhóm "Tự động" (Free Tools, noise-tools) -- các công cụ xử lý nhiễu KHÔNG cần
# cấu hình tay, đối lập với nhóm "Cần cấu hình" + Nhãn sai (luôn cần chọn
# cột/tham số trước khi phát hiện). Vận hành GIỐNG Convert File
# (@login_required, KHÔNG cần file_id/UPLOADED_FILES, xong trong ĐÚNG 1
# request) nhưng KHÁC ở chỗ cần hiểu DỮ LIỆU DẠNG BẢNG (trùng dòng, ô nào
# trống...) nên đọc bằng pandas qua load_data()/pd.read_csv() thay vì module
# csv/json chuẩn như converters/transform.py.
# =============================================================================


def _read_df_for_noise_tool(req) -> pd.DataFrame:
    """Đọc DataFrame từ request -- chấp nhận file tải lên (CSV/Excel, field
    "file") HOẶC CSV text dán tay (field "text"), giống 2 tab FILE/PASTE của
    khối Convert/Free Tools trong workspace.html. File tải lên được lưu TẠM rồi XOÁ NGAY sau khi đọc xong
    (khác /api/upload giữ nguyên file trong UPLOAD_DIR để dùng lại ở các
    bước sau) -- free tool chạy xong 1 lần là kết thúc, không cần giữ gì lại."""
    file = req.files.get("file")
    if file is not None and file.filename:
        temp_path = UPLOAD_DIR / f"_quicktool_{uuid.uuid4()}_{file.filename}"
        file.save(temp_path)
        try:
            return load_data(str(temp_path))
        except pd.errors.EmptyDataError:
            # File rỗng: pandas báo tiếng Anh "No columns to parse from file" -- đổi sang câu dễ hiểu.
            raise QuickToolError("File rỗng: không có tên cột hay dòng dữ liệu nào.")
        finally:
            temp_path.unlink(missing_ok=True)

    text = req.form.get("text", "")
    if text.strip():
        # Đọc CSV text dán tay bằng ĐÚNG tham số load_data() dùng cho CSV
        # (dtype=str, keep_default_na=False, na_filter=False) -- giữ nguyên
        # văn mọi giá trị, không để pandas tự suy đoán kiểu/NaN (xem lý do
        # gốc ở pipeline.py::load_data()).
        return pd.read_csv(StringIO(text), dtype=str, keep_default_na=False, na_filter=False)

    raise QuickToolError("Thiếu file hoặc nội dung dán tay")


def _noise_tool_response(result_df: pd.DataFrame, stats: dict, extra: Optional[dict] = None) -> Response:
    """Đóng gói kết quả giống các route /api/convert/* (result_text để tải
    về + preview_rows để FE hiện bảng), tái dùng _csv_preview_rows() đã có.
    `extra` = các field riêng của từng tool, gộp thêm vào response (vd Xoá dòng
    trùng gửi kèm `duplicate_preview`)."""
    buffer = StringIO()
    result_df.to_csv(buffer, index=False)
    result_text = buffer.getvalue()
    payload = {
        "result_text": result_text,
        "stats": stats,
        "preview_rows": _csv_preview_rows(result_text, ","),
    }
    if extra:
        payload.update(extra)
    return jsonify(payload)


@app.route("/api/noise-tools/normalize", methods=["POST"])
@login_required
def noise_tool_normalize():
    """Đọc đầu vào (file CSV/Excel hoặc text) bằng ĐÚNG bộ đọc mọi tool Free Tools dùng rồi trả lại CSV chuẩn, KHÔNG sửa gì
    (mọi ô giữ nguyên chữ gốc). Dùng cho nút "Bắt đầu lại từ gốc": trình duyệt giữ lại file gốc người dùng đã đưa vào, gửi lên đây
    để lấy lại bản CSV của dữ liệu GỐC (Excel không đọc được dạng chữ trong trình duyệt nên cần backend). Cùng shape response
    với các route noise-tools khác (result_text + preview_rows + stats)."""
    try:
        df = _read_df_for_noise_tool(request)
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc được file: {exc}"}), 400
    n = len(df)
    return _noise_tool_response(df, {"original_row_count": n, "final_row_count": n, "removed_row_count": 0, "cells_changed": 0})


@app.route("/api/noise-tools/remove-duplicates", methods=["POST"])
@login_required
def noise_tool_remove_duplicates():
    """Free Tool 1: Xoá dòng trùng -- subset_columns để trống = so trùng
    trên TOÀN BỘ cột. `ignore_case`/`ignore_whitespace` (MỚI) chỉ ảnh hưởng
    cách SO SÁNH 2 dòng, không đổi giá trị thật -- xem quick_tools.py."""
    try:
        df = _read_df_for_noise_tool(request)
        subset_raw = request.form.get("subset_columns", "").strip()
        subset_columns = [c.strip() for c in subset_raw.split(",") if c.strip()] or None
        keep = DuplicateKeep(request.form.get("keep", "first"))
        ignore_case = _as_bool(request.form.get("ignore_case", "false"))
        ignore_whitespace = _as_bool(request.form.get("ignore_whitespace", "false"))
        result_df, stats = quick_remove_duplicates(
            df, subset_columns, keep, ignore_case=ignore_case, ignore_whitespace=ignore_whitespace
        )
        # Danh sách các dòng thuộc nhóm trùng (cho nút "Xem các dòng trùng" ở FE) --
        # tính trên DỮ LIỆU ĐẦU VÀO với đúng cùng tuỳ chọn so sánh, nên khớp đúng
        # tập dòng vừa bị xoá.
        duplicate_preview = preview_duplicate_rows(
            df, subset_columns, keep,
            ignore_case=ignore_case, ignore_whitespace=ignore_whitespace,
            limit=len(df),  # ĐỦ mọi dòng trùng (trình duyệt chia trang), không cắt ở 100 dòng
        )
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    return _noise_tool_response(result_df, stats, {"duplicate_preview": duplicate_preview})


@app.route("/api/noise-tools/trim-whitespace", methods=["POST"])
@login_required
def noise_tool_trim_whitespace():
    """Free Tool 2: Cắt khoảng trắng thừa trên MỌI ô. `collapse_repeated`/
    `remove_zero_width` (MỚI) -- xem `_clean_whitespace_advanced()` trong
    quick_tools.py để biết mặc định bật/tắt của từng cái."""
    try:
        df = _read_df_for_noise_tool(request)
        collapse_repeated = _as_bool(request.form.get("collapse_repeated", "false"))
        remove_zero_width = _as_bool(request.form.get("remove_zero_width", "true"))
        result_df, stats = quick_trim_whitespace(
            df, collapse_repeated=collapse_repeated, remove_zero_width=remove_zero_width
        )
        # Danh sách các ô đã bị sửa (cho nút "Xem các ô đã sửa" ở FE) -- tính trên DỮ LIỆU ĐẦU
        # VÀO với đúng cùng 2 tuỳ chọn, nên khớp đúng tập ô vừa bị đổi.
        trim_preview = preview_trim_changes(
            df, collapse_repeated=collapse_repeated, remove_zero_width=remove_zero_width,
            limit=len(df),  # ĐỦ mọi dòng có ô đã sửa
        )
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    return _noise_tool_response(result_df, stats, {"trim_preview": trim_preview})


@app.route("/api/noise-tools/blanks", methods=["POST"])
@login_required
def noise_tool_blanks():
    """Free Tool 3: Ô trống -- GỘP 3 tool cũ (Xoá dòng trống + Điền/xoá ô trống + Thiếu giá trị nâng cao). Field:
    `column_actions` (JSON {cột: {dtype, action, fixed_value, cell_values}}, bỏ trống = không đụng cột nào; `cell_values`
    {số dòng gốc 1-based: giá trị} là giá trị RIÊNG từng ô của cách "fixed_value" = "Điền tay từng ô"), `remove_empty_rows`
    (mặc định true: xoá dòng mà MỌI cột đều trống), `remove_empty_columns` (mặc định false). Thứ tự xử lý và các cách xử lý
    hợp lệ theo kiểu cột: xem quick_tools.py (quick_handle_blanks)."""
    try:
        df = _read_df_for_noise_tool(request)
        raw = request.form.get("column_actions", "").strip()
        column_actions = {}
        if raw:
            try:
                column_actions = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise QuickToolError(f"column_actions không phải JSON hợp lệ: {exc}")
            if not isinstance(column_actions, dict):
                raise QuickToolError("column_actions phải là object {tên cột: {dtype, action, fixed_value}}")
        remove_empty_rows = _as_bool(request.form.get("remove_empty_rows", "true"))
        remove_empty_columns = _as_bool(request.form.get("remove_empty_columns", "false"))
        result_df, stats, outcome = quick_handle_blanks(
            df, column_actions, remove_empty_rows=remove_empty_rows, remove_empty_columns=remove_empty_columns
        )
        blank_preview = preview_blank_changes(df, outcome, limit=len(df))  # ĐỦ mọi dòng bị đụng tới
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    return _noise_tool_response(result_df, stats, {"blank_preview": blank_preview})


@app.route("/api/noise-tools/blank-rows", methods=["POST"])
@login_required
def noise_tool_blank_rows():
    """Danh sách các DÒNG (đủ mọi cột) có ô trống ở cột `column` -- cho bảng "Điền tay từng ô" của tool Ô trống. Cùng kiểu
    đầu vào các route noise-tools khác (file hoặc text); field `limit` (mặc định = số dòng xem trước, tối đa 500). Không ghi
    gì, chỉ đọc. Xem blank_rows_for_column()."""
    try:
        df = _read_df_for_noise_tool(request)
        try:
            limit = int(request.form.get("limit", PREVIEW_DATA_ROWS))
        except ValueError:
            raise QuickToolError("limit phải là số nguyên")
        data = blank_rows_for_column(df, request.form.get("column", ""), max(1, min(limit, 500)))
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc được file: {exc}"}), 400
    return jsonify(data)


def _format_column_types_from_request(df) -> dict:
    """Kiểu từng cột người dùng đã xác nhận/sửa (field `column_types`, JSON {cột: {dtype, date_format}}); thiếu thì tự đoán."""
    raw = request.form.get("column_types", "").strip()
    if not raw:
        return auto_column_types(df)
    try:
        column_types = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise QuickToolError(f"column_types không phải JSON hợp lệ: {exc}")
    if not isinstance(column_types, dict):
        raise QuickToolError("column_types phải là object {tên cột: {dtype, date_format}}")
    return column_types


@app.route("/api/noise-tools/format-noise", methods=["POST"])
@login_required
def noise_tool_format_noise():
    """Free Tool 5: Sai định dạng -- quét MỌI cột theo kiểu dữ liệu của từng cột. Field `column_types`
    (JSON {cột: {dtype, date_format}}) là kiểu người dùng đã xác nhận/sửa ở giao diện; thiếu field này
    thì backend tự đoán kiểu (auto_column_types). `action`: report (chỉ báo, mặc định) / clear_cell
    (để trống ô sai) / remove_row (xoá dòng có ô sai) / fix_manual (người dùng tự gõ giá trị đúng cho từng ô sai:
    field `cell_values` = JSON [{row, column, value}]) -- xem quick_tools.py."""
    try:
        df = _read_df_for_noise_tool(request)
        column_types = _format_column_types_from_request(df)
        action = request.form.get("action", "report")
        # Chọn cách xử lý THEO TỪNG CỘT: field `column_actions` = JSON {cột: cách}; không gửi thì cả bảng dùng chung `action`.
        column_actions = None
        raw_actions = request.form.get("column_actions", "").strip()
        if raw_actions:
            try:
                column_actions = json.loads(raw_actions)
            except json.JSONDecodeError as exc:
                raise QuickToolError(f"column_actions không phải JSON hợp lệ: {exc}")
            if not isinstance(column_actions, dict):
                raise QuickToolError("column_actions phải là object {tên cột: cách xử lý}")
        cell_values = None
        if request.form.get("cell_values", "").strip() or action == "fix_manual":
            try:
                cell_values = json.loads(request.form.get("cell_values", "") or "[]")
            except json.JSONDecodeError as exc:
                raise QuickToolError(f"cell_values không phải JSON hợp lệ: {exc}")
            if not isinstance(cell_values, list):
                raise QuickToolError("cell_values phải là danh sách {row, column, value}")
        mask = find_format_errors(df, column_types)
        result_df, stats = quick_fix_format_noise(df, mask, action, cell_values=cell_values, column_types=column_types, column_actions=column_actions)
        # Dòng bị xoá = có ô sai ở cột chọn "Xoá cả dòng" (giao diện gạch ngang dòng đó trong bảng Kết quả).
        remove_cols = [c for c in mask.columns if (column_actions or {}).get(str(c), action if column_actions is None else "report") == "remove_row"]
        remove_rows = mask[remove_cols].any(axis=1).to_numpy() if remove_cols else None
        format_preview = preview_format_errors(df, mask, limit=len(df), remove_rows=remove_rows)  # ĐỦ mọi dòng có ô sai
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    return _noise_tool_response(result_df, stats, {"format_preview": format_preview})


FORMAT_CELLS_LIMIT = 500  # số ô sai tối đa hiện trong bảng "Sửa tay từng ô" (phần còn lại không sửa tay được ở lượt này)


@app.route("/api/noise-tools/format-cells", methods=["POST"])
@login_required
def noise_tool_format_cells():
    """Danh sách TỪNG ô sai định dạng (theo kiểu cột đang chọn) cho bảng "Sửa tay từng ô". Chỉ đọc, không đổi / giữ gì.
    Form như /format-noise (file | text + column_types); tối đa FORMAT_CELLS_LIMIT ô, `total_cells` là tổng thật."""
    try:
        df = _read_df_for_noise_tool(request)
        column_types = _format_column_types_from_request(df)
        mask = find_format_errors(df, column_types)
        only = None
        raw_cols = request.form.get("columns", "").strip()  # chỉ lấy ô sai của các cột này (cột chọn «Sửa tay từng ô»)
        if raw_cols:
            try:
                only = json.loads(raw_cols)
            except json.JSONDecodeError as exc:
                raise QuickToolError(f"columns không phải JSON hợp lệ: {exc}")
            if not isinstance(only, list):
                raise QuickToolError("columns phải là danh sách tên cột")
        data = format_error_cells(df, mask, column_types, FORMAT_CELLS_LIMIT, only_columns=only)
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    return jsonify(data)


# ===========================================================================
# TOOL "CẦN CẤU HÌNH" (4 tool, giao diện Denoise): Ngoài khoảng / Giá trị
# bất thường / Không nhất quán / Rule liên cột. ("Sai định dạng" và "Thiếu giá
# trị nâng cao" đã chuyển sang nhóm Tự động -- route /api/noise-tools/format-noise
# và /api/noise-tools/blanks.) Vận hành GIỐNG 4 Free Tools ở trên (không file_id, xong
# trong 1 request, @login_required) nhưng KHÁC ở chỗ cần người dùng khai cột
# + tham số, nên chia 2 nhịp: mode="detect" (chỉ phát hiện, trả các dòng bị
# gắn cờ + danh sách cách xử lý hợp lệ) rồi mode="apply" (phát hiện lại trên
# cùng dữ liệu + áp dụng ĐÚNG 1 cách xử lý cho mọi ô bị gắn cờ, trả CSV kết
# quả). Lõi dùng lại NGUYÊN detect_noise()/apply_handling() (bảng quyết định
# kiểu cột × loại lỗi ở attribute_handling.py), không viết logic mới.
# ===========================================================================
CONFIG_TOOL_NOISE_TYPE = {
    "out-of-range": NoiseType.OUT_OF_RANGE,
    "outlier": NoiseType.OUTLIER,
    "inconsistent-category": NoiseType.INCONSISTENT_CATEGORY,
}
# Số dòng bị gắn cờ tối đa trả về cho FE hiện bảng (trình duyệt chia trang nên xem được đủ). Chỉ cắt khi cực lớn để response không phình
# quá mức (vd cột zero-inflated bị IQR gắn cờ gần hết cả file); bị cắt thì `truncated` = true và giao diện báo rõ. Áp dụng vẫn xử lý ĐỦ mọi dòng lỗi.
CONFIG_TOOL_FLAGGED_LIMIT = 100_000
CONFIG_TOOL_ROW_LIST_LIMIT = 300_000  # quá số dòng lỗi này thì không trả danh sách số dòng theo cột (tránh response quá nặng)
INSPECT_VALUE_CHIP_LIMIT = 30  # số giá trị chữ phổ biến nhất của mỗi cột category được trả cho "chip giá trị" (phần còn lại chỉ báo số lượng)


def _df_preview_rows(df: pd.DataFrame, limit: int = PREVIEW_DATA_ROWS) -> list:
    """Header + tối đa `limit` dòng đầu của DataFrame, dạng list[list[str]]
    (cùng shape với _csv_preview_rows()) để FE hiện bảng xem trước."""
    rows = [[str(c) for c in df.columns]]
    for values in df.head(limit).itertuples(index=False):
        rows.append(["" if v is None else str(v) for v in values])
    return rows


@app.route("/api/noise-tools/inspect", methods=["POST"])
@login_required
def noise_tool_inspect():
    """Đọc nhanh file/text vừa chọn: tên cột + kiểu dữ liệu đoán sẵn
    (guess_column_dtype(), cùng hàm /api/upload dùng) + 100 dòng xem trước
    (field `include_all_rows` = true thì trả ĐỦ mọi dòng, cho bảng xem trước chia trang của file vừa chọn).
    FE dùng để dựng dropdown chọn cột cho các tool cần cấu hình (kể cả file
    Excel mà trình duyệt không tự đọc được). Không giữ lại gì sau khi trả."""
    try:
        df = _read_df_for_noise_tool(request)
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc được file: {exc}"}), 400
    # Chỉ khi giao diện hỏi (tool Ô trống) mới đếm ô trống từng cột -- phải quét hết file nên không làm cho mọi lần đọc cột.
    blanks_info = blank_column_summary(df) if _as_bool(request.form.get("include_blanks", "false")) else {}
    guessed = {str(c): guess_column_dtype(df[c]) for c in df.columns}  # đoán 1 lần dùng cho cả 3 phần bên dưới
    # "Chip giá trị" của rule Biểu thức: chỉ cột được đoán là Nhóm (chữ có ít giá trị khác nhau), và chỉ khi giao diện hỏi (include_values).
    # Mỗi cột: {values: [{value, count}] (tối đa INSPECT_VALUE_CHIP_LIMIT giá trị phổ biến nhất), more: số giá trị khác không hiện}.
    column_values = {}
    if _as_bool(request.form.get("include_values", "false")):
        for c in df.columns:
            if guessed[str(c)] == "category":
                values, more = column_value_counts(df[c], INSPECT_VALUE_CHIP_LIMIT)
                if values:
                    column_values[str(c)] = {"values": values, "more": more}
    return jsonify(
        {
            **blanks_info,
            "columns": [str(c) for c in df.columns],
            "guessed_dtypes": guessed,
            # Khuôn ngày đoán sẵn cho các cột được đoán là "date" (tool Sai định dạng dùng để điền sẵn ô khuôn ngày).
            "guessed_date_formats": {
                str(c): guess_date_format(df[c]) or "%Y-%m-%d"
                for c in df.columns if guessed[str(c)] == "date"
            },
            "column_values": column_values,
            "row_count": int(len(df)),
            "preview_rows": _df_preview_rows(df, len(df) if _as_bool(request.form.get("include_all_rows", "false")) else PREVIEW_DATA_ROWS),
        }
    )


@app.route("/api/noise-tools/check-expression", methods=["POST"])
@login_required
def noise_tool_check_expression():
    """Kiểm tra NHANH một biểu thức (rule liên cột) trên dữ liệu hiện có để giao diện báo lỗi ngay khi người dùng đang gõ (ngừng gõ ~1s thì gọi),
    thay vì phải đợi bấm Phát hiện. Tính đúng như Phát hiện (cùng evaluate_expression) nên lỗi nào Phát hiện báo thì ở đây cũng báo: sai cú pháp, tên
    cột không có, sai kiểu (số + chữ), chữ trần gõ nhầm... NHƯNG không gắn cờ dòng nào, không đóng gói file, không giữ gì lại trên server.
    Biểu thức sai là trạng thái BÌNH THƯỜNG khi đang gõ dở nên trả HTTP 200 + ok=false; chỉ lỗi đọc file mới là 400.
    Form: file | text (như các route noise-tools khác) + expression + date_format + tolerance (bỏ trống = tự nhận / mặc định)."""
    try:
        df = _read_df_for_noise_tool(request)
    except QuickToolError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc được file: {exc}"}), 400
    expression = request.form.get("expression", "")
    date_format = request.form.get("date_format", "").strip() or None
    tolerance_text = request.form.get("tolerance", "").strip()
    try:
        tolerance = float(tolerance_text) if tolerance_text else None
    except ValueError:
        return jsonify({"ok": False, "error": "Sai số khi so bằng phải là một số"})
    try:
        result = evaluate_expression(df, expression, tolerance, date_format)
    except ExpressionError as exc:
        return jsonify({"ok": False, "error": str(exc)})
    # Cách đọc từng cột dùng trong biểu thức (Số / Ngày / Chữ) để FE hiện kèm dòng "hợp lệ" -- giúp người dùng thấy máy hiểu cột nào là kiểu gì.
    return jsonify({
        "ok": True,
        "columns": [{"name": c["name"], "type": c["type"], "date_format": c["date_format"]} for c in result.columns],
    })


def _parse_config_tool_payload(form) -> dict:
    """Field `config` là 1 chuỗi JSON (gửi kèm multipart cùng file/text):
    {tool, column, dtype, params{...}, rule{...}, action, fixed_value}."""
    raw = form.get("config", "")
    try:
        cfg = json.loads(raw) if raw else {}
    except json.JSONDecodeError as exc:
        raise QuickToolError(f"config không phải JSON hợp lệ: {exc}")
    tool = cfg.get("tool")
    if tool != "cross-rule" and tool not in CONFIG_TOOL_NOISE_TYPE:
        raise QuickToolError(f"Tool không hợp lệ: {tool}")
    return cfg


def _config_tool_items(cfg: dict) -> list:
    """Danh sách cấu hình theo CỘT của 1 lần chạy: field `items` (NHIỀU cột -- tool "Không nhất quán" dùng, mỗi phần tử
    {column, dtype, params}) hoặc chính `cfg` (đúng 1 cột -- cách gửi cũ của mọi tool theo cột, vẫn chạy y như trước)."""
    items = cfg.get("items")
    if items is None:
        return [cfg]
    if not isinstance(items, list) or not items or not all(isinstance(i, dict) for i in items):
        raise QuickToolError("items phải là danh sách có ít nhất 1 cột, mỗi phần tử là {column, dtype, params}")
    return items


def _cross_rules_from_config(item: dict, df: pd.DataFrame) -> list[CrossFieldRuleConfig]:
    """Đổi phần `rule` của tool Rule liên cột thành DANH SÁCH rule để chạy. Hầu hết kiểu chỉ ra đúng 1 rule.
    Riêng Phụ thuộc hàm: FE gửi `dependent_columns` (danh sách) = 1 cột xác định suy ra NHIỀU cột phụ thuộc (vd mã_nv → tên, ngày sinh,
    SĐT, CCCD). Tách thành từng rule 1 cột → 1 cột và dùng lại đúng hàm detect cũ cho từng rule, nên mỗi cột phụ thuộc được kiểm
    ĐỘC LẬP: dòng nào vi phạm ở cột nào thì chỉ cột đó (cộng cột xác định) bị tô. Không có `dependent_columns` thì chạy như cũ (1 rule).
    Cột nào không tồn tại / trùng cột xác định / chọn trùng thì báo lỗi rõ thay vì âm thầm trả "không vi phạm" (detect cũ bỏ qua lặng
    lẽ cột không tồn tại -> người dùng dễ tưởng dữ liệu sạch)."""
    if item.get("rule_type") != RuleType.FUNCTIONAL_DEPENDENCY.value or "dependent_columns" not in item:
        return [_cross_field_rule_from_json(item)]
    determinant = item.get("determinant_column")
    dependents = item.get("dependent_columns")
    if not isinstance(dependents, list) or not dependents or not all(isinstance(c, str) for c in dependents):
        raise QuickToolError("Chọn ít nhất 1 cột phụ thuộc")
    if determinant not in df.columns:
        raise QuickToolError(f"Cột xác định '{determinant}' không tồn tại trong file")
    seen = set()
    for dep in dependents:
        if dep not in df.columns:
            raise QuickToolError(f"Cột phụ thuộc '{dep}' không tồn tại trong file")
        if dep == determinant:
            raise QuickToolError(f"Cột phụ thuộc '{dep}' trùng với cột xác định")
        if dep in seen:
            raise QuickToolError(f"Cột phụ thuộc '{dep}' bị chọn nhiều lần")
        seen.add(dep)
    return [_cross_field_rule_from_json({**item, "dependent_column": dep}) for dep in dependents]


FD_ACTIONS = ["fix_to_majority", "remove_suspect_rows", "remove_row", "keep"]  # Phụ thuộc hàm: cách an toàn (không xoá) đứng trước


def _fd_analyses(df: pd.DataFrame, cross_rules: list) -> list:
    """Phân tích "ô nào nghi sai" cho từng rule con A -> Bi: [(rule, analyze_functional_dependency(df, rule)), ...]. Tính 1 LẦN rồi truyền cho
    _fd_cell_info (tô ô), _fd_plan (kế hoạch xử lý / xem trước) để detect và apply cùng 1 kết quả."""
    return [(rule, analyze_functional_dependency(df, rule)) for rule in cross_rules]


def _fd_plan(analyses: list) -> dict:
    """Kế hoạch cho 2 cách xử lý dựa trên phân tích (chỉ các nhóm "xác định được": kết luận cột phụ thuộc sai + có giá trị đa số rõ ràng):
      - fixes: {(row_index, cột): giá trị đa số} -- "Sửa về giá trị phổ biến nhất" ghi các ô lệch về giá trị đa số;
      - suspect_rows: tập dòng lệch số đông -- "Chỉ xoá dòng nghi sai" xoá đúng các dòng này;
      - unresolved_groups: số nhóm KHÔNG xác định được (hoà số lượng / có vẻ khác đối tượng nên nghi sai cột xác định / chưa có cột để so) --
        cả 2 cách đều để nguyên các nhóm này, người dùng tự xử lý.
    Mỗi rule con (mỗi cột phụ thuộc) tính riêng; 1 nhóm A xuất hiện ở nhiều rule con thì mỗi rule đếm 1 nhóm."""
    fixes: dict = {}
    suspect_rows: set = set()
    unresolved = 0
    for _rule, result in analyses:
        for group in result["groups"]:
            if group["suspect_rows"]:
                suspect_rows.update(group["suspect_rows"])
                for row_index in group["suspect_rows"]:
                    fixes[(row_index, group["column"])] = group["majority_value"]
            else:
                unresolved += 1
    return {"fixes": fixes, "suspect_rows": suspect_rows, "unresolved_groups": unresolved}


def _fd_cell_info(analyses: list) -> tuple[dict, dict]:
    """Phụ thuộc hàm: gộp phân tích "ô nào nghi sai" (analyze_functional_dependency) của từng rule con A -> Bi. Trả:
      - cells: {row_index: {flagged: ô nghi sai, ref: ô mốc so sánh, hint: [câu ngắn], notes: [câu giải thích]}} (1 dòng có thể dính nhiều rule);
      - summary: {determinant: tên cột A, rules: [{column: Bi, groups: số nhóm mâu thuẫn, determinant/dependent/unknown: số nhóm theo kết luận}]}.
    Ô nào đã bị rule nào đó coi là nghi sai thì không còn là "mốc" nữa (nghi sai thắng). Chỉ là gợi ý để hiển thị, không đổi dòng bị gắn cờ."""
    cells: dict = {}
    summary = {"determinant": analyses[0][0].determinant_column, "rules": []}
    for rule, result in analyses:
        for row_index, info in result["rows"].items():
            merged = cells.setdefault(row_index, {"flagged": set(), "ref": set(), "hint": [], "notes": []})
            merged["flagged"] |= info["flagged"]
            merged["ref"] |= info["ref"]
            merged["hint"] += [h for h in info["hint"] if h not in merged["hint"]]
            merged["notes"] += [n for n in info["notes"] if n not in merged["notes"]]
        verdicts = [g["verdict"] for g in result["groups"]]
        summary["rules"].append({
            "column": rule.dependent_column,
            "groups": len(verdicts),
            "determinant": verdicts.count("determinant"),
            "dependent": verdicts.count("dependent"),
            "unknown": verdicts.count("unknown"),
        })
    for info in cells.values():
        info["ref"] -= info["flagged"]
    return cells, summary


def _expression_info(df: pd.DataFrame, rule: CrossFieldRuleConfig) -> dict:
    """Rule "Biểu thức": báo cách bộ máy đã ĐỌC dữ liệu để người dùng tự kiểm tra, không âm thầm tin kết quả "0 lỗi". Gồm: mỗi cột được đọc thành kiểu
    gì (Số/Ngày/Chữ, khuôn ngày), có bao nhiêu ô trống / không đọc được; số dòng bị BỎ QUA vì không tính được (ô trống, sai kiểu, chia cho 0);
    cột Chữ bị so thứ tự (nhiều khả năng là ngày/số bị nhận nhầm). Tính lại biểu thức 1 lần nữa (vectơ hoá nên rất nhanh) thay vì lấy từ
    detect_noise() vì pipeline chỉ giữ danh sách dòng vi phạm."""
    if rule.rule_type == RuleType.IF_THEN:
        result = evaluate_conditional(df, rule.if_expression, rule.then_expression, rule.tolerance, rule.date_format)
        text = f"nếu {rule.if_expression} thì {rule.then_expression}"
    else:
        result = evaluate_expression(df, rule.expression, rule.tolerance, rule.date_format)
        text = rule.expression
    return {
        "expression": text,
        "total_rows": int(len(df)),
        "violating_rows": int(result.violations.sum()),
        "skipped_rows": int(result.unknown.sum()),
        "zero_division_rows": int(result.zero_division_rows),
        "columns": result.columns,
        "text_order_columns": result.text_order_columns,
    }


def _run_config_tool_detect(df: pd.DataFrame, cfg: dict):
    """Chạy detect cho 1 cấu hình (1 hoặc NHIỀU cột). Trả về (column_configs, cross_field_rules, findings, noise_key,
    column) -- column = tên cột nếu đúng 1 cột, None nếu là rule liên cột (noise cấp dòng) hoặc nhiều cột; route dùng
    `column_configs` rỗng để biết đó là rule."""
    tool = cfg["tool"]
    if tool == "cross-rule":
        rules = _cross_rules_from_config(cfg.get("rule") or {}, df)
        findings = detect_noise(df, [], cross_field_rules=rules)
        return [], rules, findings, f"rule:{rules[0].rule_type.value}", None

    noise_type = CONFIG_TOOL_NOISE_TYPE[tool]
    column_configs = []
    seen = set()
    for entry in _config_tool_items(cfg):
        column = entry.get("column")
        if not column or column not in df.columns:
            raise QuickToolError(f"Cột '{column}' không tồn tại trong file")
        if column in seen:
            raise QuickToolError(f"Cột '{column}' bị khai báo nhiều lần")
        seen.add(column)
        params = entry.get("params") or {}
        # Bỏ các tham số để trống ("" / None) để dataclass dùng giá trị mặc định.
        params = {k: v for k, v in params.items() if v not in ("", None)}
        if noise_type == NoiseType.OUTLIER and "outlier_rules" in params:
            params["outlier_rules"] = _checked_outlier_rules(column, params["outlier_rules"])
        else:
            params.pop("outlier_rules", None)  # chỉ tool Giá trị bất thường dùng danh sách phương pháp
        item = {"column": column, "dtype": entry.get("dtype") or "text", "noise_types": [noise_type.value], **params}
        column_configs.append(_config_from_json(item))
    findings = detect_noise(df, column_configs)
    return column_configs, [], findings, noise_type.value, (column_configs[0].column if len(column_configs) == 1 else None)


OUTLIER_METHOD_LABELS = {"iqr": "IQR", "zscore": "Z-score"}


def _checked_outlier_rules(column: str, raw) -> list[tuple[str, float]]:
    """Kiểm + đổi danh sách phương pháp outlier của 1 cột (FE gửi [{method, threshold}, ...]) thành list (phương pháp, ngưỡng).
    Phương pháp chỉ là "iqr" / "zscore", mỗi phương pháp khai tối đa 1 lần (2 ngưỡng IQR khác nhau trên cùng 1 cột không có
    nghĩa gì thêm), ngưỡng phải là số hữu hạn lớn hơn 0 (ngưỡng <= 0 làm gần như mọi ô thành outlier)."""
    if not isinstance(raw, list) or not raw:
        raise QuickToolError(f"Cột '{column}': chọn ít nhất 1 phương pháp (IQR hoặc Z-score)")
    rules: list[tuple[str, float]] = []
    seen = set()
    for entry in raw:
        method = entry.get("method") if isinstance(entry, dict) else None
        if method not in OUTLIER_METHOD_LABELS:
            raise QuickToolError(f"Cột '{column}': phương pháp phải là 'iqr' hoặc 'zscore', nhận được: {method}")
        label = OUTLIER_METHOD_LABELS[method]
        if method in seen:
            raise QuickToolError(f"Cột '{column}': phương pháp {label} bị khai nhiều lần")
        threshold = entry.get("threshold")
        # bool là con của int trong Python (True == 1) nên phải loại riêng, không để "true" lọt thành ngưỡng 1.
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not math.isfinite(threshold) or threshold <= 0:
            raise QuickToolError(f"Cột '{column}': ngưỡng của {label} phải là số lớn hơn 0, nhận được: {threshold}")
        seen.add(method)
        rules.append((method, float(threshold)))
    return rules


def _config_tool_actions(column_configs, noise_key) -> list[str]:
    """Danh sách cách xử lý hợp lệ: theo bảng kiểu cột × loại lỗi; rule liên
    cột chỉ có 2 lựa chọn (xoá dòng vi phạm / giữ nguyên, chỉ xem)."""
    if noise_key == f"rule:{RuleType.FUNCTIONAL_DEPENDENCY.value}":
        return FD_ACTIONS
    if not column_configs:
        return ["remove_row", "keep"]
    available = [a.value for a in get_available_actions(column_configs[0].dtype, NoiseType(noise_key))]
    # «Điền tay từng ô» (manual): tool Ngoài khoảng cho người dùng gõ giá trị riêng cho từng ô lỗi (xem phần apply bên dưới).
    if noise_key in (NoiseType.OUT_OF_RANGE.value, NoiseType.OUTLIER.value) and {"cap_to_range", "impute_mean"} & set(available):
        # Cột số mới có cách này (email / ngày / chữ thì không). Đặt sau «Điền giá trị cố định» nếu có, không thì ngay trước «Giữ nguyên».
        pos = available.index("fixed_value") + 1 if "fixed_value" in available else (available.index("keep") if "keep" in available else len(available))
        available.insert(pos, "manual")
    return available


def _checked_fixed_value(column: str, dtype: ColumnDType, value) -> str:
    """Kiểm tra giá trị cố định người dùng nhập có hợp kiểu cột không rồi trả về chuỗi sẽ ghi vào ô: cột Số nguyên phải là số
    nguyên, cột Số thực phải là số hữu hạn (cột số thì cắt khoảng trắng đầu/cuối); kiểu khác ghi nguyên văn. Trước đây không kiểm
    nên gõ chữ vào cột số vẫn bị ghi thẳng vào ô, biến ô lỗi thành ô sai kiểu.
    Cột Số thực dùng `float()` như chính bộ detect (cùng định nghĩa "là số") nhưng loại thêm 3 thứ `float()` vẫn nhận mà không
    nên ghi vào ô: "nan" (ô trông như số nhưng thực chất là ô thiếu), "inf" (lớn hơn mọi khoảng, lập tức bị gắn cờ lại) và "1_000"
    (dấu gạch dưới Python chấp nhận nhưng Excel/CSV khác không đọc được)."""
    text = str(value)
    if dtype == ColumnDType.INTEGER:
        if not INTEGER_RE.match(text.strip()):
            raise QuickToolError(f"Giá trị cố định của cột '{column}' (kiểu số nguyên) phải là số nguyên, nhận được: {text}")
        return text.strip()
    if dtype == ColumnDType.FLOAT:
        stripped = text.strip()
        try:
            is_number = math.isfinite(float(stripped)) and "_" not in stripped
        except ValueError:
            is_number = False
        if not is_number:
            raise QuickToolError(f"Giá trị cố định của cột '{column}' (kiểu số thực) phải là số, nhận được: {text}")
        return stripped
    return text


def _checked_manual_values(column: str, col_cfg, cell_values, findings, df, noise_key) -> dict:
    """Kiểm các giá trị người dùng gõ tay cho từng ô lỗi của cột `column` (cách «Điền tay từng ô» của tool Ngoài khoảng và Giá trị bất thường).
    `cell_values` = {số dòng gốc 1-based: giá trị}; ô để trống thì bỏ qua. Mỗi giá trị phải: nằm ở ô ĐANG bị gắn cờ của cột này,
    hợp kiểu cột, và nằm trong vùng bình thường, nếu không ô vừa sửa sẽ lại bị gắn cờ. Vùng bình thường lấy cùng công thức với
    «Kéo về biên» (`_resolve_cap_bounds`): Ngoài khoảng = min–max đã khai; Giá trị bất thường = biên IQR / Z-score của cột.
    Trả {chỉ số dòng 0-based: giá trị}."""
    if not isinstance(cell_values, dict):
        raise QuickToolError(f"Cột '{column}': chưa gõ giá trị cho ô nào.")
    flagged = {int(f.row_index) for f in findings if str(f.column) == column}
    lower, upper = _resolve_cap_bounds(df, column, NoiseType(noise_key), col_cfg)
    fmt = lambda v: "…" if v in (float("inf"), float("-inf")) else f"{v:.6g}"
    result = {}
    for key, value in cell_values.items():
        if value is None or str(value).strip() == "":
            continue
        try:
            row_index = int(key) - 1
        except (TypeError, ValueError):
            raise QuickToolError(f"Cột '{column}': số dòng '{key}' không hợp lệ.")
        if row_index not in flagged:
            raise QuickToolError(f"Cột '{column}': dòng {key} không phải ô đang bị gắn cờ.")
        text = _checked_fixed_value(column, col_cfg.dtype, value)
        number = float(text)
        if number < lower or number > upper:
            raise QuickToolError(f"Cột '{column}', dòng {key}: giá trị {text} vẫn nằm ngoài vùng bình thường ({fmt(lower)} đến {fmt(upper)}).")
        result[row_index] = text
    if not result:
        raise QuickToolError(f"Cột '{column}': chưa gõ giá trị cho ô nào.")
    return result


def _cells_changed_by_column(before: pd.DataFrame, after: pd.DataFrame, columns: list) -> dict:
    """Số ô bị sửa giá trị ở TỪNG cột trong `columns`, chỉ tính trên các dòng còn lại sau xử lý (cùng cách đếm với
    `_summarize_change`, nhưng cho nhiều cột một lượt)."""
    common = after.index.intersection(before.index)
    result = {}
    for column in columns:
        if column not in before.columns or column not in after.columns:
            result[column] = 0
            continue
        before_values = before.loc[common, column].fillna("").astype(str)
        after_values = after.loc[common, column].fillna("").astype(str)
        result[column] = int((before_values != after_values).sum())
    return result


def _change_preview(before: pd.DataFrame, after: pd.DataFrame) -> dict:
    """Việc tool «Cần cấu hình» vừa làm trên TỪNG dòng đầu vào, để giao diện đánh dấu cộng dồn (giống nhóm Tự động):
      rows / row_numbers -- header + các dòng bị đụng tới (bị xoá hoặc có ô đổi), giá trị GỐC; số dòng đầu vào 1-based;
      row_status         -- "remove" (dòng bị xoá) | "" (dòng chỉ bị sửa ô);
      cell_changed       -- True = ô đó đã đổi giá trị (cùng hình dạng với phần dữ liệu của `rows`);
      affected_row_count / shown_count -- tổng số dòng bị đụng tới và số dòng trả về (luôn bằng nhau, giữ cho giống các preview khác).
    Dòng được nhận ra theo chỉ số (apply_handling / drop không đánh lại chỉ số), vị trí = chỉ số đầu vào + 1."""
    header = [str(c) for c in before.columns]
    removed_mask = ~before.index.isin(after.index)
    common = before.index[~removed_mask]
    changed = pd.DataFrame(False, index=before.index, columns=before.columns)
    if len(common):
        b = before.loc[common].fillna("").astype(str)
        a = after.loc[common, before.columns].fillna("").astype(str)
        changed.loc[common] = (b != a).to_numpy()
    affected = removed_mask | changed.any(axis=1).to_numpy()
    positions = affected.nonzero()[0]
    raw = before.iloc[positions].fillna("").astype(str).values.tolist()
    return {
        "rows": [header] + raw,
        "row_numbers": [int(pos) + 1 for pos in positions],
        "row_status": ["remove" if removed_mask[pos] else "" for pos in positions],
        "cell_changed": changed.iloc[positions].to_numpy().tolist(),
        "affected_row_count": int(len(positions)),
        "shown_count": int(len(positions)),
    }


@app.route("/api/noise-tools/configured", methods=["POST"])
@login_required
def noise_tool_configured():
    mode = request.form.get("mode", "detect")
    try:
        cfg = _parse_config_tool_payload(request.form)
        df = _read_df_for_noise_tool(request)
        column_configs, cross_rules, findings, noise_key, _column = _run_config_tool_detect(df, cfg)
        actions = _config_tool_actions(column_configs, noise_key)

        if mode == "detect":
            # Gom cột bị gắn cờ theo từng dòng để FE tô màu đúng ô. Rule liên
            # cột ghi column dạng "a & b" (describe_rule()) -> tách ra từng cột.
            flagged: dict[int, set] = {}
            for f in findings:
                cols = flagged.setdefault(int(f.row_index), set())
                for part in str(f.column).split(" & "):
                    if part in df.columns:
                        cols.add(part)
            indices = sorted(flagged)
            # Phụ thuộc hàm: thay vì tô mọi ô A và B của cả nhóm mâu thuẫn, đoán ô nào nhiều khả năng sai (xem
            # analyze_functional_dependency): flagged = ô nghi sai (tô đậm), ref = ô mốc so sánh (tô nhạt), hint/notes = lý do.
            is_fd = noise_key == f"rule:{RuleType.FUNCTIONAL_DEPENDENCY.value}"
            fd_analyses = _fd_analyses(df, cross_rules) if is_fd else []
            fd_cells, fd_summary = _fd_cell_info(fd_analyses) if is_fd else ({}, None)
            rows = []
            shown_indices = indices[:CONFIG_TOOL_FLAGGED_LIMIT]
            # Lấy các dòng lỗi MỘT lần rồi duyệt (df.loc[i] từng dòng chậm cỡ chục giây khi có hàng chục nghìn dòng lỗi).
            for i, row_values in zip(shown_indices, df.loc[shown_indices].itertuples(index=False, name=None)):
                values = ["" if v is None else str(v) for v in row_values]
                entry = {"row_number": int(i) + 1, "cells": values, "flagged": sorted(flagged[i])}
                if i in fd_cells:
                    info = fd_cells[i]
                    entry.update(flagged=sorted(info["flagged"]), ref=sorted(info["ref"]), hint="; ".join(info["hint"]), notes=info["notes"])
                rows.append(entry)
            # Tổng hợp THEO TỪNG CỘT đã khai (theo đúng thứ tự khai): bao nhiêu ô lỗi, ở bao nhiêu dòng, cách xử lý hợp lệ.
            # Rule liên cột (không gắn với cột nào) thì danh sách này rỗng.
            findings_by_column: dict[str, list] = {}
            for f in findings:
                findings_by_column.setdefault(str(f.column), []).append(f)
            per_column = []
            for col_cfg in column_configs:
                col_findings = findings_by_column.get(col_cfg.column, [])
                entry = {
                    "column": col_cfg.column,
                    "findings_count": len(col_findings),
                    "flagged_rows_count": len({int(f.row_index) for f in col_findings}),
                    "available_actions": _config_tool_actions([col_cfg], noise_key),
                }
                # Số dòng (1-based) có ô lỗi ở cột này: FE lấy HỢP các cột đang chọn "Xoá dòng" để báo trước "Sẽ xoá N dòng (a → b)"
                # mà không phải gọi lại backend mỗi lần đổi ô chọn. Danh sách quá dài (file rất lớn) thì bỏ, FE tự nói là chưa tính trước được.
                if len(indices) <= CONFIG_TOOL_ROW_LIST_LIMIT:
                    entry["flagged_row_numbers"] = sorted({int(f.row_index) + 1 for f in col_findings})
                rules = col_cfg.get_outlier_rules() if noise_key == NoiseType.OUTLIER.value else []
                if len(rules) >= 2:
                    # Cột kiểm nhiều phương pháp: tách số ô mỗi phương pháp bắt được (tổng findings_count là HỢP nên không bằng
                    # tổng các phương pháp) + số ô cả 2 cùng bắt, để người dùng thấy mỗi phương pháp đóng góp bao nhiêu.
                    masks = [detect_outlier(df[col_cfg.column], replace(col_cfg, outlier_rules=[rule])) for rule in rules]
                    entry["methods"] = [
                        {"method": method, "threshold": threshold, "findings_count": int(mask.sum())}
                        for (method, threshold), mask in zip(rules, masks)
                    ]
                    if len(rules) == 2:
                        entry["both_count"] = int((masks[0] & masks[1]).sum())
                # Cảnh báo IQR suy biến (Q1 == Q3, vd cột 80% là số 0): IQR gắn cờ mọi giá trị khác -> giao diện báo người dùng trước khi
                # họ chọn cách xử lý. Chỉ cảnh báo khi cột thật sự có ô bị gắn cờ; không đổi kết quả detect.
                if col_findings and any(method == "iqr" for method, _t in rules):
                    degenerate = iqr_degenerate_info(df[col_cfg.column])
                    if degenerate:
                        iqr_threshold = next(t for m, t in rules if m == "iqr")
                        entry["warnings"] = [{"code": "iqr_zero", "method": "iqr", "threshold": iqr_threshold, **degenerate}]
                per_column.append(entry)
            payload = {
                    "mode": "detect",
                    "total_rows": int(len(df)),
                    "findings_count": len(findings),
                    "flagged_rows_count": len(indices),
                    "truncated": len(indices) > CONFIG_TOOL_FLAGGED_LIMIT,
                    "columns": [str(c) for c in df.columns],
                    "flagged_rows": rows,
                    "available_actions": actions,
                    "per_column": per_column,
            }
            if noise_key in (f"rule:{RuleType.EXPRESSION.value}", f"rule:{RuleType.IF_THEN.value}"):
                payload["expression_info"] = _expression_info(df, cross_rules[0])
            if fd_summary:
                payload["fd_analysis"] = fd_summary
                # Xem trước tác động của từng cách xử lý (FE hiện dưới ô chọn cách xử lý, không cần gọi lại backend).
                plan = _fd_plan(fd_analyses)
                payload["fd_plan"] = {
                    "fix_to_majority": {"cells": len(plan["fixes"]), "rows": 0},
                    "remove_suspect_rows": {"cells": 0, "rows": len(plan["suspect_rows"])},
                    "remove_row": {"cells": 0, "rows": len(indices)},
                    "unresolved_groups": plan["unresolved_groups"],
                }
            if len(cross_rules) > 1:
                # Rule liên cột tách thành nhiều rule con (Phụ thuộc hàm 1 -> nhiều cột): cho biết mỗi cột phụ thuộc có bao nhiêu dòng
                # vi phạm (số dòng, không phải ô: 1 rule con = 1 cột phụ thuộc), để người dùng thấy cột nào đang mâu thuẫn.
                rows_by_label: dict[str, set] = {}
                for f in findings:
                    rows_by_label.setdefault(str(f.column), set()).add(int(f.row_index))
                payload["rule_breakdown"] = [
                    {"column": r.dependent_column, "flagged_rows_count": len(rows_by_label.get(describe_rule(r), set()))}
                    for r in cross_rules
                ]
            if not findings:
                # Không có gì để sửa -> trả luôn CSV (không đổi) để FE vẫn nối
                # tiếp sang tool khác được mà không phải gọi "apply" rỗng.
                buffer = StringIO()
                df.to_csv(buffer, index=False)
                payload["result_text"] = buffer.getvalue()
            return jsonify(payload)

        # mode == "apply"
        per_column_result = None
        if not column_configs:
            # Rule liên cột: không đi qua apply_handling() (hàm xử lý theo CỘT),
            # chỉ có xoá thẳng các dòng vi phạm theo row_index.
            action = cfg.get("action") or ""
            fixed_value = cfg.get("fixed_value")
            if action not in actions:
                raise QuickToolError("Cách xử lý không hợp lệ cho kiểu cột / loại lỗi này")
            flagged_idx = sorted({int(f.row_index) for f in findings})
            unresolved_groups = None
            if action in ("fix_to_majority", "remove_suspect_rows"):
                # Chỉ đụng tới các nhóm "xác định được" (xem _fd_plan); nhóm còn lại giữ nguyên, báo số nhóm đó cho người dùng.
                plan = _fd_plan(_fd_analyses(df, cross_rules))
                unresolved_groups = plan["unresolved_groups"]
                if action == "fix_to_majority":
                    new_df = df.copy()
                    for (row_index, column_name), value in plan["fixes"].items():
                        new_df.at[row_index, column_name] = value
                    rows_removed, cells_changed = 0, len(plan["fixes"])
                else:
                    new_df = df.drop(index=sorted(plan["suspect_rows"]))
                    rows_removed, cells_changed = _summarize_change(df, new_df, None)
            else:
                new_df = df.drop(index=flagged_idx) if action == "remove_row" else df
                rows_removed, cells_changed = _summarize_change(df, new_df, None)
            applied_actions = action
        else:
            # Theo cột: field `actions` = {tên cột: {action, fixed_value}} cho NHIỀU cột một lượt; không có thì dùng cách gửi
            # cũ (1 cột, action/fixed_value ở gốc config). Cột không có trong `actions` thì không bị đụng tới.
            requested = cfg.get("actions")
            if requested is None:
                requested = {column_configs[0].column: {"action": cfg.get("action"), "fixed_value": cfg.get("fixed_value")}}
            if not isinstance(requested, dict) or not requested:
                raise QuickToolError("Chưa chọn cách xử lý cho cột nào")
            config_by_column = {c.column: c for c in column_configs}
            choices = []
            manual_edits: dict[str, dict] = {}  # {cột: {chỉ số dòng: giá trị}} của cách «Điền tay từng ô»
            for col, spec in requested.items():
                if col not in config_by_column:
                    raise QuickToolError(f"Cột '{col}' không nằm trong cấu hình phát hiện")
                spec = spec or {}
                action = spec.get("action") or ""
                if action not in _config_tool_actions([config_by_column[col]], noise_key):
                    raise QuickToolError(f"Cách xử lý không hợp lệ cho kiểu cột / loại lỗi này (cột '{col}', cách '{action}')")
                if action == "manual":
                    manual_edits[col] = _checked_manual_values(col, config_by_column[col], spec.get("cell_values"), findings, df, noise_key)
                    continue
                fixed_value = spec.get("fixed_value")
                if action == "fixed_value":
                    if fixed_value is None or str(fixed_value).strip() == "":
                        raise QuickToolError(f"Chưa nhập giá trị cố định để điền vào cột '{col}'")
                    fixed_value = _checked_fixed_value(col, config_by_column[col].dtype, fixed_value)
                choices.append(HandlingChoice(column=col, noise_type=NoiseType(noise_key), action=HandlingAction(action), fixed_value=fixed_value))
            new_df = apply_handling(df, column_configs, findings, choices)[0] if choices else df.copy()
            # Điền tay: ghi từng giá trị đã kiểm vào đúng ô (dòng đã bị cột khác xoá thì bỏ qua).
            for col, edits in manual_edits.items():
                for row_index, value in edits.items():
                    if row_index in new_df.index:
                        new_df.at[row_index, col] = value
            rows_removed = len(df) - len(new_df)
            changed = _cells_changed_by_column(df, new_df, [c.column for c in choices] + list(manual_edits))
            cells_changed = sum(changed.values())
            findings_by_column = {}
            for f in findings:
                findings_by_column[str(f.column)] = findings_by_column.get(str(f.column), 0) + 1
            per_column_result = [
                {"column": c.column, "action": c.action.value, "findings_count": findings_by_column.get(c.column, 0), "cells_changed": changed[c.column]}
                for c in choices
            ] + [
                {"column": col, "action": "manual", "findings_count": findings_by_column.get(col, 0), "cells_changed": changed[col]}
                for col in manual_edits
            ]
            applied_actions = per_column_result[0]["action"] if len(per_column_result) == 1 else "multi"
        stats = {
            "original_row_count": int(len(df)),
            "final_row_count": int(len(new_df)),
            "removed_row_count": int(rows_removed),
            "cells_changed": int(cells_changed),
            "findings_count": len(findings),
            "action": applied_actions,
        }
        if not column_configs and unresolved_groups is not None:
            stats["unresolved_groups"] = int(unresolved_groups)
    except (QuickToolError, ExpressionError) as exc:  # ExpressionError đã có câu tiếng Việt chỉ rõ chỗ sai nên không thêm tiền tố
        return jsonify({"error": str(exc)}), 400
    except (ValueError, KeyError, TypeError, re.error) as exc:
        return jsonify({"error": f"Cấu hình không hợp lệ: {exc}"}), 400
    except Exception as exc:
        return jsonify({"error": f"Không đọc/xử lý được file: {exc}"}), 400
    if _as_bool(request.form.get("dry_run")):
        # CHẠY THỬ: đã tính xong kết quả thật ở trên (cùng đường chạy với Áp dụng nên số liệu khớp 100%) nhưng KHÔNG đóng gói CSV
        # trả về; FE dùng để hỏi xác nhận "Sẽ xoá N dòng (a → b)" trước khi gửi lệnh thật. Route này không giữ dữ liệu trên server
        # (mỗi request tự đọc lại đầu vào), nên chạy thử không để lại dấu vết nào.
        return jsonify({
            "dry_run": True,
            "rows_before": stats["original_row_count"],
            "rows_after": stats["final_row_count"],
            "rows_removed": stats["removed_row_count"],
            "cells_changed": stats["cells_changed"],
        })
    extra = {"change_preview": _change_preview(df, new_df)}
    if per_column_result is not None:
        extra["per_column"] = per_column_result
    return _noise_tool_response(new_df, stats, extra)


if __name__ == "__main__":
    # threaded=True: để request /api/class-noise/detect (có thể chạy TỚI VÀI
    # PHÚT với file lớn) không chặn luôn các request khác (vd health check
    # của frontend) trong lúc chờ -- Flask dev server mặc định xử lý tuần tự
    # từng request 1 nếu không bật tuỳ chọn này.
    # debug TẮT mặc định (25/11/2026): debug=True khiến server tự khởi động lại khi file .py đổi (mất hết dữ liệu
    # trong RAM) và, nếu server mở ra ngoài máy, trang lỗi debug của Flask có thể lộ mã nguồn / cho chạy lệnh từ xa.
    # Khi đang sửa code và muốn tự nạp lại: đặt biến môi trường SPARK_DEBUG=1 trước khi chạy `python3 app.py`.
    debug_mode = os.environ.get("SPARK_DEBUG", "").strip().lower() in ("1", "true", "yes")
    app.run(port=5000, debug=debug_mode, threaded=True)
