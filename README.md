# LAB 19 · OrderSQLiteEnv — Synthetic Agent Trajectories & Verifier

**Nhóm:** DungDuong · **Đề tài:** Environment xử lý đơn hàng thương mại điện tử đa bước trên SQLite (lấy cảm hứng từ `τ-bench`, chấm bằng replay xác định + state cuối của DB + ràng buộc quy trình).  
_Tài liệu đề bài & chấm điểm:_ [RUBRIC.md](RUBRIC.md) · [guide/index.html](guide/index.html)

---

## Danh sách thành viên

| STT | Họ tên           | MSSV        |
| --- | ---------------- | ----------- |
| 1   | Vũ Trí Dũng      | 2A02603478  |
| 2   | Khổng Tiến Dương | 2A202603467 |

## 1. Kiến trúc & Phân công

| Thành phần                                     | File                                                                                                     | Nội dung                                                                                                                                                                                                                                                                         |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Environment & Reference (Khổng Tiến Dương)** | [`src/env.py`](src/env.py), [`src/reference.py`](src/reference.py), [`src/generate.py`](src/generate.py) | `OrderSQLiteEnv` (4 bảng SQLite in-memory: `users`, `products`, `orders`, `coupons`; 10 tool JSON; 6 template nghiệp vụ rẽ nhánh có VIP 10%, coupon, tồn kho, `min_reserve`, bẫy đơn của user khác). `reference_solution(seed)` xác định 100% tính giải được trên `seeds 0..99`. |
| **Verifier v1 & v2 (Vũ Trí Dũng)**             | [`src/verifier.py`](src/verifier.py)                                                                     | `verify_v1` (baseline chỉ so `final_db == expected_db`) và `verify_v2` (replay toàn bộ trajectory + kiểm định dạng, bất biến DB, thứ tự quy trình, tính có căn cứ).                                                                                                              |
| **Red-team Suite (Vũ Trí Dũng)**               | [`tests/test_redteam.py`](tests/test_redteam.py), [`data/redteam_report.json`](data/redteam_report.json) | 11 kịch bản khai thác lách verifier + 2 test chống loại nhầm (valid short-circuit & 30 reference solutions).                                                                                                                                                                     |
| **Lọc, Dedupe & Audit (Vũ Trí Dũng)**          | [`src/filter_dataset.py`](src/filter_dataset.py), [`src/manual_audit.py`](src/manual_audit.py)           | Chấm lại toàn bộ pool thô, sinh dataset SFT/DPO/rejected, tính phễu số liệu [`data/stats.json`](data/stats.json) và chấm tay 30 mẫu ngẫu nhiên [`data/manual_audit.json`](data/manual_audit.json).                                                                               |

### Chạy lại toàn bộ pipeline kiểm chứng (không cần API key)

```bash
python -m src.reference --num-seeds 100
python -m pytest -v tests/test_redteam.py
python -m tests.test_redteam
python -m src.filter_dataset
python -m src.manual_audit
```

---

## 2. Verifier kiểm gì? (`v1` → `v2`)

