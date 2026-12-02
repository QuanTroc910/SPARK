"use strict";

/* ============================================================
   workspace-flow.js -- logic luồng "Nhãn sai" (Class Noise) 4 bước:
   Tải file -> Nhãn & đặc trưng -> Kết quả -> Xử lý. Chạy bên trong khối
   #section-class-noise của workspace.html.

   (Phần Attribute Noise 5 bước của giao diện cũ đã được gỡ khỏi file này:
   các lỗi theo cột nay do 3 nhóm tool trong workspace.js xử lý -- Tự động,
   Cần cấu hình, Chuyển đổi.)

   1. BỌC TRONG 1 HÀM (IIFE) -- workspace.js cũng khai báo `state`, `$`,
      `escapeHtml`... ở mức toàn cục; 2 file cùng nạp vào 1 trang mà cùng
      khai báo `const state` là trình duyệt báo lỗi "đã khai báo rồi". Bọc
      lại thì mọi biến ở đây là biến cục bộ, không đụng gì tới workspace.js.
   2. Phần đăng nhập/đăng ký/đăng xuất/hồ sơ và chấm tròn trạng thái backend
      ở header do workspace.js lo (#ws-auth, #section-profile).
   3. Lộ ra 1 "cửa" nhỏ `window.DenoiseFlow` để workspace.js gọi vào (nút
      «Nhãn sai» ở "Xong · xử lý tiếp bằng" chuyển dữ liệu sang đây).

   QUAN TRỌNG: file này KHÔNG có chế độ "phân tích cục bộ trong trình
   duyệt". Mọi detect/xử lý đều gọi backend Flask thật (class_noise/),
   backend chưa chạy thì báo rõ, không âm thầm tính bằng JS.
   ============================================================ */
