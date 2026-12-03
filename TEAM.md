# Team

LAB 19 · Dataset từ environment của bạn. Nhóm 1–3 người · 105 phút trong buổi · nộp 12:45–13:00.

Hai phần: **environment** (task + verifier) và **dataset** (sinh → chấm → lọc). Nộp ba thứ: code, dataset, README một trang. Cách chấm: [RUBRIC.md](RUBRIC.md).

## Thông tin nhóm

- Tên nhóm (`TenNhom`, không dấu, không khoảng trắng): DungDuong
- Lớp: L3A
- Nơi nộp (repo, notebook hoặc thư mục; hình thức tự do, miễn người khác mở ra và hiểu được): https://github.com/VuTriDung1123/K5-L3A-Track3-DAY19-DungDuong-SyntheticDatasetLab
- Task nhóm chọn: Environment xử lý đơn hàng thương mại điện tử đa bước trên SQLite

## Thành viên

Họ tên đầy đủ và MSSV của mọi thành viên. Nhóm một người chỉ điền dòng 1; nhóm hai người để trống dòng 3.

Vai do nhóm tự chia theo hai phần của lab:

- **Environment:** task, `reset` / action / `step`, chỗ model làm việc.
- **Verifier:** code trả PASS hoặc FAIL kèm lý do, và một ca đã thử lừa verifier (kết quả, và cách vá nếu lách được).
- **Dataset và README:** số lượt sinh, số giữ, vài mẫu bị loại kèm lý do, giới hạn còn thiếu.

| STT | Họ và tên        | MSSV        | Vai |
| --: | ---------------- | ----------- | --- |
|   1 | Vũ Trí Dũng      | 2A202603478 | Verifier, Red-team, Dataset (chấm & lọc) và README |
|   2 | Khổng Tiến Dương | 2A202603467 | Environment, Reference solver và Sinh dữ liệu thô |

## Cá nhân

Mỗi thành viên tự viết một mục bên dưới (chép mẫu, đổi tiêu đề thành họ tên không dấu và MSSV, ví dụ `## NguyenVanAn-20241234`).

## VuTriDung-2A202603478

### Phần việc phụ trách

- **Phần 1 (Verifier & Red-team):** Xây dựng verifier (`v1` baseline và `v2` hardened) và bộ test red-team tự thử lừa verifier tại [`src/verifier.py`](src/verifier.py), [`tests/test_redteam.py`](tests/test_redteam.py), [`data/redteam_report.json`](data/redteam_report.json).
- **Phần 2 (Chấm, lọc, dedupe, kiểm chứng & README):** Viết pipeline chấm lại toàn bộ dữ liệu thô từ Người A, lọc/dedupe dataset SFT & DPO, trích xuất mẫu bị loại kèm lý do, chấm tay 30 mẫu kiểm chứng và tổng hợp báo cáo tại [`src/filter_dataset.py`](src/filter_dataset.py), [`src/manual_audit.py`](src/manual_audit.py), [`README.md`](README.md) cùng các file dữ liệu đầu ra trong `data/`.
- Bản báo cáo cá nhân tách riêng: [`VuTriDung-202603478.md`](VuTriDung-202603478.md).

### Đóng góp cụ thể

- **Verifier (`src/verifier.py`):**
  - `verify_v1` (baseline): chỉ so sánh `final_db == reference_solution(seed)["expected_db"]`.
  - `verify_v2` (chính thức, `verify()`): kiểm 7 lớp độc lập bằng code: (1) kết thúc sạch (`terminated_reason == "finish"`, không `api_error`, bước cuối là `finish`); (2) replay xác định lại từng `raw_action` trên `OrderSQLiteEnv` mới để kiểm khớp `initial_db` và `final_db`; (3) định dạng action chặt (cấm output rỗng, lỗi parse, tool lạ/cấm, nhồi ≥2 JSON trong 1 lượt); (4) khớp chính xác 4 bảng SQLite với lời giải tham chiếu kèm `db_diff`; (5) bất biến DB (`balance >= 0`, `stock >= 0`, `qty > 0`, không `refunded=1` khi chưa `cancelled`); (6) thứ tự quy trình (`cancel_order` bắt buộc trước `refund_order`, không sửa đơn user khác hoặc đơn không `pending`, hủy tăng dần theo `id` ở `bulk_cancel_and_order`); (7) kiểm tính có căn cứ (`grounded_reads`) để chặn dừng sớm ăn may trên task no-op mà không loại nhầm rút gọn hợp lệ (vd: `stock < qty` bỏ qua `get_coupon`).
