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

- **Phần 1 (Environment & Reference solver):** Thiết kế và xây dựng environment SQLite in-memory đa bước (`reset`, `step`, bộ tool JSON, 6 dạng bài toán rẽ nhánh có điều kiện, cơ chế xuất snapshot DB) và lời giải tham chiếu deterministic cùng script sanity-check tại [`src/env.py`](src/env.py), [`src/reference.py`](src/reference.py), [`src/__init__.py`](src/__init__.py).
- **Phần 2 (Sinh dữ liệu thô — Pilot & Full Raw Dataset):** Kiểm tra API khả dụng, viết generator gọi LLM đa lượt có xoay vòng key/chống 429, chạy pilot hiệu chỉnh độ khó và sinh toàn bộ tập trajectory thô bàn giao cho Người B tại [`src/generate.py`](src/generate.py), [`data/pilot_trajectories.jsonl`](data/pilot_trajectories.jsonl), [`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl).
- Bản báo cáo cá nhân tách riêng: [`KhongTienDuong-2A202603467.md`](KhongTienDuong-2A202603467.md).

### Đóng góp cụ thể

- **Environment SQLite (`src/env.py` — `OrderSQLiteEnv`):**
  - Tạo DB SQLite in-memory hoàn toàn deterministic theo `(seed, difficulty)` gồm 4 bảng: `users(id, name, tier, balance)`, `products(id, name, category, price, stock)`, `orders(id, user_id, product_id, qty, total, status, refunded)`, `coupons(code, discount_amount, min_order_total, used)`. Toàn bộ giá bán là số nguyên bội số của 10 để phép tính ưu đãi VIP 10% (`subtotal // 10`) chính xác tuyệt đối, không lệch dấu phẩy động.
  - Xây dựng **10 tool JSON**: 6 tool đọc (`get_user`, `get_product`, `list_products`, `get_order`, `list_user_orders`, `get_coupon`), 3 tool ghi tách biệt (`cancel_order`, `refund_order`, `create_order`) và `finish`. Trong đó `cancel_order` và `refund_order` cố tình giữ ở mức low-level DB wrapper (không tự chặn hủy đơn `shipped`/`delivered` hay hoàn tiền trước khi hủy) để buộc agent kiểm tra trạng thái DB đúng quy trình và tạo không gian kiểm thử/red-team cho verifier.
  - Thiết kế **6 template nghiệp vụ rẽ nhánh** (2–5 điều kiện): `cancel_refund_reorder`, `cancel_refund_fallback`, `coupon_conditional_order`, `bulk_cancel_and_order`, `budget_reserve_reorder`, `cheapest_in_category`; cài sẵn các ca biên tự nhiên (~15% bẫy đơn thuộc user khác, ~55% số dư ban đầu sát ngưỡng buộc phải hoàn tiền trước khi mua mới, tinh chỉnh tỷ lệ kích hoạt nhánh fallback và ngưỡng giữ số dư `min_reserve`).
  - Cung cấp `dump_state()` (xuất 4 bảng đã sort theo khóa chính) và `get_trajectory()` (lưu đầy đủ `raw_action`, `tool`, `args`, `observation`, `db_mutated`) làm hợp đồng dữ liệu thống nhất cho Người B.
- **Lời giải tham chiếu & Sanity-check (`src/reference.py`):**
  - Viết `reference_solution(seed, difficulty)` chạy hoàn toàn qua giao diện công khai `env.step(action)` để trả về `initial_db`, `expected_db`, `actions`, `trajectory` chuẩn.
  - Chạy sanity-check trên **100 seeds (`0..99`, `difficulty="mixed"`)** và **30 seeds (`0..29`, `difficulty="hard"`)**: đạt **100% giải được** (`terminated_reason == "finish"`), **100% deterministic** khi chạy lặp 2 lần; số bước chuẩn `4–10` (trung bình `6.19`), phủ đầy đủ các nhánh nghiệp vụ trên 100 seeds (`36` no_db_change, `46` có hủy đơn, `53` có tạo đơn mới, `10` dùng coupon, `5` bị chặn bởi `min_reserve`, `5` rẽ nhánh fallback).
- **Generator, Pilot & Sinh Full Raw Dataset (`src/generate.py`):**
  - Khảo sát và kiểm tra tình trạng các API miễn phí trong `.env` ngoài repo (xác định 3 Gemini key hoạt động: `GEMINI_API_KEY2`, `GEMINI_API_KEY4`, `GEMINI_API_KEY5`; 1 OpenRouter key free tier; không lưu/commit bất kỳ API key nào vào repo và đã chạy kiểm tra quét secret trước khi push).
  - **Chạy Pilot (`data/pilot_trajectories.jsonl`):** `12 seeds (0..11) × 2 lượt = 24 trajectories` với `gemini-3.1-flash-lite`, `temperature=0.8` trong `89.5s` (`20 finish`, `4 api_error` HTTP 429 do burst RPM). Phát hiện sớm hành vi lỗi thật của model (dừng sớm ở `seed 6`, ảo giác báo *"Đơn hàng mới đã được tạo thành công"* nhưng không gọi `create_order` ở `seed 5`, và phân tách PASS/FAIL trên cùng `seed 11`).
  - Nâng cấp `LLMClient` thêm **giãn nhịp theo từng key (`_min_key_interval = 2.5s`)**, tự đọc `retryDelay` để **cooldown riêng key bị 429**, đa luồng (`--workers 4`) và hỗ trợ `--resume`.
  - **Chạy sinh Full Raw Dataset (`data/raw_trajectories.jsonl`):** `30 seeds (0..29) × 4 lượt = 120 trajectories` (`20 lượt/template`), `gemini-3.1-flash-lite`, `temperature=0.9`, `difficulty="mixed"`, `max_steps=14`, `max_tokens=512`; hoàn tất trong `1120.8s` với **120/120 `finish`**, **0 `api_error`**, số bước `min=2`, `max=10`, `avg=5.82`, lưu nguyên trạng không tự lọc để Người B chấm và thống kê.
- **Khai báo công cụ hỗ trợ:** Có sử dụng AI coding assistant để hỗ trợ viết code `env.py`, `reference.py`, `generate.py`, kiểm tra API và xác minh toàn vẹn dữ liệu JSONL; toàn bộ sanity-check 100 seeds, pilot 24 lượt và full run 120 lượt đều được chạy và kiểm chứng trực tiếp.

### Bằng chứng

- **Commit chính:** `e08c8ca` (*Person A: add SQLite order env, reference solver, generator, and 120 raw trajectories*) trên nhánh `main` của repo `https://github.com/VuTriDung1123/K5-L3A-Track3-DAY19-DungDuong-SyntheticDatasetLab`.
- **Các file đóng góp:** [`src/__init__.py`](src/__init__.py), [`src/env.py`](src/env.py), [`src/reference.py`](src/reference.py), [`src/generate.py`](src/generate.py), [`data/pilot_trajectories.jsonl`](data/pilot_trajectories.jsonl), [`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl).
- **Lệnh chạy lại phần Người A:**
  ```bash
  # Kiểm tra tính giải được & tính xác định trên 100 seeds (offline, không cần API key)
  python -m src.reference --num-seeds 100 --difficulty mixed

  # Sinh lại 120 raw trajectories (cần GEMINI_API_KEY* trong .env hoặc biến môi trường)
  python -m src.generate --provider gemini --model gemini-3.1-flash-lite --seed-start 0 --num-tasks 30 --runs-per-task 4 --difficulty mixed --temperature 0.9 --max-tokens 512 --workers 4 --output data/raw_trajectories.jsonl
  ```
- **Giới hạn ghi nhận từ phía Environment & Generator (đồng bộ với `README.md`):**
  - `parse_action_text()` và `env.py` chấp nhận `finish` với `args={}` (khi model đặt `"summary"` ở top-level thay vì trong `"args"`), dẫn tới 94/120 lượt có `args.summary` rỗng (dù chuỗi gốc vẫn được lưu đầy đủ trong `raw_action`).
  - Với `gemini-3.1-flash-lite`, độ khó hiện tại tạo ra 21/30 task toàn PASS (riêng `bulk_cancel_and_order` đạt 20/20) và 4 task hỗn hợp; nếu mở rộng sau lab nên tăng thêm ràng buộc chéo hoặc sinh bổ sung bằng model nhỏ hơn (3B–8B local) để tăng tỉ lệ cặp DPO.