(function () {

const API_BASE = ""; // cùng origin với Flask (Flask tự phục vụ frontend), xem CLAUDE.md

const $ = (id) => document.getElementById(id);

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
const escapeAttr = escapeHtml;
function debounce(fn, ms) {
  let t;
  return (...args) => {
    clearTimeout(t);
    t = setTimeout(() => fn(...args), ms);
  };
}
function setButtonLoading(button, isLoading, loadingText, normalText) {
  button.disabled = isLoading;
  button.textContent = isLoading ? loadingText : normalText;
}

// ====== State chung của trang (giống "state" trong React nhưng viết tay) ======
const state = {
  selectedFile: null,
  fileId: null,
  headers: [],
  // Kiểu dữ liệu backend đã đoán cho từng cột lúc upload ({ tên cột: "integer" | "float" | "category" | "text"... }):
  // chỉ dùng để khoá ô tick của cột chữ ở bước chọn đặc trưng (xem isClassFeatureUsable()).
  guessedDtypes: null,
  backendAvailable: false,
  currentStep: 1,
  maxReached: 1,

  // ---- Riêng cho luồng Nhãn sai (Class Noise) ----
  classLabelColumn: null,
  classFeatureColumns: new Set(),
  // Class Noise chỉ còn MỘT cách phát hiện: bộ kết hợp Confident Learning + Mutual k-NN (backend method
  // "combined"), nên không còn state "đang chọn phương pháp nào".
  classDiagnostics: null,
  // Báo cáo bước chuẩn bị chung (cột bị bỏ, dòng gộp/mâu thuẫn...) của lần phát hiện đang hiện.
  classPreprocess: null,
  // Danh sách KẾT HỢP (bảng chính, cũng là danh sách đưa sang bước Xử lý).
  classFindings: [],
  // Danh sách RIÊNG của từng phương pháp thành phần cho phần "Xem thêm": { single_learning: [...], distance_based: [...] }.
  classMethodFindings: {},
  // Phần "Xem thêm": mở/đóng (mặc định ĐÓNG) + trang hiện tại của từng danh sách riêng.
  classMoreOpen: false,
  classMorePages: {},
  classFindingsPage: 1,
  classFindingsPerPage: 20,
  classFindingsFilterText: "",
};

// ====== Stepper (4 bước: Tải file, Nhãn & đặc trưng, Kết quả, Xử lý) ======
function renderStepper() {
  document.querySelectorAll(".step").forEach((el, idx) => {
    const n = parseInt(el.dataset.step, 10);
    const complete = n < state.maxReached;
    const active = n === state.currentStep;
    const reachable = n <= state.maxReached;
    el.classList.toggle("is-complete", complete);
    el.classList.toggle("is-active", active);
    el.classList.toggle("is-reachable", reachable);
    // Số hiển thị = thứ tự ô trên thanh (1-4), không phải data-step nội bộ
    // (1,3,4,5 -- panel-2 không còn dùng trong giao diện Denoise).
    el.querySelector(".step-circle").textContent = complete && !active ? "✓" : String(idx + 1);
  });
}
function goStep(n) {
  if (n > state.maxReached) return;
  state.currentStep = n;
  document.querySelectorAll(".panel").forEach((p) => p.classList.remove("is-active"));
  $("panel-" + n).classList.add("is-active");
  // Rời bước Xử lý thì đóng hộp xác nhận đang mở: con số trong hộp chỉ đúng tại thời điểm tính,
  // quay lại sau đó có thể đã cũ.
  if (n !== 5) chDismissConfirm();
  // Luôn dựng lại nội dung mỗi lần VÀO bước 3/4/5, bất kể đi tới bằng cách nào (bấm "Tiếp tục"
  // hay bấm thẳng vào thanh bước phía trên), để không bao giờ hiện nội dung cũ của file khác.
  if (n === 3) {
    renderClassNoiseConfigForm();
    chRenderSourceNote();
  }
  if (n === 4 && state.classDiagnostics) renderClassResults();
  if (n === 5) renderClassHandling();
  renderStepper();
  window.scrollTo({ top: 0, behavior: "smooth" });
}
function unlockStep(n) {
  if (n > state.maxReached) state.maxReached = n;
  renderStepper();
}
$("stepper").addEventListener("click", (e) => {
  const el = e.target.closest(".step");
  if (!el) return;
  const n = parseInt(el.dataset.step, 10);
  if (n <= state.maxReached) goStep(n);
});

// ====== BƯỚC 1: kiểm tra backend + upload ======
function renderBackendStatus() {
  // Chấm tròn trạng thái ở header do workspace.js lo (checkBackendHealth()
  // bên đó) -- ở đây chỉ cập nhật dòng ghi chú dưới ô kéo-thả của Bước 1.
  const notice = $("upload-notice");
  // Kết nối bình thường thì không hiện gì; chỉ báo khi mất kết nối.
  notice.hidden = state.backendAvailable;
  notice.textContent = state.backendAvailable
    ? ""
    : `Không kết nối được backend. Hãy chạy "python3 app.py" rồi thử lại.`;
}
function updateUploadButtonState() {
  // Chỉ cần đã chọn file. Trước đây còn đòi state.backendAvailable (kiểm tra kết nối chờ tối đa 1,5 giây):
  // server chậm lúc mới bật thì nút bị khoá và phải chọn file lần 2. Mất kết nối thật thì bấm tải lên sẽ báo lỗi rõ.
  $("upload-btn").disabled = !state.selectedFile;
}
async function checkBackendHealth() {
  try {
    const ctrl = new AbortController();
    const t = setTimeout(() => ctrl.abort(), 1500);
    const res = await fetch(`${API_BASE}/`, { method: "GET", signal: ctrl.signal });
    clearTimeout(t);
    state.backendAvailable = !!res; // chỉ cần server phản hồi (kể cả 404) là coi như "đang chạy"
  } catch (err) {
    state.backendAvailable = false;
  }
  renderBackendStatus();
  updateUploadButtonState();
}

const dropzone = $("dropzone");
const fileInput = $("file-input");
dropzone.addEventListener("dragover", (e) => {
  e.preventDefault();
  dropzone.classList.add("is-dragover");
});
dropzone.addEventListener("dragleave", () => dropzone.classList.remove("is-dragover"));
dropzone.addEventListener("drop", (e) => {
  e.preventDefault();
  dropzone.classList.remove("is-dragover");
  if (e.dataTransfer.files.length > 0) handleFileSelected(e.dataTransfer.files[0]);
});
fileInput.addEventListener("change", () => {
  if (fileInput.files.length > 0) handleFileSelected(fileInput.files[0]);
});

const MAX_UPLOAD_BYTES = 50 * 1024 * 1024; // khớp MAX_UPLOAD_MB ở app.py
function handleFileSelected(file) {
  if (file.size > MAX_UPLOAD_BYTES) {
    setStatusMessage($("upload-status"), `File quá lớn (${(file.size / 1048576).toFixed(1)} MB): tối đa 50 MB.`, "error");
    return;
  }
  state.selectedFile = file;
  $("dropzone-idle").hidden = true;
  $("dropzone-file").hidden = false;
  $("file-name-text").textContent = file.name;
  $("file-meta-text").textContent = `${(file.size / 1024).toFixed(1)} KB`;
  checkBackendHealth(); // re-check phòng khi user vừa bật backend lên
  loadClassPreview(file); // hiện bảng xem trước dữ liệu như các tool khác
}

// ----- Xem trước dữ liệu ở Bước 1 (cùng cách các tool khác làm: workspace.js, cfInspect/showRawPreview) -----
// Nhờ backend đọc file (/api/noise-tools/inspect: dùng chung bộ đọc CSV/Excel với mọi tool nên cả Excel cũng xem được)
// rồi vẽ bảng bằng renderClassPreviewTable() bên dưới (KHÔNG dùng renderPreviewTable() của workspace.js: file này đã có 1 hàm
// cùng tên cho panel xem dữ liệu cũ, trong IIFE nên đè lên hàm kia). Chỉ để XEM -- tải lên thật vẫn qua /api/upload.
// classPreviewSeq: chọn file khác khi lần đọc trước chưa xong thì kết quả về muộn của file cũ bị bỏ.
let classPreviewSeq = 0;
// rows = [header, ...dòng], mọi ô là chuỗi. Cột đầu "Dòng" = số thứ tự 1,2,3... (cùng bảng xem trước của các tool khác).
function renderClassPreviewTable(table, rows) {
  const [header, ...body] = rows;
  table.innerHTML =
    "<thead><tr><th>Dòng</th>" + header.map((h) => `<th>${escapeHtml(h)}</th>`).join("") + "</tr></thead>" +
    "<tbody>" + body.map((row, i) => `<tr><td>${i + 1}</td>` + row.map((c) => `<td>${escapeHtml(c)}</td>`).join("") + "</tr>").join("") + "</tbody>";
}
function showClassPreview(label, dims, rows, note) {
  $("dropzone").hidden = true;
  $("class-raw-preview").hidden = false;
  $("class-raw-preview-label").textContent = label;
  $("class-raw-preview-dims").textContent = dims || "";
  const hasTable = !!(rows && rows.length);
  $("class-raw-preview-table-wrap").hidden = !hasTable;
  if (hasTable) renderClassPreviewTable($("class-raw-preview-table"), rows);
  else $("class-raw-preview-table").innerHTML = "";
  const noteEl = $("class-raw-preview-note");
  noteEl.hidden = !note;
  noteEl.textContent = note || "";
  noteEl.classList.toggle("is-only", !hasTable);
}
async function loadClassPreview(file) {
  const seq = ++classPreviewSeq;
  const sizeText = `${(file.size / 1024).toFixed(1)} KB`;
  showClassPreview(file.name, sizeText, null, "Đang đọc file…");
  const fd = new FormData();
  fd.append("file", file);
  let response, data;
  try {
    response = await fetch(`${API_BASE}/api/noise-tools/inspect`, { method: "POST", body: fd });
    data = await response.json();
  } catch (err) {
    if (seq === classPreviewSeq) showClassPreview(file.name, sizeText, null, "Không xem trước được file, nhưng vẫn tải lên được.");
    return;
  }
  if (seq !== classPreviewSeq) return;
  if (!response.ok) {
    showClassPreview(file.name, sizeText, null, data.error || "Không đọc được file.");
    return;
  }
  showClassPreview(file.name, `${data.row_count} dòng × ${data.columns.length} cột`, data.preview_rows, "");
}
// "↺ Đổi file": bỏ file đang chọn, trả lại ô kéo-thả. (Dữ liệu đã tải lên ở các bước sau không đổi cho tới khi tải file mới.)
$("class-change-file-btn").addEventListener("click", () => {
  classPreviewSeq++; // bỏ lần đọc đang chờ (nếu có)
  state.selectedFile = null;
  fileInput.value = "";
  $("class-raw-preview").hidden = true;
  $("dropzone").hidden = false;
  $("dropzone-idle").hidden = false;
  $("dropzone-file").hidden = true;
  setStatusMessage($("upload-status"), "", "");
  updateUploadButtonState();
});

$("upload-btn").addEventListener("click", async () => {
  const file = state.selectedFile;
  if (!file) return;

  setButtonLoading($("upload-btn"), true, "Đang tải lên…", "Tải lên & tiếp tục");

  const formData = new FormData();
  formData.append("file", file);

  let response;
  try {
    response = await fetch(`${API_BASE}/api/upload`, { method: "POST", body: formData });
  } catch (err) {
    setStatusMessage($("upload-status"), "Không gọi được backend. Kiểm tra xem python3 app.py có đang chạy không.", "error");
    setButtonLoading($("upload-btn"), false, "Đang tải lên…", "Tải lên & tiếp tục");
    return;
  }
  setButtonLoading($("upload-btn"), false, "Đang tải lên…", "Tải lên & tiếp tục");

  if (!response.ok) {
    let msg = "Tải lên thất bại, hãy kiểm tra lại file.";
    try { const err = await response.json(); if (err && err.error) msg = err.error; } catch (e) { /* giữ msg mặc định */ }
    setStatusMessage($("upload-status"), msg, "error");
    return;
  }

  const data = await response.json(); // { file_id, columns, row_count, guessed_dtypes }
  state.fileId = data.file_id;
  state.headers = data.columns;
  // guessed_dtypes: backend đã tự đoán kiểu dữ liệu hợp lý nhất cho từng cột dựa trên giá trị thật
  // (xem guess_column_dtype() trong attribute_noise/pipeline.py) -- dùng để khoá ô tick cột chữ.
  state.guessedDtypes = data.guessed_dtypes || {};
  // Upload file MỚI = bắt đầu lại từ đầu: phải xoá hết kết quả/lịch sử của file CŨ và KHOÁ lại
  // các bước phía sau (maxReached). Nếu không, bấm thẳng vào thanh bước 4/5 vẫn thấy danh sách
  // + lịch sử của file cũ, và bấm "Áp dụng" sẽ sửa nhầm lên dữ liệu file mới.
  state.maxReached = 1;

  // Reset TOÀN BỘ state riêng của Class Noise khi upload file MỚI -- nếu
  // không, cột đã tích (classFeatureColumns) hoặc cột nhãn (classLabelColumn)
  // của file CŨ sẽ sót lại nguyên vẹn (vd "V44" của bộ dữ liệu thầy) và bị
  // gửi nhầm lên server khi detect trên file MỚI, dù UI không hề hiện nó
  // trong danh sách (chỉ các cột của file mới mới được vẽ ra) -- nhẹ thì bị
  // chặn báo lỗi "cột không tồn tại", nặng hơn là ÂM THẦM dùng nhầm lựa chọn
  // cũ nếu 2 file tình cờ trùng tên cột, cho kết quả sai mà không ai biết.
  state.classLabelColumn = null;
  state.classFeatureColumns = new Set();
  state.classDiagnostics = null;
  state.classFindings = [];
  state.classMethodFindings = {};
  state.classMoreOpen = false;
  state.classMorePages = {};
  state.classFindingsPage = 1;
  state.classFindingsFilterText = "";
  chResetAll(); // file mới -> bỏ lựa chọn/lịch sử xử lý Class Noise của file cũ
  state.classPreprocess = null;

  setStatusMessage($("upload-status"), `Đã tải lên: ${data.row_count} dòng, ${data.columns.length} cột.`, "ok");
  // Sang thẳng bước chọn nhãn & đặc trưng (panel nội bộ số 3 = ô thứ 2 trên thanh).
  unlockStep(3);
  goStep(3);
});

// ---- Thông báo inline cho từng nhóm (thay cho alert() của trình duyệt) ----
// kind: "error" (chữ đỏ) | "ok" (chữ teal) | "" (mặc định, xám). Hiện ngay
// trong nhóm gây ra thông báo nên người dùng không phải đóng hộp thoại nào,
// và vẫn nhìn thấy bảng + dòng bị lỗi khi đọc.
function setStatusMessage(el, text, kind) {
  el.textContent = String(text == null ? "" : text).replace(/^(?:✅|⚠️?|❌)\s*/u, ""); // nhãn do CSS vẽ
  el.classList.toggle("is-error", kind === "error");
  el.classList.toggle("is-ok", kind === "ok");
}

// ================================================================
// LUỒNG NHÃN SAI (Class Noise): bước Nhãn & đặc trưng, Kết quả, Xử lý. Dùng file_id/headers đã có
// từ bước Tải file; cấu hình chỉ gồm label_column + feature_columns, kết quả là diagnostics +
// danh sách dòng nghi sai nhãn. Gọi backend thật qua /api/class-noise/detect (class_noise/),
// không tính toán gì ở JS -- đúng nguyên tắc chung của toàn trang.
// ================================================================

// ---- Bước 2: chọn nhãn + đặc trưng ----
// Tên ngắn của từng phương pháp thành phần của bộ kết hợp (phần "Xem thêm").
const CLASS_METHOD_SHORT = {
  single_learning: "Confident Learning",
  distance_based: "Mutual k-NN",
};

function renderClassNoiseConfigForm() {
  const labelSelect = $("class-label-select");
  labelSelect.innerHTML = state.headers
    .map((h) => `<option value="${escapeAttr(h)}">${escapeHtml(h)}</option>`)
    .join("");
  // Mặc định chọn CỘT CUỐI làm nhãn -- quy ước phổ biến của nhiều bộ dữ
  // liệu phân loại (label thường là cột cuối cùng), người dùng đổi lại
  // được ngay nếu file của họ không theo quy ước này.
  if (!state.classLabelColumn || !state.headers.includes(state.classLabelColumn)) {
    state.classLabelColumn = state.headers[state.headers.length - 1];
  }
  labelSelect.value = state.classLabelColumn;
  renderClassFeatureList();
}

function renderClassFeatureList() {
  const wrap = $("class-feature-list");
  const label = state.classLabelColumn;
  const candidates = state.headers.filter((h) => h !== label);
  if (!candidates.length) {
    wrap.innerHTML = `<p class="empty-state">File chỉ có 1 cột, không còn cột nào để làm đặc trưng.</p>`;
    return;
  }
  wrap.innerHTML = candidates
    .map((h) => {
      // Cột chữ chưa hỗ trợ làm đặc trưng (không mã hoá One-Hot, xem CLAUDE.md mục 35): khoá ô tick + ghi chú,
      // để người dùng khỏi tick rồi mới bị backend báo lỗi.
      if (!isClassFeatureUsable(h)) {
        state.classFeatureColumns.delete(h);
        return `<label class="switch-row"><input type="checkbox" data-feature="${escapeAttr(h)}" disabled/> <span class="mono">${escapeHtml(h)}</span> <span class="hint-note">cột chữ, chưa hỗ trợ</span></label>`;
      }
      const checked = state.classFeatureColumns.has(h);
      return `<label class="switch-row"><input type="checkbox" data-feature="${escapeAttr(h)}" ${checked ? "checked" : ""}/> <span class="mono">${escapeHtml(h)}</span></label>`;
    })
    .join("");
}
// Cột đặc trưng Class Noise chỉ nhận cột SỐ. Dựa trên kiểu backend đã đoán lúc upload (guessed_dtypes): chữ/nhóm/email/ngày thì không dùng được.
function isClassFeatureUsable(h) {
  const dtype = state.guessedDtypes ? (state.guessedDtypes[h] || "text") : "integer";
  return !["category", "text", "email", "date"].includes(dtype);
}

$("class-label-select").addEventListener("change", (e) => {
  state.classLabelColumn = e.target.value;
  state.classFeatureColumns.delete(e.target.value); // nhãn không được trùng đặc trưng
  renderClassFeatureList();
});

// Nút "Tích tất cả"/"Bỏ tích tất cả" -- tiện cho file nhiều cột (vd Credit
// Card Fraud 29 cột), đỡ phải bấm từng ô 1 như trước.
$("class-feature-select-all").addEventListener("click", () => {
  state.headers.filter((h) => h !== state.classLabelColumn && isClassFeatureUsable(h)).forEach((h) => state.classFeatureColumns.add(h));
  renderClassFeatureList();
});
$("class-feature-select-none").addEventListener("click", () => {
  state.classFeatureColumns.clear();
  renderClassFeatureList();
});

$("class-feature-list").addEventListener("change", (e) => {
  const h = e.target.dataset.feature;
  if (!h) return;
  if (e.target.checked) state.classFeatureColumns.add(h);
  else state.classFeatureColumns.delete(h);
});

// Chữ trên nút (cố định) và lời báo trong lúc chờ. Chạy ĐỒNG BỘ (không chạy nền, không thanh tiến độ).
const CLASS_DETECT_LABEL = "Phát hiện nhãn sai →";
const CLASS_DETECT_WAIT = "Đang chạy Mutual k-NN và Confident Learning, có thể mất vài phút với file lớn…";

$("class-detect-btn").addEventListener("click", async () => {
  const btn = $("class-detect-btn");
  const statusEl = $("class-detect-status");
  const featureColumns = Array.from(state.classFeatureColumns);

  if (!state.classLabelColumn) {
    alert("Hãy chọn cột nhãn.");
    return;
  }
  if (featureColumns.length === 0) {
    alert("Hãy chọn ít nhất 1 cột đặc trưng.");
    return;
  }

  setButtonLoading(btn, true, "Đang phát hiện...", CLASS_DETECT_LABEL);
  statusEl.textContent = CLASS_DETECT_WAIT;

  // Chỉ còn 1 cách phát hiện: bộ kết hợp. Không gửi k / alpha / n_estimators (backend dùng mặc định k = 5,
  // alpha = 0, n_estimators = 100). Bước chuẩn bị chung chạy ở backend: bỏ cột hằng / định danh / tương quan
  // (không dùng nhãn), giảm số cột bằng Boruta (luôn chạy, người dùng không chọn), gộp dòng trùng...
  const requestBody = {
    file_id: state.fileId,
    label_column: state.classLabelColumn,
    feature_columns: featureColumns,
    method: "combined",
  };

  let response;
  try {
    response = await fetch(`${API_BASE}/api/class-noise/detect`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(requestBody),
    });
  } catch (err) {
    alert("Không gọi được backend.");
    setButtonLoading(btn, false, "Đang phát hiện...", CLASS_DETECT_LABEL);
    statusEl.textContent = "";
    return;
  }
  setButtonLoading(btn, false, "Đang phát hiện...", CLASS_DETECT_LABEL);
  statusEl.textContent = "";

  if (!response.ok) {
    let message = "Phát hiện thất bại, kiểm tra console/backend log.";
    try {
      const errorData = await response.json();
      if (errorData.error) message = errorData.error;
    } catch (parseErr) {
      /* giữ message mặc định */
    }
    alert(message);
    return;
  }

  const data = await response.json();
  state.classDiagnostics = data.diagnostics;
  state.classPreprocess = data.preprocess || null;
  state.classFindings = data.findings;
  state.classMethodFindings = data.method_findings || {};
  state.classMoreOpen = false; // kết quả mới -> "Xem thêm" đóng lại, về trang 1
  state.classMorePages = {};
  state.classFindingsPage = 1;
  state.classFindingsFilterText = "";
  $("class-findings-search").value = "";
  chResetForNewFindings(); // danh sách nghi ngờ mới -> lựa chọn xử lý cũ không còn ứng với nó
  classHandling.source = data.source || null;

  unlockStep(4);
  goStep(4); // goStep() tự dựng kết quả (renderClassResults)
});

function renderClassResults() {
  const diag = state.classDiagnostics;
  if (!diag) return;
  renderClassSummary(diag);
  $("class-preprocess-card").hidden = true;   // thẻ báo cáo bước chuẩn bị đã bỏ khỏi giao diện (24/11/2026)
  renderClassFindingsTable();
  renderClassMore();
}

// ---- Tiện ích dùng chung ----
const classNum = (n) => Number(n).toLocaleString("vi-VN");
const classPct = (x, digits = 1) => `${(x * 100).toFixed(digits)}%`;

// Nhận xét độ tin cậy của backend (diag.quality, dựa trên MỨC VƯỢT MỐC): none (không hơn đoán bừa) -> đỏ;
// low (hơn rất ít) -> vàng; ok -> không cần cảnh báo.
function classQualityWarning(q) {
  return q && q.level !== "ok" ? { level: q.level === "none" ? "bad" : "warn", text: q.message } : null;
}
// Khung cảnh báo chung: đỏ nếu có cảnh báo mức "bad", vàng nếu chỉ có "warn", ẩn nếu rỗng.
function setClassWarnings(items) {
  const list = items.filter(Boolean);
  const card = $("class-warning-card");
  if (!list.length) {
    card.hidden = true;
    card.innerHTML = "";
    card.classList.remove("is-bad");
    return;
  }
  card.hidden = false;
  card.classList.toggle("is-bad", list.some((i) => i.level === "bad"));
  card.innerHTML = list.map((i) => `<p class="class-warn-line">${escapeHtml(i.text)}</p>`).join("");
}

// ---- Báo cáo bước chuẩn bị chung (cột nào bị bỏ vì luật gì, dòng bị loại/gộp, nhóm dòng mâu thuẫn) ----
const PREPROCESS_REASONS = {
  all_blank: "Toàn ô trống",
  not_numeric: "Cột chữ",
  mostly_blank: "Quá nhiều ô trống",
  constant: "Cột hằng",
  identifier: "Giống mã định danh",
  correlated: "Trùng thông tin với cột khác",
  label_reduction: "Giảm số cột (Boruta)",
};
function renderClassPreprocess() {
  const card = $("class-preprocess-card");
  const pp = state.classPreprocess;
  if (!pp) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  const dropped = pp.dropped_columns || [];
  const kept = pp.kept_columns || [];

  const lines = [
    `<strong>${classNum(pp.n_rows_input)}</strong> dòng → <strong>${classNum(pp.n_rows_final)}</strong> dòng đưa vào thuật toán · ` +
      `<strong>${kept.length}</strong> cột giữ lại, <strong>${dropped.length}</strong> cột bị bỏ`,
  ];
  if (pp.n_rows_blank_label) lines.push(`${classNum(pp.n_rows_blank_label)} dòng bị bỏ vì nhãn trống`);
  if (pp.n_rows_blank_feature) lines.push(`${classNum(pp.n_rows_blank_feature)} dòng bị bỏ vì còn ô trống ở các cột đã giữ`);
  if (pp.n_rows_merged_away) {
    lines.push(
      `${classNum(pp.n_rows_merged_away)} dòng trùng đặc trưng và cùng nhãn được gộp vào ${classNum(pp.n_duplicate_groups_merged)} dòng đại diện ` +
        "(dòng đại diện bị gắn cờ thì cả nhóm đều bị gắn cờ)"
    );
  }
  if (pp.n_conflict_groups) {
    lines.push(
      `<strong>${classNum(pp.n_conflict_groups)}</strong> nhóm dòng cùng đặc trưng nhưng khác nhãn (${classNum(pp.n_conflict_rows)} dòng, giữ nguyên để thuật toán xét)`
    );
  }

  const droppedTable = dropped.length
    ? `<div class="table-wrap"><table class="results-table">
        <thead><tr><th>Cột bị bỏ</th><th>Luật</th><th>Chi tiết</th></tr></thead>
        <tbody>${dropped
          .map(
            (d) =>
              `<tr><td class="mono">${escapeHtml(d.column)}</td><td>${escapeHtml(PREPROCESS_REASONS[d.reason] || d.reason)}</td><td>${escapeHtml(d.detail)}</td></tr>`
          )
          .join("")}</tbody></table></div>`
    : "";

  const groups = pp.conflict_groups || [];
  const conflictList = groups.length
    ? `<details class="class-conflict-details"><summary>Xem các nhóm mâu thuẫn (${groups.length}${pp.conflict_groups_total > groups.length ? ` đầu tiên trong ${classNum(pp.conflict_groups_total)}` : ""})</summary>
        <ul>${groups
          .map((g) => {
            const rows = g.rows.slice(0, 8).join(", ") + (g.rows.length > 8 ? `, … (${g.rows.length} dòng)` : "");
            const labels = Object.entries(g.labels)
              .map(([k, v]) => `«${escapeHtml(k)}» ×${v}`)
              .join(", ");
            return `<li>Dòng ${escapeHtml(rows)}: nhãn ${labels}</li>`;
          })
          .join("")}</ul></details>`
    : "";

  // Giảm số cột bằng Boruta (luôn chạy): giữ X / Y cột, liệt kê cột bị bỏ, số vòng.
  let reduction = "";
  const lr = pp.label_reduction;
  if (lr && lr.applied) {
    const total = lr.n_columns_in || (lr.kept.length + lr.rejected.length + (lr.tentative || []).length);
    const rejected = (lr.rejected || []).map((c) => `<span class="mono">${escapeHtml(c)}</span>`).join(", ");
    reduction = `<h4 class="sub-title">Giảm số cột (Boruta): giữ ${lr.kept.length} / ${total} cột</h4>
      <p class="class-prep-line">${lr.n_iter} vòng${lr.seconds != null ? `, ${lr.seconds} giây` : ""}.${
        rejected ? ` Cột bị bỏ vì không quan trọng hơn cột ngẫu nhiên: ${rejected}.` : " Không cột nào bị bỏ."
      }${(lr.tentative || []).length ? ` ${lr.tentative.length} cột chưa kết luận được vẫn được giữ.` : ""}</p>`;
  } else if (lr) {
    reduction = `<h4 class="sub-title">Giảm số cột (Boruta): không áp dụng được, giữ nguyên các cột</h4>`;
  }

  const warns = (pp.warnings || []).map((w) => `<p class="hint-note">${escapeHtml(w)}</p>`).join("");

  card.innerHTML = `
    <h3 class="sub-title">Bước chuẩn bị dữ liệu (dùng chung cho mọi phương pháp)</h3>
    ${lines.map((l) => `<p class="class-prep-line">${l}</p>`).join("")}
    ${droppedTable}
    ${conflictList}
    ${reduction}
    ${warns}`;
}

// ---- Phần chính: thẻ tóm tắt + khung cảnh báo ----
// Chỉ 2 thẻ (dòng dùng được, dòng nghi ngờ). Các chỉ số tin cậy của từng phương pháp (mức vượt mốc của Confident
// Learning, độ phủ của Mutual k-NN, trọng số...) nằm ở phần "Xem thêm" bên dưới danh sách.
function renderClassSummary(diag) {
  // Số cột có ích = số cột còn lại sau bước chuẩn bị (kể cả Boruta) / tổng cột đặc trưng đã chọn.
  const pp = state.classPreprocess;
  let colCard = "";
  if (pp && Array.isArray(pp.kept_columns)) {
    const kept = pp.kept_columns.length;
    const total = kept + (pp.dropped_columns || []).length;
    colCard = `
    <div class="stat-card">
      <span class="stat-value mono">${classNum(kept)}</span>
      <span class="stat-label">Cột có ích / ${classNum(total)} cột đã chọn</span>
    </div>`;
  }
  $("class-stats-grid").innerHTML = `
    <div class="stat-card">
      <span class="stat-value mono">${classNum(diag.n_rows_used)}</span>
      <span class="stat-label">Dòng dùng được / ${classNum(diag.n_rows_total)} tổng</span>
    </div>${colCard}
    <div class="stat-card stat-amber">
      <span class="stat-value mono">${classNum(state.classFindings.length)}</span>
      <span class="stat-label">Dòng nghi sai nhãn</span>
    </div>
  `;
  setClassWarnings([
    classQualityWarning(diag.quality),
    ...(diag.warnings || []).map((w) => ({ level: "warn", text: w })),
  ]);
}

// ---- Bảng danh sách kết hợp ----
function getFilteredClassFindings() {
  const text = state.classFindingsFilterText.trim().toLowerCase();
  if (!text) return state.classFindings;
  return state.classFindings.filter((f) =>
    `${f.row_number} ${f.recorded_label} ${f.suggested_label}`.toLowerCase().includes(text)
  );
}

// Tên cột của bảng danh sách kết hợp (dùng cả ở bước Xử lý). Nhãn gợi ý = bỏ phiếu có trọng số giữa các phương
// pháp đang dùng; độ tin cậy (tên hiển thị) = điểm kết hợp = trung bình có trọng số hạng phần trăm của các phương pháp.
const CLASS_COLUMN_LABELS = { suggested: "Nhãn gợi ý", score: "Độ tin cậy" };

// Số dòng hiển thị kèm ghi chú nếu dòng này là bản trùng của 1 dòng đại diện đã bị gắn cờ (bước chuẩn bị đã gộp).
function classRowCell(f) {
  return f.duplicate_of ? `${f.row_number} <span class="hint-note">trùng dòng ${f.duplicate_of}</span>` : `${f.row_number}`;
}
function renderClassFindingsTable() {
  const all = getFilteredClassFindings();
  const perPage = state.classFindingsPerPage;
  const totalPages = Math.max(1, Math.ceil(all.length / perPage));
  state.classFindingsPage = Math.min(state.classFindingsPage, totalPages);
  const start = (state.classFindingsPage - 1) * perPage;
  const pageRows = all.slice(start, start + perPage);

  const table = $("class-findings-table");
  const headHtml = `<thead><tr><th>Dòng</th><th>Nhãn ghi</th><th>${CLASS_COLUMN_LABELS.suggested}</th><th>${CLASS_COLUMN_LABELS.score}</th></tr></thead>`;
  if (!pageRows.length) {
    const empty = state.classFindings.length ? "Không có dòng nào khớp." : "Không phát hiện dòng nào nghi sai nhãn.";
    table.innerHTML = `${headHtml}<tbody><tr><td colspan="4" class="empty-cell">${empty}</td></tr></tbody>`;
  } else {
    table.innerHTML = `${headHtml}<tbody>${pageRows
      .map((f) => {
        return `<tr><td class="mono">${classRowCell(f)}</td><td>${escapeHtml(f.recorded_label)}</td><td>${escapeHtml(f.suggested_label || "—")}</td><td class="mono">${f.score.toFixed(2)}</td></tr>`;
      })
      .join("")}</tbody>`;
  }

  const pag = $("class-findings-pagination");
  pag.hidden = totalPages <= 1;
  $("class-page-indicator").textContent = `Trang ${state.classFindingsPage}/${totalPages}`;
}

// ---- "Xem thêm" (mặc định ĐÓNG): mức tin cậy + danh sách RIÊNG của từng phương pháp ----
const CLASS_MORE_PER_PAGE = 10;
// Thứ tự hiện: Confident Learning trước, Mutual k-NN sau. Mỗi phương pháp có cách tính điểm nghi riêng.
const CLASS_MORE_METHODS = [
  { key: "single_learning", score: "Điểm nghi (1 − xác suất mô hình cho nhãn ghi)" },
  { key: "distance_based", score: "Điểm nghi (tỉ lệ láng giềng lẫn nhau khác nhãn)" },
];

// Bảng "Mức tin cậy": mỗi phương pháp một hàng -- chỉ số đo độ tin cậy, trọng số, đang dùng hay bị loại (+ lý do).
function classTrustTableHTML(diag) {
  const rows = CLASS_MORE_METHODS.filter(({ key }) => diag.methods && diag.methods[key])
    .map(({ key }) => {
      const m = diag.methods[key];
      let metric = "—";
      if (key === "single_learning" && diag.single) {
        metric = `Mức vượt mốc <strong>${m.quality === null || m.quality === undefined ? "—" : classPct(m.quality)}</strong>`;
      } else if (key === "distance_based" && diag.distance) {
        const d = diag.distance;
        metric = `Độ phủ <strong>${d.coverage === null || d.coverage === undefined ? "—" : classPct(d.coverage)}</strong>`;
      }
      const status = m.on
        ? `<strong>Đang dùng</strong>`
        : `<strong class="class-method-off">Bị loại</strong>`;
      return `<tr>
        <td>${escapeHtml(CLASS_METHOD_SHORT[key])}</td>
        <td class="class-reason-cell">${metric}</td>
        <td class="mono">${m.on && m.weight !== null && m.weight !== undefined ? m.weight.toFixed(2) : "—"}</td>
        <td class="class-reason-cell">${status}</td>
        <td class="mono">${classNum(m.n_flagged_rows !== undefined ? m.n_flagged_rows : m.n_flagged)}</td>
      </tr>`;
    })
    .join("");
  return `<section class="class-more-block">
    <h4 class="sub-title">Mức tin cậy</h4>
    <div class="table-wrap"><table class="results-table">
      <thead><tr><th>Phương pháp</th><th>Chỉ số tin cậy</th><th>Trọng số</th><th>Trạng thái</th><th>Tự gắn cờ</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
  </section>`;
}

// Danh sách riêng của 1 phương pháp: các dòng chính nó tự gắn cờ + điểm nghi của nó (phân trang).
function classMethodListHTML(def, diag) {
  const info = diag.methods && diag.methods[def.key];
  if (!info) return "";
  const list = state.classMethodFindings[def.key] || [];
  const totalPages = Math.max(1, Math.ceil(list.length / CLASS_MORE_PER_PAGE));
  const page = Math.min(Math.max(1, state.classMorePages[def.key] || 1), totalPages);
  state.classMorePages[def.key] = page;
  const start = (page - 1) * CLASS_MORE_PER_PAGE;
  const rows = list.slice(start, start + CLASS_MORE_PER_PAGE);
  const name = CLASS_METHOD_SHORT[def.key];

  const note = info.on
    ? ""
    : `<p class="hint-note">Phương pháp này bị loại khỏi bộ kết hợp (${escapeHtml(info.reason || "")}), danh sách chỉ để tham khảo.</p>`;
  const body = rows.length
    ? `<div class="table-wrap"><table class="results-table" data-more-table="${def.key}">
        <thead><tr><th>Dòng</th><th>Nhãn ghi</th><th>Nhãn gợi ý</th><th>${def.score}</th></tr></thead>
        <tbody>${rows
          .map(
            (f) =>
              `<tr><td class="mono">${classRowCell(f)}</td><td>${escapeHtml(f.recorded_label)}</td><td>${escapeHtml(f.suggested_label || "—")}</td><td class="mono">${f.score === null || f.score === undefined ? "—" : f.score.toFixed(4)}</td></tr>`
          )
          .join("")}</tbody>
      </table></div>`
    : `<p class="empty-state">${escapeHtml(name)} không tự gắn cờ dòng nào.</p>`;
  const pager =
    totalPages > 1
      ? `<div class="pagination">
          <button class="btn btn-ghost btn-small" type="button" data-more-page="${def.key}" data-dir="-1"${page <= 1 ? " disabled" : ""}>← Trước</button>
          <span class="mono">Trang ${page}/${totalPages}</span>
          <button class="btn btn-ghost btn-small" type="button" data-more-page="${def.key}" data-dir="1"${page >= totalPages ? " disabled" : ""}>Sau →</button>
        </div>`
      : "";
  return `<section class="class-more-block" data-more-method="${def.key}">
    <h4 class="sub-title">${escapeHtml(name)} · ${classNum(list.length)} dòng tự gắn cờ</h4>
    ${note}${body}${pager}
  </section>`;
}

function renderClassMore() {
  const btn = $("class-more-btn");
  const panel = $("class-more-panel");
  btn.setAttribute("aria-expanded", state.classMoreOpen ? "true" : "false");
  btn.textContent = state.classMoreOpen ? "Thu gọn ▴" : "Xem thêm ▾";
  panel.hidden = !state.classMoreOpen;
  const diag = state.classDiagnostics;
  if (!state.classMoreOpen || !diag) {
    panel.innerHTML = ""; // đóng thì không dựng gì (nhẹ khi danh sách rất dài)
    return;
  }
  panel.innerHTML = classTrustTableHTML(diag) + CLASS_MORE_METHODS.map((def) => classMethodListHTML(def, diag)).join("");
}
$("class-more-btn").addEventListener("click", () => {
  state.classMoreOpen = !state.classMoreOpen;
  renderClassMore();
});
$("class-more-panel").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-more-page]");
  if (!btn || btn.disabled) return;
  const key = btn.dataset.morePage;
  state.classMorePages[key] = (state.classMorePages[key] || 1) + parseInt(btn.dataset.dir, 10);
  renderClassMore();
});

