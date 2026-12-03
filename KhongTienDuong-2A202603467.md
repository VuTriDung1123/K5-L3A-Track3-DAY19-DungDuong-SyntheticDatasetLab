# Báo cáo cá nhân · LAB 19

- **Họ và tên:** Khổng Tiến Dương
- **MSSV:** 2A202603467
- **Nhóm:** DungDuong · **Lớp:** L3A
- **Repo nhóm:** https://github.com/VuTriDung1123/K5-L3A-Track3-DAY19-DungDuong-SyntheticDatasetLab
- **Task nhóm chọn:** Environment xử lý đơn hàng thương mại điện tử đa bước trên SQLite (`OrderSQLiteEnv`)
- **Vai trò:** Environment, Reference solver và Sinh dữ liệu thô (Pilot + Full Raw Dataset)

---

## KhongTienDuong-2A202603467

### Phần việc phụ trách

- **Phần 1 (Environment & Reference solver):** Thiết kế schema SQLite, dựng `OrderSQLiteEnv` (`reset`, `step`, 10 tool JSON, 6 template rẽ nhánh đa điều kiện, `dump_state`, `get_trajectory`) và viết `reference_solution()` kèm script sanity-check tính giải được và tính xác định:
  - [`src/__init__.py`](src/__init__.py)
  - [`src/env.py`](src/env.py)
  - [`src/reference.py`](src/reference.py)