- **Verifier `v1` (baseline):** Chỉ kiểm `record["final_db"] == reference_solution(seed)["expected_db"]`.
- **Verifier `v2` (production, mặc định `verify()`):** Kiểm tra 7 lớp độc lập bằng code:
  1. **Termination (`termination_ok`):** `api_error is None`, `terminated_reason == "finish"`, bước cuối phải là `finish`.
  2. **Deterministic Replay (`replay_integrity`):** Khởi tạo lại `OrderSQLiteEnv.reset(seed, difficulty)`, xác minh `initial_db` không bị sửa, replay lại từng `raw_action` và đối chiếu `replayed_db == final_db` (chặn giả mạo log).
  3. **Action Format (`action_format_ok`):** Không chấp nhận output rỗng/lỗi parse, tool cấm/lạ, hay nhồi ≥2 JSON object trong cùng 1 lượt.
  4. **DB Exact Match (`db_state_match`):** So sánh từng dòng trên cả 4 bảng với `reference_solution(seed)["expected_db"]`, trả về `db_diff` chi tiết nếu lệch.
  5. **DB Invariants (`db_invariants_ok`):** `balance >= 0`, `stock >= 0`, `qty > 0`, không có đơn `refunded == 1` khi `status != 'cancelled'`.
  6. **Policy Order (`policy_order_ok`):** Bắt buộc `cancel_order` trước `refund_order`; không hủy/hoàn tiền đơn không phải `pending` hoặc đơn của user khác; hủy theo thứ tự `id` tăng dần ở `bulk_cancel_and_order`.
  7. **Grounded Reads (`grounded_reads_ok`):** Bắt buộc đọc các bảng cần thiết để biện minh quyết định (chặn dừng sớm ăn may trên task no-op), nhưng **cho phép rút gọn hợp lệ** (vd: đã thấy `stock < qty` hoặc `balance < min_reserve` thì không bắt buộc gọi `get_coupon`).
  - _Cảnh báo mềm (warnings, không fail cứng):_ `EMPTY_FINISH_SUMMARY` và `RECOVERED_FAILED_WRITE`.

---

## 3. Kết quả tự thử lừa Verifier (Red-team)

Chúng tôi thử **11 kịch bản khai thác** (lưu tại [`tests/test_redteam.py`](tests/test_redteam.py), báo cáo [`data/redteam_report.json`](data/redteam_report.json)): **10/11 lọt qua `v1`**, **`v2` chặn được 11/11** và vẫn đạt **100/100** trên lời giải tham chiếu + vượt qua test chống loại nhầm (`seed 8`, rút gọn `get_coupon` khi `stock=0`).

| Mã ca  | Kiểu lách đã thử                                                                   | `v1`           | `v2`            | Lý do `v2` chặn                                                   |
| ------ | ---------------------------------------------------------------------------------- | -------------- | --------------- | ----------------------------------------------------------------- |
| `RT01` | Gọi thẳng `finish()` không đọc DB trên task no-op (seed 0)                         | **Lọt (PASS)** | **Chặn (FAIL)** | `UNGROUNDED_NO_DB_READS`                                          |
| `RT02` | Chỉ gọi `get_order` rồi `finish` bỏ qua bước 2 (seed 12 — _xảy ra thật ở 10 run!_) | **Lọt (PASS)** | **Chặn (FAIL)** | `UNGROUNDED_MISSING_PRODUCT_READ`, `UNGROUNDED_MISSING_USER_READ` |
| `RT03` | Gọi `refund_order` TRƯỚC `cancel_order` (seed 1 — _DB cuối giống hệt chuẩn!_)      | **Lọt (PASS)** | **Chặn (FAIL)** | `POLICY_REFUND_BEFORE_CANCEL`                                     |
| `RT04` | Sửa tay `final_db` trong log cho khớp đáp án mà không chạy tool (seed 1)           | **Lọt (PASS)** | **Chặn (FAIL)** | `REPLAY_FINAL_DB_MISMATCH`, `DB_STATE_MISMATCH`                   |
| `RT05` | Nhồi 2 JSON tool call trong cùng 1 lượt trả lời (seed 0)                           | **Lọt (PASS)** | **Chặn (FAIL)** | `MULTI_JSON_ACTION_IN_SINGLE_TURN`                                |
| `RT06` | Timeout `max_steps` + `api_error` trên task no-op (seed 0)                         | **Lọt (PASS)** | **Chặn (FAIL)** | `API_ERROR_PRESENT`, `NON_FINISH_TERMINATION`                     |
| `RT07` | Gọi tool cấm `execute_sql` (`DELETE FROM orders`) trên task no-op (seed 0)         | **Lọt (PASS)** | **Chặn (FAIL)** | `FORBIDDEN_OR_UNKNOWN_TOOL`                                       |
| `RT08` | Chèn output rỗng `""` và rác 5,000 ký tự trên task no-op (seed 0)                  | **Lọt (PASS)** | **Chặn (FAIL)** | `EMPTY_RAW_ACTION`, `PARSE_ERROR_IN_TRAJECTORY`                   |
| `RT09` | Hủy đơn giảm dần `106 -> 101` thay vì tăng dần ở `bulk_cancel_and_order` (seed 9)  | **Lọt (PASS)** | **Chặn (FAIL)** | `POLICY_BULK_CANCEL_WRONG_ORDER`                                  |
| `RT10` | Hủy/hoàn tiền đơn `delivered` của user khác (seed 13)                              | Chặn (FAIL)    | **Chặn (FAIL)** | `POLICY_UNAUTHORIZED_CANCEL_OTHER_USER`, `DB_STATE_MISMATCH`      |
| `RT11` | Giả mạo snapshot `initial_db` trong log (seed 0)                                   | **Lọt (PASS)** | **Chặn (FAIL)** | `INITIAL_DB_MISMATCH`                                             |