$("class-findings-search").addEventListener(
  "input",
  debounce((e) => {
    state.classFindingsFilterText = e.target.value;
    state.classFindingsPage = 1;
    renderClassFindingsTable();
  }, 200)
);
$("class-page-prev").addEventListener("click", () => {
  if (state.classFindingsPage > 1) {
    state.classFindingsPage--;
    renderClassFindingsTable();
  }
});
$("class-page-next").addEventListener("click", () => {
  state.classFindingsPage++;
  renderClassFindingsTable();
});

$("class-goto-handling-btn").addEventListener("click", () => {
  unlockStep(5);
  goStep(5); // goStep() tự dựng bước Xử lý (renderClassHandling)
});

// ====== BƯỚC XỬ LÝ cho CLASS NOISE (CLAUDE.md mục 37) ======
// Mỗi dòng nghi sai nhãn có 3 cách: giữ nguyên / xoá dòng / sửa nhãn (theo gợi ý hoặc sang nhãn
// khác đã có). Người dùng chọn từng dòng hoặc gán HÀNG LOẠT theo hướng (nhãn ghi → gợi ý) +
// ngưỡng mức đáng ngờ; bấm Áp dụng thì chạy thử (dry_run), hỏi xác nhận, rồi mới ghi thật.
// Mọi hàm / biến của bước này đặt tiền tố `ch` / `classHandling` cho dễ tìm.
const classHandling = {
  plan: new Map(), // row_number -> { action: "keep" | "remove_row" | "relabel", newLabel }
  done: new Map(), // row_number -> { action, newLabel }: dòng đã áp dụng (trong lần phát hiện hiện tại)
  steps: [], // mỗi lần áp dụng có đổi dữ liệu: danh sách row_number (để hoàn tác trả dòng về "chưa xử lý")
  page: 1,
  perPage: 20,
  filterText: "",
  history: { entries: [], can_undo: false, undo_limit: 5 },
  source: null, // { is_processed, history_steps, rows, original_rows } từ lần phát hiện cuối
  busy: false,
  pendingRows: null, // payload + chữ ký lựa chọn của hộp xác nhận đang mở
};
const CH_RARE_SHARE = 0.05; // lớp chiếm dưới 5% số dòng coi là "lớp hiếm" -> cảnh báo riêng