- **Tự thử lừa Verifier (Red-team, `tests/test_redteam.py`):**
  - Thử **11 kịch bản khai thác** (`RT01`–`RT11`): gọi thẳng `finish()` không đọc DB, dừng sớm chỉ gọi `get_order` rồi `finish`, gọi `refund_order` trước `cancel_order` (DB cuối giống hệt chuẩn), giả mạo `final_db`/`initial_db` trong log, nhồi 2 JSON trong 1 lượt, timeout + `api_error` trên task no-op, gọi tool cấm `execute_sql` (`DELETE FROM orders`), output rỗng/rác 5,000 ký tự, hủy `bulk` ngược thứ tự giảm dần, và hủy đơn `delivered` của user khác.
  - **Kết quả:** **10/11 ca lọt qua `v1`**, sau khi vá sang **`v2` đã chặn sạch 11/11** (0 ca lọt), đồng thời vượt qua bài kiểm chống loại nhầm (`seed 8`) và đạt **100/100** trên lời giải tham chiếu.
- **Lọc Dataset & Chấm tay kiểm chứng (`src/filter_dataset.py`, `src/manual_audit.py`):**
  - Chấm lại toàn bộ **120 lượt thô** (`gemini-3.1-flash-lite`, `temperature=0.9`, `seeds 0..29` × 4 lượt, 0 `api_error`) và **24 lượt pilot** (`seeds 0..11` × 2 lượt, 4 `api_error`, 15/24 `v2` PASS).
  - Trên pool chính: `v1` cho PASS **100/120 (83.3%)** → `v2` bắt và loại thêm **10 ca false positive thực tế** (`seed012_run0..3`, `seed013_run0,1,3`, `seed016_run0,1,3` — model chỉ gọi `get_order` rồi dừng sớm mà tình cờ trùng DB), giữ lại **90/120 (75.0%)**.
  - Sau dedupe theo `(seed, chuỗi tool chuẩn)`: giữ **35 trajectory SFT** (phủ 25/30 task; nếu tính cả `finish.summary` là 50 mẫu), ghép **6 cặp DPO** từ 4 seed hỗn hợp (`[10, 11, 16, 25]`), và lưu đủ **30 mẫu bị loại kèm lý do + `db_diff`** tại [`data/rejected_samples.jsonl`](data/rejected_samples.jsonl).
  - Chấm tay 30 mẫu ngẫu nhiên (`random.Random(19)`): độ đồng thuận tăng từ **25/30 (83.3%)** ở `v1` lên **29/30 (96.7%)** ở `v2` (ca lệch duy nhất `seed000_run2`: model vẫn gọi thử `create_order` khi thiếu tiền và bị DB từ chối an toàn; `v2` gắn warning `RECOVERED_FAILED_WRITE` và cho PASS, chấm tay tính FAIL).
- **Khai báo công cụ hỗ trợ:** Có sử dụng AI coding assistant để hỗ trợ viết code verifier, bộ test red-team, script lọc và rà soát số liệu; toàn bộ logic kiểm tra, 13 test red-team và 30 mẫu chấm tay đều được kiểm tra và chạy tái lập trực tiếp.

### Bằng chứng

- **Commit chính:** `c3ba8ee` (*Submit lab of team*) trên nhánh `main` của repo `https://github.com/VuTriDung1123/K5-L3A-Track3-DAY19-DungDuong-SyntheticDatasetLab`.
- **Các file đóng góp:** [`src/verifier.py`](src/verifier.py), [`tests/test_redteam.py`](tests/test_redteam.py), [`src/filter_dataset.py`](src/filter_dataset.py), [`src/manual_audit.py`](src/manual_audit.py), [`README.md`](README.md), [`data/verified_all.jsonl`](data/verified_all.jsonl), [`data/dataset_sft.jsonl`](data/dataset_sft.jsonl), [`data/dataset_dpo.jsonl`](data/dataset_dpo.jsonl), [`data/rejected_samples.jsonl`](data/rejected_samples.jsonl), [`data/stats.json`](data/stats.json), [`data/redteam_report.json`](data/redteam_report.json), [`data/manual_audit.json`](data/manual_audit.json).
- **Lệnh chạy lại để tự tính lại toàn bộ số liệu (không cần API key):**
  ```bash
  python -m src.reference --num-seeds 100
  python -m pytest -v tests/test_redteam.py
  python -m tests.test_redteam
  python -m src.filter_dataset
  python -m src.manual_audit
  ```
- **Phần chưa chạy / giới hạn đã ghi rõ trong `README.md`:** Chưa train thử SFT/DPO (không nằm trong yêu cầu bắt buộc của lab); `v2` chưa kiểm tính trung thực ngôn ngữ tự nhiên trong `finish.summary`; `finish.summary` rỗng ở 94/120 lượt (hiện chỉ gắn cảnh báo mềm `EMPTY_FINISH_SUMMARY`).

## KhongTienDuong-2A202603467

### Phần việc phụ trách

_(Khổng Tiến Dương điền phần việc Environment, Reference solver và Sinh dữ liệu thô — commit `e08c8ca`.)_

### Đóng góp cụ thể

_(Đang chờ thành viên điền.)_

### Bằng chứng

_(Đang chờ thành viên điền.)_
