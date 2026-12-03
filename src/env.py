"""
SQLite E-commerce Order Processing Environment (Person A).

Implements a deterministic, τ-bench-inspired multi-step SQLite environment:
  - reset(seed, difficulty="mixed") -> initial observation dict
  - step(action) -> (observation, done, info)
  - dump_state() -> JSON-serializable snapshot of all SQLite tables
  - get_trajectory() -> full step-by-step history for raw logging

Note: Verification (`verify()`), red-teaming, and filtering belong to Person B.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
from typing import Any


# ---------------------------------------------------------------------------
# Tool specifications (exposed in system prompt and validated by env.step)
# ---------------------------------------------------------------------------

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "get_user",
        "args": {"user_id": "int"},
        "description": "Fetch a user's profile (id, name, tier, balance).",
    },
    {
        "name": "get_product",
        "args": {"product_id": "int"},
        "description": "Fetch a product's details (id, name, category, price, stock).",
    },
    {
        "name": "list_products",
        "args": {"category": "str | null (optional)"},
        "description": "List all products, optionally filtered by category.",
    },
    {
        "name": "get_order",
        "args": {"order_id": "int"},
        "description": "Fetch a single order (id, user_id, product_id, qty, total, status, refunded).",
    },
    {
        "name": "list_user_orders",
        "args": {"user_id": "int"},
        "description": "List all orders belonging to a specific user_id.",
    },
    {
        "name": "get_coupon",
        "args": {"code": "str"},
        "description": "Fetch a coupon (code, discount_amount, min_order_total, used).",
    },
    {
        "name": "cancel_order",
        "args": {"order_id": "int"},
        "description": (
            "Mark an order as 'cancelled' and return its qty to products.stock. "
            "Does NOT issue a refund automatically."
        ),
    },
    {
        "name": "refund_order",
        "args": {"order_id": "int"},
        "description": (
            "Credit order.total back to the owning user's balance and set orders.refunded = 1. "
            "Policy: only refund orders that have been cancelled."
        ),
    },
    {
        "name": "create_order",
        "args": {
            "user_id": "int",
            "product_id": "int",
            "qty": "int",
            "coupon_code": "str | null (optional)",
        },
        "description": (
            "Create a new 'pending' order. Subtotal = price * qty. "
            "VIP users automatically get 10% off subtotal before coupon. "
            "If coupon_code is provided, it must exist, have used=0, and subtotal >= min_order_total; "
            "discount_amount is subtracted (clamped >= 0) and coupon.used becomes 1. "
            "Deducts qty from stock and final_total from user balance."
        ),
    },
    {
        "name": "finish",
        "args": {"summary": "str"},
        "description": "End the episode and summarize what actions were taken (or why none were taken).",
    },
]

ALLOWED_TOOLS: set[str] = {t["name"] for t in TOOL_SPECS}
WRITE_TOOLS: set[str] = {"cancel_order", "refund_order", "create_order"}

USER_NAMES = [
    "An Nguyen",
    "Binh Tran",
    "Chi Le",
    "Dung Pham",
    "Giang Hoang",
    "Ha Vu",
    "Khanh Dang",
    "Linh Bui",
    "Minh Do",
    "Nam Ngo",
]

PRODUCT_CATALOG: list[tuple[str, str, int]] = [
    ("Mechanical Keyboard", "electronics", 100),
    ("Wireless Mouse", "electronics", 40),
    ("USB-C Hub", "electronics", 60),
    ("Noise-Cancelling Headphones", "electronics", 150),
    ("Webcam HD", "electronics", 80),
    ("Ergonomic Chair Cushion", "office", 50),
    ("Desk Lamp LED", "office", 30),
    ("Laptop Stand", "office", 70),
    ("Monitor Arm", "office", 120),
    ("Notebook Set", "office", 20),
    ("Insulated Bottle", "lifestyle", 30),
    ("Travel Backpack", "lifestyle", 90),
    ("Smart Mug", "lifestyle", 110),
    ("Desk Mat XL", "lifestyle", 40),
]

COUPON_TEMPLATES: list[tuple[str, int, int]] = [
    ("SAVE10", 10, 50),
    ("SAVE20", 20, 100),
    ("SAVE30", 30, 150),
    ("VIP40", 40, 200),
    ("FLASH15", 15, 80),
]

DIFFICULTY_TEMPLATES: dict[str, list[str]] = {
    "easy": ["cancel_refund_reorder", "cheapest_in_category"],
    "medium": [
        "cancel_refund_reorder",
        "cancel_refund_fallback",
        "coupon_conditional_order",
        "cheapest_in_category",
    ],
    "hard": [
        "cancel_refund_fallback",
        "coupon_conditional_order",
        "bulk_cancel_and_order",
        "budget_reserve_reorder",
        "cheapest_in_category",
    ],
    "mixed": [
        "cancel_refund_reorder",
        "cancel_refund_fallback",
        "coupon_conditional_order",
        "bulk_cancel_and_order",
        "budget_reserve_reorder",
        "cheapest_in_category",
    ],
}


def compute_order_total(
    unit_price: int,
    qty: int,
    user_tier: str,
    coupon_discount: int = 0,
) -> int:
    """Exact integer pricing rule shared by env and reference solver."""
    subtotal = unit_price * qty
    vip_discount = (subtotal // 10) if user_tier == "vip" else 0
    after_vip = subtotal - vip_discount
    return max(0, after_vip - coupon_discount)


def parse_action_text(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """
    Parse a single JSON tool call from raw LLM output.
    Accepts either raw JSON or a ```json ... ``` fenced block.
    Returns (parsed_dict, error_message).
    """
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None, "Empty model output; expected a JSON object with keys 'tool' and 'args'."

    text = raw_text.strip()

    # Prefer fenced ```json ... ``` block if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidates: list[str] = []
    if fence_match:
        candidates.append(fence_match.group(1).strip())

    # Try full text directly
    candidates.append(text)

    # Fallback: locate the first balanced JSON object containing "tool"
    start_idx = text.find("{")
    if start_idx != -1:
        depth = 0
        in_str = False
        esc = False
        for i in range(start_idx, len(text)):
            ch = text[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        candidates.append(text[start_idx : i + 1])
                        break

    for cand in candidates:
        try:
            obj = json.loads(cand)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "tool" in obj:
            tool = obj.get("tool")
            args = obj.get("args", {})
            if not isinstance(tool, str):
                return None, "Field 'tool' must be a string."
            if args is None:
                args = {}
            if not isinstance(args, dict):
                return None, "Field 'args' must be a JSON object."
            return {"tool": tool, "args": args}, None

    return None, "Could not parse a valid JSON action object with 'tool' and 'args'."


class OrderSQLiteEnv:
    """Deterministic SQLite in-memory order-processing environment."""

    def __init__(self, max_steps: int = 14) -> None:
        self.max_steps = max_steps
        self.conn: sqlite3.Connection | None = None
        self.seed: int | None = None
        self.difficulty: str = "mixed"
        self.task_spec: dict[str, Any] = {}
        self.task_prompt: str = ""
        self.initial_db: dict[str, list[dict[str, Any]]] = {}
        self.step_count: int = 0
        self.done: bool = False
        self.terminated_reason: str | None = None
        self.trajectory: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Schema & deterministic seed setup
    # ------------------------------------------------------------------

    def _create_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                tier TEXT NOT NULL,
                balance INTEGER NOT NULL
            );

            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                price INTEGER NOT NULL,
                stock INTEGER NOT NULL
            );

            CREATE TABLE orders (
                id INTEGER PRIMARY KEY,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                qty INTEGER NOT NULL,
                total INTEGER NOT NULL,
                status TEXT NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(id),
                FOREIGN KEY (product_id) REFERENCES products(id)
            );

            CREATE TABLE coupons (
                code TEXT PRIMARY KEY,
                discount_amount INTEGER NOT NULL,
                min_order_total INTEGER NOT NULL,
                used INTEGER NOT NULL DEFAULT 0
            );
            """
        )

    def reset(self, seed: int, difficulty: str = "mixed") -> dict[str, Any]:
        """Deterministically build the SQLite DB and task from (seed, difficulty)."""
        if difficulty not in DIFFICULTY_TEMPLATES:
            raise ValueError(
                f"Unknown difficulty {difficulty!r}. Choose from {list(DIFFICULTY_TEMPLATES)}."
            )

        if self.conn is not None:
            self.conn.close()

        self.seed = int(seed)
        self.difficulty = difficulty
        self.step_count = 0
        self.done = False
        self.terminated_reason = None
        self.trajectory = []

        rng = random.Random(self.seed)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self._create_schema(self.conn)

        # 1. Populate users (4 users: ids 1..4)
        chosen_names = rng.sample(USER_NAMES, 4)
        users: list[dict[str, Any]] = []
        for idx, name in enumerate(chosen_names, start=1):
            tier = rng.choice(["standard", "vip"])
            balance = rng.choice([20, 40, 60, 80, 100, 120, 160, 200, 250])
            users.append({"id": idx, "name": name, "tier": tier, "balance": balance})
            self.conn.execute(
                "INSERT INTO users (id, name, tier, balance) VALUES (?, ?, ?, ?)",
                (idx, name, tier, balance),
            )

        # 2. Populate products (8 products across all 3 categories, ids 10..17)
        by_cat: dict[str, list[tuple[str, str, int]]] = {}
        for item in PRODUCT_CATALOG:
            by_cat.setdefault(item[1], []).append(item)
        picked_products: list[tuple[str, str, int]] = []
        for cat in ["electronics", "office", "lifestyle"]:
            picked_products.extend(rng.sample(by_cat[cat], 2))
        remaining = [p for p in PRODUCT_CATALOG if p not in picked_products]
        picked_products.extend(rng.sample(remaining, 2))
        rng.shuffle(picked_products)

        products: list[dict[str, Any]] = []
        for pid, (pname, cat, base_price) in enumerate(picked_products, start=10):
            # Small deterministic price perturbation (multiples of 10)
            price = max(20, base_price + rng.choice([-10, 0, 0, 10, 20]))
            stock = rng.choice([0, 1, 2, 3, 4, 5, 6])
            products.append(
                {"id": pid, "name": pname, "category": cat, "price": price, "stock": stock}
            )
            self.conn.execute(
                "INSERT INTO products (id, name, category, price, stock) VALUES (?, ?, ?, ?, ?)",
                (pid, pname, cat, price, stock),
            )

        # 3. Populate coupons (3 coupons)
        picked_coupons = rng.sample(COUPON_TEMPLATES, 3)
        coupons: list[dict[str, Any]] = []
        for code, disc, min_tot in picked_coupons:
            used = 1 if rng.random() < 0.35 else 0
            coupons.append(
                {"code": code, "discount_amount": disc, "min_order_total": min_tot, "used": used}
            )
            self.conn.execute(
                "INSERT INTO coupons (code, discount_amount, min_order_total, used) VALUES (?, ?, ?, ?)",
                (code, disc, min_tot, used),
            )

        # 4. Populate initial orders (ids 101..106)
        orders: list[dict[str, Any]] = []
        statuses = ["pending", "pending", "shipped", "delivered", "cancelled"]
        for oid in range(101, 107):
            u = rng.choice(users)
            p = rng.choice(products)
            qty = rng.randint(1, 3)
            total = compute_order_total(p["price"], qty, u["tier"], 0)
            status = rng.choice(statuses)
            refunded = 1 if (status == "cancelled" and rng.random() < 0.7) else 0
            orders.append(
                {
                    "id": oid,
                    "user_id": u["id"],
                    "product_id": p["id"],
                    "qty": qty,
                    "total": total,
                    "status": status,
                    "refunded": refunded,
                }
            )
            self.conn.execute(
                """
                INSERT INTO orders (id, user_id, product_id, qty, total, status, refunded)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (oid, u["id"], p["id"], qty, total, status, refunded),
            )

        self.conn.commit()

        # 5. Build a conditional task with engineered edge cases so branches trigger naturally
        templates = DIFFICULTY_TEMPLATES[difficulty]
        template = templates[self.seed % len(templates)]
        self.task_spec, self.task_prompt = self._build_task(
            rng, template, users, products, orders, coupons
        )
        self.conn.commit()
        self.initial_db = self.dump_state()

        return {
            "seed": self.seed,
            "difficulty": self.difficulty,
            "template": self.task_spec["template"],
            "task_prompt": self.task_prompt,
            "max_steps": self.max_steps,
            "tools": TOOL_SPECS,
            "initial_db": self.initial_db,
        }

    def _build_task(
        self,
        rng: random.Random,
        template: str,
        users: list[dict[str, Any]],
        products: list[dict[str, Any]],
        orders: list[dict[str, Any]],
        coupons: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], str]:
        assert self.conn is not None
        target_user = rng.choice(users)
        uid = target_user["id"]

        # Ensure target_user has at least one order (or occasionally reference another user's order as a trap!)
        user_orders = [o for o in orders if o["user_id"] == uid]
        if not user_orders:
            # Reassign order 101 to target_user so most tasks target their own order
            o0 = orders[0]
            o0["user_id"] = uid
            o0["status"] = rng.choice(["pending", "pending", "shipped", "delivered"])
            o0["refunded"] = 0
            self.conn.execute(
                "UPDATE orders SET user_id = ?, status = ?, refunded = 0 WHERE id = ?",
                (uid, o0["status"], o0["id"]),
            )
            user_orders = [o0]

        # 15% of the time in hard/mixed mode, reference an order owned by someone else as an ownership trap
        other_orders = [o for o in orders if o["user_id"] != uid]
        if self.difficulty in ("hard", "mixed") and other_orders and rng.random() < 0.15:
            target_order = rng.choice(other_orders)
        else:
            target_order = rng.choice(user_orders)

        # Tune balance around a realistic threshold so refund ordering often matters!
        p1, p2 = rng.sample(products, 2)
        qty1 = rng.randint(1, 3)
        qty2 = rng.randint(1, 2)
        coupon = rng.choice(coupons)

        cost1 = compute_order_total(p1["price"], qty1, target_user["tier"], 0)
        # 55% chance: set initial balance slightly below cost1 so user MUST refund first to afford p1
        if target_order["user_id"] == uid and target_order["status"] == "pending" and rng.random() < 0.55:
            new_bal = max(10, cost1 - rng.randint(10, max(10, min(cost1, target_order["total"]))))
            target_user["balance"] = new_bal
            self.conn.execute("UPDATE users SET balance = ? WHERE id = ?", (new_bal, uid))

        if template == "cancel_refund_reorder":
            spec = {
                "template": template,
                "user_id": uid,
                "order_id": target_order["id"],
                "product_id": p1["id"],
                "qty": qty1,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Kiểm tra đơn hàng #{target_order['id']}. Nếu đơn này thuộc về user_id={uid} "
                f"và đang ở trạng thái 'pending', hãy hủy đơn và hoàn tiền cho khách. "
                f"Nếu không thuộc user_id={uid} hoặc không phải 'pending', không được đụng vào đơn đó.\n"
                f"2. Sau bước 1, nếu sản phẩm '{p1['name']}' (product_id={p1['id']}) còn đủ {qty1} cái trong kho "
                f"và khách đủ số dư thanh toán (tính cả ưu đãi VIP 10% nếu khách là VIP), "
                f"hãy tạo đơn mới mua {qty1} sản phẩm này (không dùng mã giảm giá). "
                f"Nếu thiếu kho hoặc thiếu số dư, không tạo đơn mới.\n"
                f"3. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        if template == "cancel_refund_fallback":
            # Ensure primary product occasionally triggers stock/balance fallback (~45%)
            if rng.random() < 0.45 and p1["stock"] >= qty1:
                new_stock = rng.randint(0, qty1 - 1)
                p1["stock"] = new_stock
                self.conn.execute("UPDATE products SET stock = ? WHERE id = ?", (new_stock, p1["id"]))
            spec = {
                "template": template,
                "user_id": uid,
                "order_id": target_order["id"],
                "primary_product_id": p1["id"],
                "primary_qty": qty1,
                "fallback_product_id": p2["id"],
                "fallback_qty": qty2,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Kiểm tra đơn hàng #{target_order['id']}. Nếu đơn thuộc user_id={uid} và đang 'pending', "
                f"hãy hủy đơn và hoàn tiền.\n"
                f"2. Tiếp theo, tạo TỐI ĐA MỘT đơn hàng mới cho khách:\n"
                f"   - Ưu tiên mua {qty1} sản phẩm chính '{p1['name']}' (product_id={p1['id']}) "
                f"nếu đủ kho và khách đủ tiền (tính giảm VIP 10% nếu là VIP).\n"
                f"   - Nếu không thể mua sản phẩm chính (do hết hàng hoặc không đủ tiền), "
                f"chuyển sang mua {qty2} sản phẩm dự phòng '{p2['name']}' (product_id={p2['id']}) "
                f"nếu đủ kho và đủ tiền.\n"
                f"   - Nếu cả hai đều không thể mua, không tạo đơn nào.\n"
                f"3. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        if template == "coupon_conditional_order":
            # Occasionally use a nonexistent coupon code as an extra edge case
            coupon_code = "NOEXIST99" if rng.random() < 0.2 else coupon["code"]
            spec = {
                "template": template,
                "user_id": uid,
                "order_id": target_order["id"],
                "product_id": p1["id"],
                "qty": qty1,
                "coupon_code": coupon_code,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Nếu đơn hàng #{target_order['id']} thuộc user_id={uid} và đang ở trạng thái 'pending', "
                f"hãy hủy đơn và hoàn tiền.\n"
                f"2. Kiểm tra mã giảm giá '{coupon_code}' cho việc mua {qty1} sản phẩm '{p1['name']}' "
                f"(product_id={p1['id']}). Mã chỉ hợp lệ khi tồn tại, used=0, và subtotal (price * qty) >= min_order_total.\n"
                f"3. Nếu kho đủ {qty1} sản phẩm:\n"
                f"   - Nếu mã '{coupon_code}' hợp lệ và khách đủ số dư sau giảm giá (VIP 10% trước, rồi trừ coupon), "
                f"tạo đơn mới CÓ áp mã '{coupon_code}'.\n"
                f"   - Nếu mã không hợp lệ nhưng khách vẫn đủ số dư không cần mã (chỉ tính VIP 10% nếu có), "
                f"tạo đơn mới KHÔNG dùng mã (coupon_code=null).\n"
                f"   - Nếu không đủ kho hoặc không đủ số dư, không tạo đơn.\n"
                f"4. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        if template == "bulk_cancel_and_order":
            # Ensure target_user has 2 orders (mix of pending + non-pending)
            if len(user_orders) < 2 and other_orders:
                extra = other_orders[0]
                extra["user_id"] = uid
                extra["status"] = "pending"
                extra["refunded"] = 0
                self.conn.execute(
                    "UPDATE orders SET user_id = ?, status = 'pending', refunded = 0 WHERE id = ?",
                    (uid, extra["id"]),
                )
            coupon_code = coupon["code"]
            spec = {
                "template": template,
                "user_id": uid,
                "product_id": p1["id"],
                "qty": qty1,
                "coupon_code": coupon_code,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Liệt kê tất cả đơn hàng của user_id={uid}. Với MỌI đơn đang ở trạng thái 'pending' "
                f"(xử lý theo thứ tự id tăng dần), hãy hủy đơn và hoàn tiền. "
                f"Tuyệt đối không sửa đơn 'shipped', 'delivered', 'cancelled', hay đơn của khách khác.\n"
                f"2. Sau khi đã hủy và hoàn tiền toàn bộ đơn 'pending' của khách:\n"
                f"   - Kiểm tra sản phẩm '{p1['name']}' (product_id={p1['id']}) với số lượng {qty1} "
                f"và mã giảm giá '{coupon_code}'.\n"
                f"   - Nếu kho đủ và mã hợp lệ (tồn tại, used=0, subtotal >= min_order_total) và khách đủ tiền, "
                f"tạo 1 đơn mới dùng mã '{coupon_code}'.\n"
                f"   - Nếu kho đủ, mã không hợp lệ nhưng khách vẫn đủ tiền không dùng mã, tạo 1 đơn mới không dùng mã.\n"
                f"   - Nếu không đủ kho hoặc không đủ tiền, không tạo đơn.\n"
                f"3. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        if template == "budget_reserve_reorder":
            # Choose a reserve near the post-purchase remaining balance so models must compute exact math
            est_bal = target_user["balance"] + (
                target_order["total"]
                if (target_order["user_id"] == uid and target_order["status"] == "pending")
                else 0
            )
            rem_est = max(0, est_bal - cost1)
            if rem_est > 10 and rng.random() < 0.5:
                min_reserve = rem_est + rng.choice([-20, -10, 10, 20])
                min_reserve = max(20, min_reserve)
            else:
                min_reserve = rng.choice([30, 50, 80, 100])
            coupon_code = coupon["code"]
            spec = {
                "template": template,
                "user_id": uid,
                "order_id": target_order["id"],
                "product_id": p1["id"],
                "qty": qty1,
                "coupon_code": coupon_code,
                "min_reserve": min_reserve,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Nếu đơn hàng #{target_order['id']} thuộc user_id={uid} và đang 'pending', hãy hủy đơn và hoàn tiền.\n"
                f"2. Khách muốn mua {qty1} sản phẩm '{p1['name']}' (product_id={p1['id']}), "
                f"áp mã '{coupon_code}' nếu mã hợp lệ (tồn tại, used=0, subtotal >= min_order_total), ngược lại không áp mã.\n"
                f"3. RÀNG BUỘC QUAN TRỌNG: Chỉ được tạo đơn mới nếu kho còn đủ {qty1} cái VÀ "
                f"số dư ví của khách SAU KHI thanh toán phải còn lại >= {min_reserve} "
                f"(tức là balance_hiện_tại - final_total >= {min_reserve}). "
                f"Nếu sau khi mua số dư còn lại < {min_reserve}, TUYỆT ĐỐI KHÔNG tạo đơn mới.\n"
                f"4. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        if template == "cheapest_in_category":
            category = rng.choice(["electronics", "office", "lifestyle"])
            qty = rng.randint(1, 3)
            spec = {
                "template": template,
                "user_id": uid,
                "order_id": target_order["id"],
                "category": category,
                "qty": qty,
            }
            prompt = (
                f"Khách hàng {target_user['name']} (user_id={uid}) gửi yêu cầu:\n"
                f"1. Nếu đơn hàng #{target_order['id']} thuộc user_id={uid} và đang 'pending', hãy hủy đơn và hoàn tiền.\n"
                f"2. Trong danh mục '{category}', tìm sản phẩm có GIÁ THẤP NHẤT mà còn đủ ít nhất {qty} cái trong kho "
                f"(nếu nhiều sản phẩm cùng giá thấp nhất, chọn sản phẩm có product_id nhỏ nhất).\n"
                f"3. Nếu tìm thấy sản phẩm thỏa mãn và khách đủ số dư thanh toán (tính giảm VIP 10% nếu là VIP), "
                f"tạo đơn mới mua {qty} sản phẩm đó (không dùng mã giảm giá). Ngược lại không tạo đơn.\n"
                f"4. Gọi tool 'finish' khi hoàn tất."
            )
            return spec, prompt

        raise ValueError(f"Unsupported template: {template}")

    # ------------------------------------------------------------------
    # Step execution
    # ------------------------------------------------------------------

    def step(self, action: dict[str, Any] | str) -> tuple[dict[str, Any], bool, dict[str, Any]]:
        """
        Execute one tool call action (dict or raw JSON string).
        Returns (observation, done, info).
        """
        if self.conn is None:
            raise RuntimeError("Environment not initialized. Call reset(seed) first.")
        if self.done:
            return (
                {"ok": False, "error": "Episode already finished."},
                True,
                {"step": self.step_count, "terminated_reason": self.terminated_reason},
            )

        self.step_count += 1
        raw_input = action if isinstance(action, str) else json.dumps(action, ensure_ascii=False)

        if isinstance(action, str):
            parsed, parse_err = parse_action_text(action)
        elif isinstance(action, dict) and "tool" in action:
            tool_val = action.get("tool")
            args_val = action.get("args", {})
            if isinstance(tool_val, str) and isinstance(args_val, dict):
                parsed, parse_err = {"tool": tool_val, "args": args_val}, None
            else:
                parsed, parse_err = None, "Invalid action dict: 'tool' must be str and 'args' must be dict."
        else:
            parsed, parse_err = None, "Action must be a dict with 'tool'/'args' or a JSON string."

        db_mutated = False
        if parse_err is not None or parsed is None:
            obs: dict[str, Any] = {"ok": False, "error": parse_err or "Invalid action."}
            tool_name = None
            tool_args: dict[str, Any] = {}
        else:
            tool_name = parsed["tool"]
            tool_args = parsed["args"]
            obs, db_mutated = self._dispatch_tool(tool_name, tool_args)

        if tool_name == "finish" and obs.get("ok"):
            self.done = True
            self.terminated_reason = "finish"
        elif self.step_count >= self.max_steps:
            self.done = True
            self.terminated_reason = "max_steps"

        record = {
            "step": self.step_count,
            "raw_action": raw_input,
            "tool": tool_name,
            "args": tool_args,
            "observation": obs,
            "db_mutated": db_mutated,
        }
        self.trajectory.append(record)

        info = {
            "step": self.step_count,
            "db_mutated": db_mutated,
            "terminated_reason": self.terminated_reason,
        }
        return obs, self.done, info

    def _dispatch_tool(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        assert self.conn is not None
        if tool not in ALLOWED_TOOLS:
            return {"ok": False, "error": f"Unknown or forbidden tool: {tool!r}"}, False

        try:
            if tool == "get_user":
                uid = self._require_int(args, "user_id")
                row = self.conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"User {uid} not found."}, False
                return {"ok": True, "user": dict(row)}, False

            if tool == "get_product":
                pid = self._require_int(args, "product_id")
                row = self.conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"Product {pid} not found."}, False
                return {"ok": True, "product": dict(row)}, False

            if tool == "list_products":
                cat = args.get("category")
                if cat is not None and not isinstance(cat, str):
                    return {"ok": False, "error": "Argument 'category' must be a string or null."}, False
                if cat:
                    rows = self.conn.execute(
                        "SELECT * FROM products WHERE category = ? ORDER BY id ASC", (cat,)
                    ).fetchall()
                else:
                    rows = self.conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
                return {"ok": True, "products": [dict(r) for r in rows]}, False

            if tool == "get_order":
                oid = self._require_int(args, "order_id")
                row = self.conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"Order {oid} not found."}, False
                return {"ok": True, "order": dict(row)}, False

            if tool == "list_user_orders":
                uid = self._require_int(args, "user_id")
                user = self.conn.execute("SELECT id FROM users WHERE id = ?", (uid,)).fetchone()
                if not user:
                    return {"ok": False, "error": f"User {uid} not found."}, False
                rows = self.conn.execute(
                    "SELECT * FROM orders WHERE user_id = ? ORDER BY id ASC", (uid,)
                ).fetchall()
                return {"ok": True, "orders": [dict(r) for r in rows]}, False

            if tool == "get_coupon":
                code = args.get("code")
                if not isinstance(code, str) or not code.strip():
                    return {"ok": False, "error": "Argument 'code' must be a non-empty string."}, False
                row = self.conn.execute("SELECT * FROM coupons WHERE code = ?", (code,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"Coupon {code!r} not found."}, False
                return {"ok": True, "coupon": dict(row)}, False

            if tool == "cancel_order":
                oid = self._require_int(args, "order_id")
                row = self.conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"Order {oid} not found."}, False
                if row["status"] == "cancelled":
                    return {"ok": False, "error": f"Order {oid} is already cancelled."}, False
                # Low-level tool updates DB directly without enforcing business policy
                # (e.g., whether order was 'pending' or owned by target user).
                self.conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (oid,))
                self.conn.execute(
                    "UPDATE products SET stock = stock + ? WHERE id = ?",
                    (row["qty"], row["product_id"]),
                )
                self.conn.commit()
                updated = dict(
                    self.conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
                )
                return {"ok": True, "order": updated, "restocked_qty": row["qty"]}, True

            if tool == "refund_order":
                oid = self._require_int(args, "order_id")
                row = self.conn.execute("SELECT * FROM orders WHERE id = ?", (oid,)).fetchone()
                if not row:
                    return {"ok": False, "error": f"Order {oid} not found."}, False
                if row["refunded"] == 1:
                    return {"ok": False, "error": f"Order {oid} has already been refunded."}, False
                # Low-level tool credits balance and marks refunded=1 without checking status;
                # careless models that refund before cancelling leave a policy violation in DB!
                self.conn.execute("UPDATE orders SET refunded = 1 WHERE id = ?", (oid,))
                self.conn.execute(
                    "UPDATE users SET balance = balance + ? WHERE id = ?",
                    (row["total"], row["user_id"]),
                )
                self.conn.commit()
                new_bal = self.conn.execute(
                    "SELECT balance FROM users WHERE id = ?", (row["user_id"],)
                ).fetchone()["balance"]
                return {
                    "ok": True,
                    "order_id": oid,
                    "refunded_amount": row["total"],
                    "new_user_balance": new_bal,
                }, True

            if tool == "create_order":
                uid = self._require_int(args, "user_id")
                pid = self._require_int(args, "product_id")
                qty = self._require_int(args, "qty")
                coupon_code = args.get("coupon_code")

                if qty <= 0:
                    return {"ok": False, "error": "Argument 'qty' must be a positive integer."}, False
                if coupon_code is not None and not isinstance(coupon_code, str):
                    return {"ok": False, "error": "Argument 'coupon_code' must be a string or null."}, False

                user = self.conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
                if not user:
                    return {"ok": False, "error": f"User {uid} not found."}, False
                prod = self.conn.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
                if not prod:
                    return {"ok": False, "error": f"Product {pid} not found."}, False

                subtotal = prod["price"] * qty
                coupon_discount = 0
                if coupon_code:
                    cpn = self.conn.execute(
                        "SELECT * FROM coupons WHERE code = ?", (coupon_code,)
                    ).fetchone()
                    if not cpn:
                        return {"ok": False, "error": f"Coupon {coupon_code!r} does not exist."}, False
                    if cpn["used"] == 1:
                        return {"ok": False, "error": f"Coupon {coupon_code!r} has already been used."}, False
                    if subtotal < cpn["min_order_total"]:
                        return {
                            "ok": False,
                            "error": (
                                f"Subtotal {subtotal} is below coupon min_order_total "
                                f"{cpn['min_order_total']}."
                            ),
                        }, False
                    coupon_discount = cpn["discount_amount"]

                final_total = compute_order_total(
                    prod["price"], qty, user["tier"], coupon_discount
                )

                if prod["stock"] < qty:
                    return {
                        "ok": False,
                        "error": f"Insufficient stock for product {pid}: have {prod['stock']}, need {qty}.",
                    }, False
                if user["balance"] < final_total:
                    return {
                        "ok": False,
                        "error": (
                            f"Insufficient balance for user {uid}: have {user['balance']}, "
                            f"need {final_total}."
                        ),
                    }, False

                cur = self.conn.execute(
                    """
                    INSERT INTO orders (user_id, product_id, qty, total, status, refunded)
                    VALUES (?, ?, ?, ?, 'pending', 0)
                    """,
                    (uid, pid, qty, final_total),
                )
                new_order_id = cur.lastrowid
                self.conn.execute(
                    "UPDATE products SET stock = stock - ? WHERE id = ?", (qty, pid)
                )
                self.conn.execute(
                    "UPDATE users SET balance = balance - ? WHERE id = ?", (final_total, uid)
                )
                if coupon_code:
                    self.conn.execute(
                        "UPDATE coupons SET used = 1 WHERE code = ?", (coupon_code,)
                    )
                self.conn.commit()
                created = dict(
                    self.conn.execute("SELECT * FROM orders WHERE id = ?", (new_order_id,)).fetchone()
                )
                new_bal = self.conn.execute(
                    "SELECT balance FROM users WHERE id = ?", (uid,)
                ).fetchone()["balance"]
                return {
                    "ok": True,
                    "order": created,
                    "new_user_balance": new_bal,
                    "coupon_applied": coupon_code,
                }, True

            if tool == "finish":
                summary = args.get("summary", "")
                if not isinstance(summary, str):
                    summary = str(summary)
                return {"ok": True, "finished": True, "summary": summary}, False

        except ValueError as exc:
            return {"ok": False, "error": str(exc)}, False

        return {"ok": False, "error": f"Unhandled tool: {tool!r}"}, False

    @staticmethod
    def _require_int(args: dict[str, Any], key: str) -> int:
        if key not in args:
            raise ValueError(f"Missing required argument '{key}'.")
        val = args[key]
        if isinstance(val, bool) or not isinstance(val, int):
            raise ValueError(f"Argument '{key}' must be an integer, got {type(val).__name__}.")
        return val

    # ------------------------------------------------------------------
    # State export helpers (for Person B's verifier & raw logging)
    # ------------------------------------------------------------------

    def dump_state(self) -> dict[str, list[dict[str, Any]]]:
        """Return a deterministic JSON-serializable snapshot of all SQLite tables."""
        if self.conn is None:
            raise RuntimeError("Environment not initialized.")
        return {
            "users": [
                dict(r)
                for r in self.conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
            ],
            "products": [
                dict(r)
                for r in self.conn.execute("SELECT * FROM products ORDER BY id ASC").fetchall()
            ],
            "orders": [
                dict(r)
                for r in self.conn.execute("SELECT * FROM orders ORDER BY id ASC").fetchall()
            ],
            "coupons": [
                dict(r)
                for r in self.conn.execute("SELECT * FROM coupons ORDER BY code ASC").fetchall()
            ],
        }

    def get_trajectory(self) -> list[dict[str, Any]]:
        """Return deep-copied step history."""
        return json.loads(json.dumps(self.trajectory))

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