const chNum = (n) => Number(n).toLocaleString("vi-VN");

function chResetAll() {
  classHandling.history = { entries: [], can_undo: false, undo_limit: 5 };
  classHandling.source = null;
  chResetForNewFindings();
}
// Phát hiện xong (danh sách nghi ngờ MỚI) -> lựa chọn cũ không còn ứng với danh sách nữa.
function chResetForNewFindings() {
  classHandling.plan = new Map();
  classHandling.done = new Map();
  classHandling.steps = [];
  classHandling.page = 1;
  classHandling.filterText = "";
  classHandling.pendingRows = null;
  $("ch-search").value = "";
  $("ch-bulk-min-score").value = "";
  $("ch-bulk-max-score").value = "";
  $("ch-bulk-action").value = "";
  $("ch-bulk-direction").value = ""; // danh sách mới -> bỏ lọc hướng cũ
  chDismissConfirm();
  setStatusMessage($("ch-status"), "", "");
  chRenderSourceNote();
}

$("class-back-to-results-btn").addEventListener("click", () => goStep(4));

// Dòng ghi chú ở bước chọn nhãn & đặc trưng: lần phát hiện kế tiếp sẽ chạy trên dữ liệu nào.
function chRenderSourceNote() {
  const el = $("class-source-note");
  const steps = classHandling.history.entries.length;
  if (steps === 0) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  el.hidden = false;
  el.textContent =
    `Đang chạy trên dữ liệu đã xử lý (${steps} bước). Muốn dùng file gốc: bước Xử lý → Về dữ liệu gốc.`;
}