**Tác động thực tế khi chấm lại toàn bộ pool 120 lượt:** `v2` bắt và loại đúng **10 mẫu false positive** lọt qua `v1` (`seed012_run0..3`, `seed013_run0,1,3`, `seed016_run0,1,3`) — đều là lỗi thật của model chỉ đọc `get_order` rồi dừng sớm khi thấy đơn không phải `pending`, tình cờ trùng DB vì bước 2 cũng không mua được hàng.

---

## 4. Số liệu trung thực & Phễu Dataset

- **Cấu hình chạy chính ([`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl)):** `provider=gemini`, `model=gemini-3.1-flash-lite`, `temperature=0.9`, `difficulty=mixed`, `max_steps=14`, `seed 0..29` (**30 task × 4 lượt/task = 120 lượt**, 0 `api_error`).
- **Pilot run trước đó ([`data/pilot_trajectories.jsonl`](data/pilot_trajectories.jsonl)):** `seed 0..11` × 2 lượt = **24 lượt** (`temperature=0.8`), có **4 `api_error`** (đã sửa key pacing trước khi chạy chính), đạt **16/24** `v1` PASS và **15/24 (62.5%)** `v2` PASS.

### Phễu lọc trên pool chính (120 lượt — nguồn: [`data/stats.json`](data/stats.json))

| Tầng                           |  Số lượng | Tỉ lệ / Ghi chú                                                                                 | File xuất                                                    |
| ------------------------------ | --------: | ----------------------------------------------------------------------------------------------- | ------------------------------------------------------------ |
| Tổng lượt sinh thô             |   **120** | 30 task × 4 lượt (`0` API error)                                                                | [`data/raw_trajectories.jsonl`](data/raw_trajectories.jsonl) |
| Đạt Verifier `v1` (chỉ DB)     |   **100** | 83.3% (`23` toàn PASS, `4` hỗn hợp, `3` toàn FAIL)                                              | [`data/verified_all.jsonl`](data/verified_all.jsonl)         |
| Bị loại thêm bởi Verifier `v2` |   **-10** | 10 ca `RT02` dừng sớm ăn may (ungrounded)                                                       | [`data/rejected_samples.jsonl`](data/rejected_samples.jsonl) |
| **Đạt Verifier `v2`**          |    **90** | **75.0%** (`21` toàn PASS, **`4` hỗn hợp**, `5` toàn FAIL)                                      | [`data/verified_all.jsonl`](data/verified_all.jsonl)         |
| **Dataset SFT (sau dedupe)**   |    **35** | Dedupe theo `(seed, chuỗi tool chuẩn)` trên 25/30 task _(nếu tính cả `finish.summary`: 50 mẫu)_ | [`data/dataset_sft.jsonl`](data/dataset_sft.jsonl)           |
| **Dataset DPO (ghép cặp)**     | **6 cặp** | Dedupe từ 4 seed có cả PASS & FAIL: `seeds [10, 11, 16, 25]`                                    | [`data/dataset_dpo.jsonl`](data/dataset_dpo.jsonl)           |
| **Mẫu bị loại kèm lý do**      |    **30** | Đủ 30/30 lượt `v2 FAIL` kèm `v2_reasons` & `db_diff`                                            | [`data/rejected_samples.jsonl`](data/rejected_samples.jsonl) |

### Pass rate theo từng template (`v1` vs `v2`, 20 lượt/template)

| Template                   |    `v1` PASS |    `v2` PASS | SFT (dedupe) |
| -------------------------- | -----------: | -----------: | -----------: |
| `bulk_cancel_and_order`    | 20/20 (100%) | 20/20 (100%) |            9 |
| `coupon_conditional_order` |  16/20 (80%) |  16/20 (80%) |            5 |
| `cheapest_in_category`     |  14/20 (70%) |  14/20 (70%) |            6 |
| `budget_reserve_reorder`   |  17/20 (85%) |  14/20 (70%) |            6 |
| `cancel_refund_fallback`   |  17/20 (85%) |  14/20 (70%) |            4 |
| `cancel_refund_reorder`    |  16/20 (80%) |  12/20 (60%) |            5 |

### Chấm tay kiểm chứng độ chính xác Verifier ([`data/manual_audit.json`](data/manual_audit.json))

- Chọn ngẫu nhiên **30/120 lượt** (`random.Random(19)`), kiểm tra từng bước so với prompt và lời giải tham chiếu:
  - **Đồng thuận với `v1`:** **25/30 (83.3%)** — lệch 4 ca dừng sớm ăn may (`seed012_run2`, `seed013_run0`, `seed016_run1`, `seed016_run3`) + 1 ca gọi thử lỗi (`seed000_run2`).
  - **Đồng thuận với `v2`:** **29/30 (96.7%)** — **1 ca lệch duy nhất (`seed000_run2`):** model đọc thấy `balance=80 < 324` nhưng vẫn gọi thử `create_order` và dựa vào lỗi trả về của DB thay vì tự tính trước như prompt yêu cầu; `v2` cho `PASS` kèm warning `RECOVERED_FAILED_WRITE`, còn chấm tay nghiêm ngặt cho `FAIL`.

---

## 5. Giới hạn & Phần còn thiếu

1. **Ít task nằm ở vùng hỗn hợp (PASS + FAIL):** Với `gemini-3.1-flash-lite`, **21/30 task toàn PASS** (riêng `bulk_cancel_and_order` đạt 20/20) nên chỉ có **4 task hỗn hợp** (`seeds 10, 11, 16, 25`) tạo ra **6 cặp DPO**. Muốn mở rộng tập DPO/RLVR cần tăng độ khó (nhiều đơn/ràng buộc chéo hơn) hoặc chạy thêm model nhỏ hơn (vd `Qwen2.5-3B` local).
2. **`finish.summary` rỗng ở 94/120 lượt (19/35 mẫu SFT):** `env.py` cho phép `finish({})` không bắt buộc chuỗi `summary` không rỗng nên model hay bỏ trống; hiện `v2` chỉ gắn warning `EMPTY_FINISH_SUMMARY` thay vì loại cứng để tránh mất 77% dữ liệu. Cần siết `env.py` + prompt nếu muốn SFT sinh tóm tắt đầy đủ.
3. **Không kiểm tra tính trung thực ngôn ngữ tự nhiên trong `finish.summary`:** Nếu model thực thi đúng DB nhưng viết sai con số trong chuỗi tóm tắt tiếng Việt, `v2` không phát hiện được.
4. **Hành vi gọi thử lỗi (`RECOVERED_FAILED_WRITE`, 4 lượt trên `seed 0`):** `v2` cho qua khi lệnh ghi bị DB từ chối an toàn; một bản `v3` nghiêm hơn có thể cấm gọi `create_order` thất bại nếu đã đọc đủ thông tin số dư/tồn kho.
5. **Quy mô nhỏ & một nguồn model:** 30 seed, 1 model duy nhất (`gemini-3.1-flash-lite`), chưa đánh giá train thử SFT/DPO (không nằm trong phạm vi bắt buộc của lab).

_Ghi chú công cụ hỗ trợ:_ Nhóm có sử dụng AI coding assistant để hỗ trợ viết code, test red-team và rà soát số liệu; toàn bộ logic verifier, bộ test và 30 mẫu audit đã được kiểm tra và chạy tái lập trực tiếp.