- **Phần 2 (Generator, Pilot & Full Raw Dataset):** Kiểm tra API thực tế, xây dựng script chạy agent đa lượt xoay vòng key chống rate-limit, chạy pilot để kiểm tra hành vi/độ khó và sinh toàn bộ dữ liệu trajectory thô (lưu nguyên trạng, không tự lọc) bàn giao cho Người B:
  - [`src/generate.py`](src/generate.py)
  - [`data/pilot_trajectories.jsonl`](data/pilot_trajectories.jsonl)
  - [`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl)

### Đóng góp cụ thể

1. **Thiết kế & dựng `OrderSQLiteEnv` (`src/env.py`):**
   - **SQLite in-memory deterministic:** `reset(seed, difficulty)` dùng `random.Random(seed)` khởi tạo cùng một cơ sở dữ liệu và đề bài cho cùng `(seed, difficulty)` gồm 4 bảng: `users(id, name, tier, balance)`, `products(id, name, category, price, stock)`, `orders(id, user_id, product_id, qty, total, status, refunded)`, `coupons(code, discount_amount, min_order_total, used)`.
   - **Quy tắc tính giá số nguyên chính xác:** Mọi giá sản phẩm đều là bội số của 10 để phép giảm giá VIP 10% (`subtotal - subtotal // 10`) và trừ mã giảm giá luôn ra số nguyên, loại bỏ hoàn toàn sai số dấu phẩy động.
   - **10 tool JSON chuẩn:** 6 tool đọc (`get_user`, `get_product`, `list_products`, `get_order`, `list_user_orders`, `get_coupon`), 3 tool ghi tách biệt (`cancel_order`, `refund_order`, `create_order`) và `finish`.
   - **Thiết kế cố ý cho bài toán kiểm chứng & red-team:** `cancel_order` và `refund_order` được viết như các low-level DB wrapper (không tự chặn hủy đơn `shipped`/`delivered` hay hoàn tiền trước khi hủy), buộc agent phải tự đọc trạng thái DB và thực thi đúng thứ tự nghiệp vụ. Trong khi đó `create_order` kiểm tra hợp lệ coupon, tồn kho và số dư trước khi ghi.
   - **6 template nghiệp vụ rẽ nhánh (2–5 điều kiện):**
     1. `cancel_refund_reorder`: kiểm tra sở hữu + trạng thái `pending` → hủy & hoàn tiền → kiểm tra kho + số dư (có VIP 10%) → tạo đơn mới.
     2. `cancel_refund_fallback`: có sản phẩm chính và sản phẩm dự phòng (cài xác suất ~45% thiếu kho sản phẩm chính để kích hoạt nhánh dự phòng).
     3. `coupon_conditional_order`: kiểm tra tính hợp lệ của mã giảm giá (tồn tại, `used=0`, `subtotal >= min_order_total`, bao gồm 20% ca mã không tồn tại `NOEXIST99`) rồi quyết định mua có mã / không mã / không mua.
     4. `bulk_cancel_and_order`: liệt kê tất cả đơn của user, hủy và hoàn tiền mọi đơn `pending` theo thứ tự `id` tăng dần (không đụng đơn trạng thái khác hay user khác), sau đó mới đặt đơn mới.
     5. `budget_reserve_reorder`: ràng buộc số dư sau khi mua phải còn lại `>= min_reserve` (cài ngưỡng sát phần dư ước lượng ~50% số ca để buộc agent tự tính chính xác giá sau giảm).
     6. `cheapest_in_category`: lọc sản phẩm rẻ nhất còn đủ tồn kho trong một danh mục (tie-break theo `product_id` nhỏ nhất) rồi kiểm tra số dư.
   - **Cài sẵn các tình huống biên:** ~15% task ở chế độ `mixed`/`hard` tham chiếu nhầm đơn của user khác làm bẫy quyền sở hữu; ~55% ca đặt số dư ban đầu thấp hơn giá đơn mới để bắt buộc hoàn tiền trước khi mua.
   - **Giao diện bàn giao cho Người B:** `dump_state()` xuất snapshot JSON-serializable của cả 4 bảng đã sắp xếp theo khóa chính; `get_trajectory()` lưu toàn bộ từng bước (`step`, `raw_action`, `tool`, `args`, `observation`, `db_mutated`).

2. **Lời giải tham chiếu & Sanity-check (`src/reference.py`):**
   - `reference_solution(seed, difficulty)` khởi tạo `OrderSQLiteEnv` sạch và giải bài toán **chỉ bằng các lệnh `env.step(action)` hợp lệ**, trả về `initial_db`, `expected_db`, `actions`, `trajectory`, `task_spec`, `summary_flags`.
   - Chạy kiểm chứng toàn bộ **100 seeds (`0..99`, `difficulty="mixed"`)** và **30 seeds (`0..29`, `difficulty="hard"`)**:
     - **100/100** kết thúc bằng `terminated_reason == "finish"`, không có task vô nghiệm hay crash.
     - **100/100** deterministic (chạy lặp 2 lần ra `initial_db`, `expected_db` và `actions` khớp tuyệt đối).
     - Độ dài lời giải tham chiếu: `min=4`, `max=10`, trung bình `6.19` bước (nên đặt `max_steps=14` cho rollout).
     - Phân bố nhánh trên 100 seeds (`mixed`): đều 16–17 seed/template; `36` ca `no_db_change`, `46` ca có hủy đơn, `53` ca tạo đơn mới, `10` ca áp coupon thành công, `5` ca bị chặn bởi `min_reserve`, `5` ca đi vào nhánh fallback.

3. **Generator đa lượt, Pilot & Sinh Full Raw Dataset (`src/generate.py`):**
   - **Khảo sát API thực tế:** Kiểm tra sức khỏe các key trong file `.env` ngoài repo (`D:\code_lab_tren_lop\.env`): xác định 3 Gemini key hoạt động tốt (`GEMINI_API_KEY2`, `GEMINI_API_KEY4`, `GEMINI_API_KEY5`, phản hồi ~1–1.5s với `gemini-3.1-flash-lite`) và 1 OpenRouter free-tier key (`OPENROUTER_API_KEY2`). Tuyệt đối không hardcode hay commit key vào repo; đã chạy script quét secret trước khi push.
   - **Pilot (`data/pilot_trajectories.jsonl`):** Chạy `12 seeds (0..11) × 2 lượt = 24 trajectories` (`gemini-3.1-flash-lite`, `temperature=0.8`, `workers=4`) trong `89.5s`:
     - Kết quả thô: `20 finish`, `4 api_error` (HTTP 429 do burst vượt ngưỡng RPM free tier).
     - Quan sát trực tiếp hành vi thực tế của model: có lỗi dừng sớm bỏ qua bước 2 (`seed 6`), có lỗi model ảo giác gọi `finish` báo *"Đơn hàng mới đã được tạo thành công"* mà không hề gọi `create_order` (`seed 5`), và có task vừa đúng vừa sai (`seed 11`) — cho thấy bài toán có tín hiệu tốt để Người B viết verifier và red-team.
   - **Cải tiến chống 429 trong `src/generate.py`:** Bổ sung cơ chế `_acquire_gemini_key()` giãn nhịp tối thiểu `2.5s`/key, tự parse `retryDelay` từ phản hồi 429 để cooldown riêng từng key mà không chặn các key khác, tăng `max_retries=10` và hỗ trợ `--resume`.
   - **Full Raw Dataset (`data/raw_trajectories.jsonl`):** Chạy `30 seeds (0..29) × 4 lượt/seed = 120 trajectories` (`20 lượt/template`), `provider=gemini`, `model=gemini-3.1-flash-lite`, `difficulty=mixed`, `temperature=0.9`, `max_steps=14`, `max_tokens=512`, `workers=4`:
     - Hoàn tất trong `1120.8s` (file `1547.9 KB`), **120/120 `finish`**, **0 `api_error`**, số bước `min=2`, `max=10`, `avg=5.82`.
     - Kiểm tra toàn vẹn tự động: đủ lưới chính xác `30 × 4`, không trùng/thiếu cặp `(seed, run_id)`, đủ toàn bộ 20 trường bắt buộc (`seed`, `run_id`, `task_spec`, `task_prompt`, `messages`, `trajectory`, `actions`, `initial_db`, `final_db`, ...), lưu nguyên trạng không tự lọc để Người B chạy `verify()` và tính phễu trung thực.

4. **Khai báo công cụ hỗ trợ:** Có sử dụng AI coding assistant để hỗ trợ viết code `env.py`, `reference.py`, `generate.py`, kiểm tra API và xác minh toàn vẹn file JSONL; toàn bộ sanity-check 100 seeds, pilot 24 lượt và full run 120 lượt đều được chạy thực tế và kiểm chứng trực tiếp.

### Bằng chứng

- **Mã commit:** `e08c8ca` (*Person A: add SQLite order env, reference solver, generator, and 120 raw trajectories*) trên nhánh `main` của repo `https://github.com/VuTriDung1123/K5-L3A-Track3-DAY19-DungDuong-SyntheticDatasetLab`.
- **Các file đóng góp:**
  - Code: [`src/__init__.py`](src/__init__.py), [`src/env.py`](src/env.py), [`src/reference.py`](src/reference.py), [`src/generate.py`](src/generate.py)
  - Dữ liệu thô: [`data/pilot_trajectories.jsonl`](data/pilot_trajectories.jsonl) (24 lượt), [`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl) (120 lượt)
- **Lệnh chạy lại để kiểm chứng:**
  ```bash
  # 1. Sanity-check environment & reference solver trên 100 seeds (chạy offline, không cần API key)
  python -m src.reference --num-seeds 100 --difficulty mixed

  # 2. Sinh lại toàn bộ 120 raw trajectories (yêu cầu GEMINI_API_KEY* trong .env hoặc env vars)
  python -m src.generate --provider gemini --model gemini-3.1-flash-lite --seed-start 0 --num-tasks 30 --runs-per-task 4 --difficulty mixed --temperature 0.9 --max-tokens 512 --workers 4 --output data/raw_trajectories.jsonl
  ```
- **Giới hạn ghi nhận từ phía Environment & Generator (đồng bộ với `README.md`):**
  - `parse_action_text()` và `OrderSQLiteEnv` hiện chấp nhận `finish` với `args={}` (một số lượt model viết `{"tool": "finish", "summary": "..."}` thay vì đặt `"summary"` trong `"args"`), dẫn tới `args.summary` bị rỗng ở 94/120 lượt (dù văn bản gốc vẫn được giữ nguyên trong `raw_action`). Cần siết bắt buộc `args.summary` không rỗng ở bản cải tiến tiếp theo.
  - Trên `gemini-3.1-flash-lite`, bộ task `mixed` cho 21/30 seed toàn PASS (riêng `bulk_cancel_and_order` đạt 20/20) và 4 seed hỗn hợp theo `verify_v2`; để tăng tỉ lệ seed hỗn hợp cho DPO/RLVR cần tăng thêm ràng buộc chéo hoặc chạy bổ sung với model nhỏ hơn (vd 3B–8B local).