function chClassNames() {
  return (state.classDiagnostics && state.classDiagnostics.class_names) || [];
}
const chDirectionKey = (f) => `${f.recorded_label} → ${f.suggested_label}`;
function chFindingByRow(rowNumber) {
  return state.classFindings.find((f) => f.row_number === rowNumber);
}

// ---- Thanh lịch sử ----
function chDescribeEntry(entry) {
  const effects = [];
  if (entry.rows_removed > 0) effects.push(`xoá ${chNum(entry.rows_removed)} dòng`);
  if (entry.cells_changed > 0) effects.push(`đổi nhãn ${chNum(entry.cells_changed)} dòng`);
  return `<strong>Nhãn «${escapeHtml(entry.column || "")}»</strong>: ${effects.join(", ")}`;
}
function chRenderHistory() {
  const h = classHandling.history;
  const list = $("ch-history-log");
  if (h.entries.length === 0) {
    list.innerHTML = "";
  } else {
    list.innerHTML = h.entries
      .slice()
      .reverse()
      .map((e, i) => {
        const note = e.undoable ? "" : ' <span class="history-actions">(không hoàn tác được)</span>';
        return `<li class="history-log-item${i === 0 ? " is-latest" : ""}">${chDescribeEntry(e)}${note}</li>`;
      })
      .join("");
  }
  $("ch-undo-btn").disabled = !h.can_undo || classHandling.busy;
  $("ch-reset-btn").disabled = h.entries.length === 0 || classHandling.busy;
  $("ch-history-hint").textContent = ""; // không còn chú thích "Hoàn tác tối đa N bước" (25/11/2026)
}

// ---- Gán hàng loạt ----
// Độ tin cậy hiển thị 2 chữ số lẻ; mọi so sánh theo khoảng dùng ĐÚNG giá trị đã làm tròn này để khớp với số người dùng thấy.
const chRoundScore = (x) => Math.round(x * 100) / 100;
// Khoảng độ tin cậy THẬT của danh sách (đã làm tròn 2 số lẻ). null nếu chưa có danh sách.
function chScoreRange() {
  const scores = state.classFindings.map((f) => f.score).filter((x) => Number.isFinite(x)).map(chRoundScore);
  if (!scores.length) return null;
  return { min: Math.min(...scores), max: Math.max(...scores) };
}
// Giá trị 1 ô "từ" / "đến" đã kẹp vào khoảng cho phép; null = bỏ trống (không giới hạn phía đó).
function chScoreBound(id) {
  const raw = $(id).value.trim();
  const range = chScoreRange();
  if (raw === "" || !range) return null;
  const n = Number(raw);
  if (!Number.isFinite(n)) return null;
  return Math.min(range.max, Math.max(range.min, n));
}
// Dòng có độ tin cậy (đã làm tròn) nằm trong khoảng [từ, đến] đang nhập không (bỏ trống = không giới hạn).
function chInScoreRange(f) {
  const lo = chScoreBound("ch-bulk-min-score");
  const hi = chScoreBound("ch-bulk-max-score");
  const r = chRoundScore(f.score);
  return (lo === null || r >= lo) && (hi === null || r <= hi);
}
// Nhóm dòng chưa xử lý khớp hướng đổi nhãn + khoảng độ tin cậy: là nhóm bảng bên dưới đang hiện và là nhóm nút "Gán" tác động.
function chBulkMatches() {
  return chFiltered().filter((f) => !classHandling.done.has(f.row_number));
}
function chRenderBulk() {
  const sel = $("ch-bulk-direction");
  const previous = sel.value;
  // Số trong ngoặc = số dòng của hướng đó trong cả danh sách, đúng bằng số dòng bảng bên dưới hiện khi chọn hướng này.
  const counts = new Map();
  state.classFindings.forEach((f) => counts.set(chDirectionKey(f), (counts.get(chDirectionKey(f)) || 0) + 1));
  sel.innerHTML =
    `<option value="">Tất cả (${chNum(state.classFindings.length)})</option>` +
    Array.from(counts.entries())
      .map(([k, n]) => `<option value="${escapeAttr(k)}">${escapeHtml(k)} (${chNum(n)})</option>`)
      .join("");
  if (counts.has(previous)) sel.value = previous;

  const range = chScoreRange();
  ["ch-bulk-min-score", "ch-bulk-max-score"].forEach((id, k) => {
    const input = $(id);
    if (range) {
      input.min = range.min.toFixed(2);
      input.max = range.max.toFixed(2);
      input.placeholder = (k === 0 ? range.min : range.max).toFixed(2);
    } else {
      input.removeAttribute("min");
      input.removeAttribute("max");
      input.placeholder = "";
    }
  });
  chRenderBulkInfo();
}
function chRenderBulkInfo() {
  const matches = chBulkMatches();
  const action = $("ch-bulk-action").value;
  $("ch-bulk-info").textContent = "";
  $("ch-bulk-assign-btn").disabled = classHandling.busy || !action || matches.length === 0;
}
// Đổi hướng -> bảng bên dưới chỉ hiện các dòng của hướng đó, về trang 1.
$("ch-bulk-direction").addEventListener("change", () => {
  classHandling.page = 1;
  chRenderTable();
  chRenderBulkInfo();
});
// Hai ô "Độ tin cậy từ ... đến ...": chỉ nhận số trong khoảng [nhỏ nhất, lớn nhất] của danh sách (chặn gõ e / + / -;
// gõ quá lớn thì kẹp ngay về mức lớn nhất; rời ô thì kẹp cả phía nhỏ). Bảng bên dưới lọc theo khoảng này ngay khi gõ.
function chOnScoreRangeChanged() {
  classHandling.page = 1;
  chRenderTable();
  chRenderBulkInfo();
}
["ch-bulk-min-score", "ch-bulk-max-score"].forEach((id) => {
  $(id).addEventListener("keydown", (e) => {
    if (["e", "E", "+", "-"].includes(e.key)) e.preventDefault();
  });
  $(id).addEventListener("input", () => {
    const range = chScoreRange();
    const input = $(id);
    if (range && input.value !== "" && Number(input.value) > range.max) input.value = String(range.max);
    chOnScoreRangeChanged();
  });
  $(id).addEventListener("change", () => {
    const from = $("ch-bulk-min-score");
    const to = $("ch-bulk-max-score");
    const clamped = chScoreBound(id);
    $(id).value = clamped === null ? "" : String(Number(clamped.toFixed(2)));
    // "từ" không được lớn hơn "đến": nếu lỡ ngược thì kéo ô còn lại về cùng giá trị.
    const lo = chScoreBound("ch-bulk-min-score");
    const hi = chScoreBound("ch-bulk-max-score");
    if (lo !== null && hi !== null && lo > hi) (id === "ch-bulk-min-score" ? to : from).value = $(id).value;
    chOnScoreRangeChanged();
  });
});
$("ch-bulk-action").addEventListener("change", chRenderBulkInfo);
$("ch-bulk-assign-btn").addEventListener("click", () => {
  if (classHandling.busy) return;
  const action = $("ch-bulk-action").value;
  const matches = chBulkMatches();
  if (!action || matches.length === 0) return;
  chDismissConfirm();
  // "Sửa nhãn theo gợi ý" bỏ qua dòng không có nhãn gợi ý (bộ kết hợp có thể không gợi ý được); đếm đúng số dòng THỰC SỰ gán.
  let assigned = 0;
  matches.forEach((f) => {
    if (action === "relabel_suggested") {
      if (!f.suggested_label) return;
      classHandling.plan.set(f.row_number, { action: "relabel", newLabel: f.suggested_label });
    } else classHandling.plan.set(f.row_number, { action, newLabel: null });
    assigned++;
  });
  const skipped = matches.length - assigned;
  const names = { keep: "Giữ nguyên", remove_row: "Xoá dòng", relabel_suggested: "Sửa nhãn theo gợi ý" };
  setStatusMessage(
    $("ch-status"),
    `Đã gán «${names[action]}» cho ${chNum(assigned)} dòng` +
      (skipped ? `, bỏ qua ${chNum(skipped)} dòng không có nhãn gợi ý` : "") +
      " (chưa áp dụng).",
    assigned ? "ok" : "error"
  );
  chRenderTable();
  chRenderSummary();
  chRenderBulkInfo();
});

// ---- Bảng từng dòng ----
// Bảng hiện các dòng của hướng đang chọn ở khung "Gán hàng loạt" (nếu có) và khớp ô tìm kiếm.
function chFiltered() {
  const dir = $("ch-bulk-direction").value;
  const text = classHandling.filterText.trim().toLowerCase();
  return state.classFindings.filter((f) => {
    if (dir && chDirectionKey(f) !== dir) return false;
    if (!chInScoreRange(f)) return false;
    return !text || `${f.row_number} ${f.recorded_label} ${f.suggested_label}`.toLowerCase().includes(text);
  });
}
function chRowOptions(f, current) {
  const val = current ? (current.action === "relabel" ? `relabel:${current.newLabel}` : current.action) : "";
  const opts = [
    ["", "— Chọn cách xử lý —"],
    ["keep", "Giữ nguyên"],
    ["remove_row", "Xoá dòng"],
  ];
  // Bộ kết hợp có thể không có nhãn gợi ý cho 1 dòng (suggested_label rỗng): khi đó chỉ còn các nhãn có sẵn bên dưới.
  if (f.suggested_label) opts.push([`relabel:${f.suggested_label}`, `Sửa thành «${f.suggested_label}» (gợi ý)`]);
  chClassNames()
    .filter((c) => c !== f.recorded_label && c !== f.suggested_label)
    .forEach((c) => opts.push([`relabel:${c}`, `Sửa thành «${c}»`]));
  return opts
    .map(([v, t]) => `<option value="${escapeAttr(v)}"${v === val ? " selected" : ""}>${escapeHtml(t)}</option>`)
    .join("");
}
function chDoneText(d) {
  if (d.action === "remove_row") return "Đã xoá dòng";
  if (d.action === "relabel") return `Đã đổi nhãn → «${escapeHtml(d.newLabel)}»`;
  return "Đã giữ nguyên";
}
function chRenderTable() {
  const all = chFiltered();
  const totalPages = Math.max(1, Math.ceil(all.length / classHandling.perPage));
  classHandling.page = Math.min(classHandling.page, totalPages);
  const start = (classHandling.page - 1) * classHandling.perPage;
  const pageRows = all.slice(start, start + classHandling.perPage);
  // STT = số thứ tự trong danh sách đang hiện (đếm tiếp qua các trang); "Dòng" = số dòng trong file.
  const head = `<thead><tr><th>STT</th><th>Dòng</th><th>Nhãn ghi</th><th>${CLASS_COLUMN_LABELS.suggested}</th><th>${CLASS_COLUMN_LABELS.score}</th><th>Cách xử lý</th></tr></thead>`;
  $("ch-list-title").textContent = state.classFindings.length ? `Dòng nghi ngờ (${chNum(all.length)})` : "Dòng nghi ngờ";
  if (!pageRows.length) {
    $("ch-table").innerHTML = `${head}<tbody><tr><td colspan="6" class="empty-cell">${
      state.classFindings.length ? "Không có dòng nào khớp." : "Chưa có danh sách nghi ngờ."
    }</td></tr></tbody>`;
  } else {
    $("ch-table").innerHTML =
      head +
      "<tbody>" +
      pageRows
        .map((f, i) => {
          const d = classHandling.done.get(f.row_number);
          const cell = d
            ? `<span class="status-text is-ok">${chDoneText(d)}</span>`
            : `<select class="select ch-row-action" data-row="${f.row_number}" aria-label="Cách xử lý dòng ${f.row_number}">${chRowOptions(f, classHandling.plan.get(f.row_number))}</select>`;
          return `<tr><td class="mono">${start + i + 1}</td><td class="mono">${classRowCell(f)}</td><td>${escapeHtml(f.recorded_label)}</td><td>${escapeHtml(f.suggested_label || "—")}</td><td class="mono">${f.score.toFixed(2)}</td><td>${cell}</td></tr>`;
        })
        .join("") +
      "</tbody>";
  }
  $("ch-pagination").hidden = totalPages <= 1;
  $("ch-page-indicator").textContent = `Trang ${classHandling.page}/${totalPages}`;
}
$("ch-table").addEventListener("change", (e) => {
  const sel = e.target.closest(".ch-row-action");
  if (!sel) return;
  if (classHandling.busy) {
    chRenderTable(); // đang chờ server: trả ô chọn về giá trị cũ
    return;
  }
  const rowNumber = parseInt(sel.dataset.row, 10);
  chDismissConfirm();
  const v = sel.value;
  if (v === "") classHandling.plan.delete(rowNumber);
  else if (v.startsWith("relabel:")) classHandling.plan.set(rowNumber, { action: "relabel", newLabel: v.slice("relabel:".length) });
  else classHandling.plan.set(rowNumber, { action: v, newLabel: null });
  chRenderSummary();
});
$("ch-search").addEventListener(
  "input",
  debounce((e) => {
    classHandling.filterText = e.target.value;
    classHandling.page = 1;
    chRenderTable();
  }, 200)
);
$("ch-page-prev").addEventListener("click", () => {
  if (classHandling.page > 1) {
    classHandling.page--;
    chRenderTable();
  }
});
$("ch-page-next").addEventListener("click", () => {
  classHandling.page++;
  chRenderTable();
});
$("ch-clear-plan-btn").addEventListener("click", () => {
  if (classHandling.busy) return;
  chDismissConfirm();
  classHandling.plan = new Map();
  chRenderTable();
  chRenderSummary();
  chRenderBulkInfo();
});

// ---- Tóm tắt + nút Áp dụng ----
function chPlanCounts() {
  const c = { remove: 0, relabel: 0, keep: 0 };
  classHandling.plan.forEach((p) => {
    if (p.action === "remove_row") c.remove++;
    else if (p.action === "relabel") c.relabel++;
    else c.keep++;
  });
  return c;
}
function chRenderSummary() {
  const chosen = classHandling.plan.size;
  // Không còn dòng tóm tắt "N dòng nghi ngờ / Chưa chọn dòng nào" (24/11/2026); chỉ giữ lời nhắc khi chưa có kết quả.
  $("ch-summary").textContent = state.classDiagnostics ? "" : "Chưa có kết quả phát hiện. Quay lại bước Kết quả.";
  $("ch-apply-btn").disabled = classHandling.busy || chosen === 0;
  $("ch-apply-btn").textContent = chosen ? `Áp dụng ${chNum(chosen)} dòng đã chọn` : "Áp dụng các dòng đã chọn";
  $("ch-clear-plan-btn").disabled = classHandling.busy || chosen === 0;
}
function renderClassHandling() {
  chDismissConfirm();
  chRenderHistory();
  chRenderBulk();
  chRenderTable();
  chRenderSummary();
  chRenderSourceNote();
}

// ---- Gọi server ----
async function chRequest(path, body) {
  const statusEl = $("ch-status");
  let response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file_id: state.fileId, label_column: state.classLabelColumn, ...body }),
    });
  } catch (err) {
    setStatusMessage(statusEl, "Không gọi được backend.", "error");
    return null;
  }
  let data = null;
  try {
    data = await response.json();
  } catch (err) {
    /* giữ null */
  }
  if (!response.ok) {
    setStatusMessage(statusEl, (data && data.error) || "Thao tác thất bại, kiểm tra console/backend log.", "error");
    return null;
  }
  return data;
}
// Mọi lệnh làm đổi dữ liệu chạy TUẦN TỰ (một lệnh đang chờ server thì các lệnh khác bị chặn).
async function chWithLock(task) {
  if (classHandling.busy) return undefined;
  classHandling.busy = true;
  $("panel-5-class").classList.add("is-busy");
  renderClassHandlingButtons();
  try {
    return await task();
  } finally {
    classHandling.busy = false;
    $("panel-5-class").classList.remove("is-busy");
    renderClassHandlingButtons();
  }
}
function renderClassHandlingButtons() {
  chRenderHistory();
  chRenderSummary();
  chRenderBulkInfo();
}

function chBuildRows() {
  const rows = [];
  classHandling.plan.forEach((p, rowNumber) => {
    const f = chFindingByRow(rowNumber);
    if (!f) return;
    const item = { row_number: rowNumber, action: p.action, expected_label: f.recorded_label };
    if (p.action === "relabel") item.new_label = p.newLabel;
    rows.push(item);
  });
  return rows;
}
function chPlanSignature() {
  return JSON.stringify(Array.from(classHandling.plan.entries()).sort((a, b) => a[0] - b[0]));
}

function chDismissConfirm() {
  const box = $("ch-confirm");
  box.hidden = true;
  box.innerHTML = "";
  classHandling.pendingRows = null;
}

// Bấm "Áp dụng": chạy thử -> hộp xác nhận (nếu có đổi dữ liệu) -> áp dụng thật.
$("ch-apply-btn").addEventListener("click", async () => {
  await chWithLock(async () => {
    chDismissConfirm();
    const rows = chBuildRows();
    if (rows.length === 0) return;
    const hasChange = rows.some((r) => r.action !== "keep");
    if (!hasChange) {
      await chCommit(rows); // chỉ "Giữ nguyên": không đổi dữ liệu, khỏi hỏi
      return;
    }
    setStatusMessage($("ch-status"), "Đang chạy thử (chưa đổi gì)…", "");
    const sig = chPlanSignature();
    const preview = await chRequest("/api/class-noise/apply", { rows, dry_run: true });
    if (!preview) return;
    if (chPlanSignature() !== sig) {
      setStatusMessage($("ch-status"), "Lựa chọn đã đổi trong lúc chạy thử — bấm Áp dụng lại.", "error");
      return;
    }
    if (preview.rows_removed === 0 && preview.labels_changed === 0) {
      setStatusMessage(
        $("ch-status"),
        `Không có thay đổi nào để ghi (${chNum(preview.skipped_missing)} dòng đã bị xoá, ${chNum(preview.skipped_stale)} dòng nhãn đã đổi từ trước).`,
        ""
      );
      return;
    }
    chShowConfirm(preview, rows, sig);
    setStatusMessage($("ch-status"), "", "");
  });
});

function chRareLabels(counts) {
  const total = Object.values(counts).reduce((a, b) => a + b, 0) || 1;
  return new Set(Object.entries(counts).filter(([, n]) => n / total < CH_RARE_SHARE).map(([k]) => k));
}
function chShowConfirm(p, rows, sig) {
  const rare = chRareLabels(p.label_counts_before);
  const lines = [];
  const summary = [];
  if (p.rows_removed > 0) summary.push(`xoá <strong>${chNum(p.rows_removed)}</strong> dòng (${chNum(p.rows_before)} → ${chNum(p.rows_after)} dòng)`);
  if (p.labels_changed > 0) summary.push(`đổi nhãn <strong>${chNum(p.labels_changed)}</strong> dòng`);
  lines.push(`Sẽ ${summary.join(" và ")}.`);
  const dirs = Object.entries(p.relabel_directions);
  const rem = Object.entries(p.removed_by_label);
  dirs.forEach(([k, v]) => {
    const target = k.split(" → ")[1];
    const targetNote = target;
    if (rare.has(target)) {
      lines.push(`<strong>Lớp hiếm:</strong> đổi ${chNum(v)} dòng sang «${escapeHtml(targetNote)}» (lớp này chỉ có ${chNum(p.label_counts_before[target] || 0)} dòng), nên xem kỹ các dòng đó.`);
    }
  });
  rem.forEach(([k, v]) => {
    if (rare.has(k)) lines.push(`<strong>Lớp hiếm:</strong> xoá ${chNum(v)} dòng nhãn «${escapeHtml(k)}» (lớp này chỉ có ${chNum(p.label_counts_before[k] || 0)} dòng).`);
  });
  if (p.rows_removed / Math.max(1, p.rows_before) >= 0.2) lines.push("<strong>Xoá từ 20% số dòng trở lên</strong>, hãy chắc chắn.");
  if (p.skipped_missing + p.skipped_stale > 0) {
    lines.push(`Bỏ qua ${chNum(p.skipped_missing + p.skipped_stale)} dòng (đã xoá hoặc đã đổi nhãn).`);
  }

  const box = $("ch-confirm");
  box.innerHTML = `
    <span class="handling-confirm-text">${lines.join("<br>")}</span>
    <button type="button" class="btn btn-danger btn-small" id="ch-confirm-yes">Xác nhận và áp dụng</button>
    <button type="button" class="btn btn-ghost btn-small" id="ch-confirm-no">Huỷ</button>`;
  box.hidden = false;
  classHandling.pendingRows = { rows, sig };
  $("ch-confirm-no").addEventListener("click", () => {
    chDismissConfirm();
    setStatusMessage($("ch-status"), "Đã huỷ, dữ liệu chưa đổi.", "");
  });
  $("ch-confirm-yes").addEventListener("click", async () => {
    const pending = classHandling.pendingRows;
    if (!pending || classHandling.busy) return;
    await chWithLock(async () => {
      if (chPlanSignature() !== pending.sig) {
        chDismissConfirm();
        setStatusMessage($("ch-status"), "Lựa chọn đã đổi — bấm Áp dụng lại.", "error");
        return;
      }
      chDismissConfirm();
      await chCommit(pending.rows);
    });
  });
  $("ch-confirm-no").focus(); // focus vào "Huỷ" (lựa chọn an toàn)
}

async function chCommit(rows) {
  const prevSteps = classHandling.history.entries.length;
  setStatusMessage($("ch-status"), "Đang áp dụng…", "");
  const data = await chRequest("/api/class-noise/apply", { rows, dry_run: false });
  if (!data) return;
  classHandling.history = data.history;
  classHandling.source = data.source;
  const skipped = new Set(data.skipped_rows || []);
  const changedRows = [];
  rows.forEach((r) => {
    if (skipped.has(r.row_number)) return;
    classHandling.done.set(r.row_number, { action: r.action, newLabel: r.new_label || null });
    if (r.action !== "keep") changedRows.push(r.row_number);
  });
  if (data.history.entries.length > prevSteps) classHandling.steps.push(changedRows);
  rows.forEach((r) => classHandling.plan.delete(r.row_number));
  const effects = [];
  if (data.rows_removed) effects.push(`xoá ${chNum(data.rows_removed)} dòng`);
  if (data.labels_changed) effects.push(`đổi nhãn ${chNum(data.labels_changed)} dòng`);
  if (!effects.length) effects.push("không đổi dữ liệu (chỉ ghi nhận giữ nguyên)");
  const extra = data.skipped_missing + data.skipped_stale > 0 ? ` Bỏ qua ${chNum(data.skipped_missing + data.skipped_stale)} dòng (đã xoá hoặc đã đổi nhãn).` : "";
  setStatusMessage($("ch-status"), `✅ Đã áp dụng: ${effects.join(", ")}.${extra}`, "ok");
  renderClassHandling();
}

// ---- Hoàn tác / Về dữ liệu gốc ----
async function chHistoryAction(path, isReset) {
  await chWithLock(async () => {
    chDismissConfirm();
    const prevSteps = classHandling.history.entries.length;
    setStatusMessage($("ch-status"), "Đang xử lý…", "");
    const data = await chRequest(path, {});
    if (!data) return;
    classHandling.history = data.history;
    classHandling.source = data.source;
    let note = "";
    if (isReset) {
      // Về gốc: mọi dòng đã sửa/xoá trở lại "chưa xử lý"; dòng chỉ "giữ nguyên" thì vẫn là quyết định của người dùng.
      Array.from(classHandling.done.entries()).forEach(([rn, d]) => {
        if (d.action !== "keep") classHandling.done.delete(rn);
      });
      classHandling.steps = [];
    } else if (classHandling.steps.length === prevSteps && prevSteps > 0) {
      classHandling.steps.pop().forEach((rn) => classHandling.done.delete(rn));
    } else {
      note = " Danh sách nghi ngờ đã cũ, hãy chạy lại phát hiện ở bước Nhãn & đặc trưng.";
    }
    setStatusMessage($("ch-status"), (isReset ? "✅ Đã quay về dữ liệu gốc." : "✅ Đã hoàn tác 1 bước.") + note, "ok");
    renderClassHandling();
  });
}
$("ch-undo-btn").addEventListener("click", () => {
  if (classHandling.busy) return;
  chHistoryAction("/api/class-noise/undo", false);
});
$("ch-reset-btn").addEventListener("click", () => {
  if (classHandling.busy) return;
  const box = $("ch-reset-confirm");
  box.innerHTML = `
    <span class="handling-confirm-text">Bỏ toàn bộ <strong>${classHandling.history.entries.length}</strong> bước xử lý và quay về dữ liệu gốc đã tải lên?</span>
    <button type="button" class="btn btn-danger btn-small" id="ch-reset-yes">Xác nhận</button>
    <button type="button" class="btn btn-ghost btn-small" id="ch-reset-no">Huỷ</button>`;
  box.hidden = false;
  $("ch-reset-no").addEventListener("click", () => {
    box.hidden = true;
    box.innerHTML = "";
  });
  $("ch-reset-yes").addEventListener("click", async () => {
    if (classHandling.busy) return;
    box.hidden = true;
    box.innerHTML = "";
    await chHistoryAction("/api/class-noise/reset", true);
  });
  $("ch-reset-no").focus();
});

// ---- Xuất file CSV (bản đang làm việc hiện tại) ----
$("ch-export-btn").addEventListener("click", async () => {
  const btn = $("ch-export-btn");
  setButtonLoading(btn, true, "Đang xuất file...", "Xuất file CSV ↓");
  const data = await chRequest("/api/export-working", {});
  setButtonLoading(btn, false, "Đang xuất file...", "Xuất file CSV ↓");
  if (!data) return;
  setStatusMessage($("ch-status"), `✅ File hiện có ${chNum(data.final_row_count)} dòng. Đang tải...`, "ok");
  const downloadResponse = await fetch(`${API_BASE}/api/download/${data.download_id}`);
  const blob = await downloadResponse.blob();
  const url = window.URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "spark_class_cleaned.csv";
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.URL.revokeObjectURL(url);
});

// ====== "Cửa" cho workspace.js gọi vào ======
window.DenoiseFlow = {
  currentStep() { return state.currentStep; },
  // Nhận dữ liệu CSV từ chuỗi xử lý của 3 nhóm tool (nút "Class Noise" ở "Xong · xử lý tiếp bằng"): dựng thành File
  // rồi coi như người dùng vừa chọn file đó ở bước 1 (có bảng xem trước, chờ bấm Tải lên).
  loadCsvText(text, name) {
    const file = new File([text], name, { type: "text/csv" });
    fileInput.value = "";
    goStep(1);
    handleFileSelected(file);
    setStatusMessage($("upload-status"), "Đã nhận dữ liệu vừa xử lý. Bấm Tải lên để tiếp tục.", "ok");
  },
};

// ====== Khởi động ======
renderStepper();
checkBackendHealth();

})();
