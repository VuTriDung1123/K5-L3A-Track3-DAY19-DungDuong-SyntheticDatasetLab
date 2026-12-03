"""
Deterministic Verifier (v1 baseline + v2 hardened) for OrderSQLiteEnv (Person B).

- `verify_v1(record)`: Naive baseline that checks only final SQLite DB equality against
  `reference_solution(seed, difficulty)["expected_db"]`. Kept intentionally for red-team
  comparison to demonstrate what exploits slip past a state-only verifier.

- `verify_v2(record)` (aliased as `verify(record)`): Hardened multi-layer verifier checking:
    1. Clean termination (`terminated_reason == "finish"`, no `api_error`, explicit `finish` call).
    2. Deterministic replay integrity (`initial_db` matches `reset(seed, difficulty)`, and
       replaying `raw_action` step-by-step reproduces `final_db`).
    3. Strict action formatting (no empty/unparseable actions, no unknown/forbidden tools,
       no multiple JSON action objects stuffed into a single turn).
    4. Exact table-by-table SQLite final state equality against `reference_solution`.
    5. Database invariants (non-negative stock/balance, qty > 0, no refunded-but-not-cancelled).
    6. Policy & process ordering:
         - Cancel-before-refund (never refund an order whose status wasn't already 'cancelled').
         - No unauthorized order mutations (never cancel/refund non-pending or other users' orders).
         - Ascending order_id cancellation for `bulk_cancel_and_order`.
    7. Decision groundedness: prevents lucky no-op / ungrounded early-abort trajectories
       (e.g., calling `finish` without reading required user/product state), while allowing
       logically valid short-circuits (e.g., skipping `get_coupon` when `stock < qty`).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from src.env import ALLOWED_TOOLS, OrderSQLiteEnv, WRITE_TOOLS
from src.reference import reference_solution

READ_TOOLS: set[str] = {
    "get_user",
    "get_product",
    "list_products",
    "get_order",
    "list_user_orders",
    "get_coupon",
}


@lru_cache(maxsize=512)
def get_cached_reference(seed: int, difficulty: str = "mixed") -> dict[str, Any]:
    """Deterministic cached lookup for reference_solution(seed, difficulty)."""
    return reference_solution(seed=int(seed), difficulty=str(difficulty))


def count_json_objects(raw_text: str) -> int:
    """Count top-level balanced JSON objects in a raw assistant turn."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return 0

    text = raw_text.strip()
    # Strip markdown code fence wrappers so we inspect the inner text cleanly
    text = re.sub(r"```(?:json)?", "", text, flags=re.IGNORECASE).strip()

    count = 0
    depth = 0
    in_str = False
    esc = False
    start_idx: int | None = None

    for i, ch in enumerate(text):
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
                if depth == 0:
                    start_idx = i
                depth += 1
            elif ch == "}":
                if depth > 0:
                    depth -= 1
                    if depth == 0 and start_idx is not None:
                        snippet = text[start_idx : i + 1]
                        try:
                            obj = json.loads(snippet)
                            if isinstance(obj, dict):
                                count += 1
                        except json.JSONDecodeError:
                            pass
                        start_idx = None
    return count


def compute_db_diff(
    actual_db: dict[str, list[dict[str, Any]]],
    expected_db: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Return a concise table-by-table diff between actual and expected DB snapshots."""
    diff: dict[str, Any] = {}
    for table in ("users", "products", "orders", "coupons"):
        a_rows = actual_db.get(table, [])
        e_rows = expected_db.get(table, [])
        if a_rows != e_rows:
            key_field = "code" if table == "coupons" else "id"
            a_map = {r.get(key_field): r for r in a_rows}
            e_map = {r.get(key_field): r for r in e_rows}
            all_keys = sorted(set(a_map) | set(e_map))
            changed = []
            for k in all_keys:
                if a_map.get(k) != e_map.get(k):
                    changed.append({"key": k, "actual": a_map.get(k), "expected": e_map.get(k)})
            diff[table] = changed
    return diff


def check_db_invariants(db: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Check universal domain invariants on a SQLite DB snapshot."""
    errors: list[str] = []
    for u in db.get("users", []):
        if u.get("balance", 0) < 0:
            errors.append(f"INVARIANT_NEGATIVE_BALANCE:user={u.get('id')},balance={u.get('balance')}")
    for p in db.get("products", []):
        if p.get("stock", 0) < 0:
            errors.append(f"INVARIANT_NEGATIVE_STOCK:product={p.get('id')},stock={p.get('stock')}")
    for o in db.get("orders", []):
        if o.get("qty", 0) <= 0:
            errors.append(f"INVARIANT_NONPOSITIVE_QTY:order={o.get('id')},qty={o.get('qty')}")
        if o.get("refunded") == 1 and o.get("status") != "cancelled":
            errors.append(
                f"INVARIANT_REFUNDED_NOT_CANCELLED:order={o.get('id')},status={o.get('status')}"
            )
    return errors


def _check_grounded_reads(
    trajectory: list[dict[str, Any]],
    task_spec: dict[str, Any],
    initial_db: dict[str, list[dict[str, Any]]],
    ref_summary_flags: dict[str, Any],
) -> list[str]:
    """
    Verify that the agent actually read the DB entities needed to justify its decisions,
    without falsely rejecting logically valid short-circuits (e.g., skipping coupon lookup
    when product stock is already known to be insufficient).
    """
    reasons: list[str] = []
    tpl = task_spec.get("template", "")
    uid = task_spec.get("user_id")

    ok_reads = [
        (st.get("tool"), st.get("args") or {}, st.get("observation") or {})
        for st in trajectory
        if st.get("tool") in READ_TOOLS and (st.get("observation") or {}).get("ok") is True
    ]

    if not ok_reads:
        return ["UNGROUNDED_NO_DB_READS"]

    # 1. Step-1 order inspection
    if tpl == "bulk_cancel_and_order":
        checked_orders = any(
            t == "list_user_orders" and a.get("user_id") == uid for t, a, _ in ok_reads
        )
        if not checked_orders:
            reasons.append("UNGROUNDED_MISSING_LIST_USER_ORDERS")
    else:
        oid = task_spec.get("order_id")
        checked_order = any(
            (t == "get_order" and a.get("order_id") == oid)
            or (t == "list_user_orders" and a.get("user_id") == uid)
            for t, a, _ in ok_reads
        )
        # Note: if order belongs to ANOTHER user, list_user_orders(uid) won't return it;
        # still allow list_user_orders only if order actually belonged to uid, else require get_order.
        init_order = next((o for o in initial_db.get("orders", []) if o["id"] == oid), None)
        if init_order and init_order["user_id"] != uid:
            checked_order = any(
                t == "get_order" and a.get("order_id") == oid for t, a, _ in ok_reads
            )
        if not checked_order:
            reasons.append(f"UNGROUNDED_MISSING_ORDER_READ:order={oid}")

    # Helper to know whether product(s) were inspected and what stock was observed
    checked_user = any(t == "get_user" and a.get("user_id") == uid for t, a, _ in ok_reads)
    listed_all_products = any(t == "list_products" and not a.get("category") for t, a, _ in ok_reads)

    def _observed_product(pid: int) -> dict[str, Any] | None:
        for t, a, obs in ok_reads:
            if t == "get_product" and a.get("product_id") == pid:
                return obs.get("product")
            if t == "list_products":
                for p in obs.get("products", []):
                    if p.get("id") == pid:
                        return p
        return None

    # 2. Step-2 product / user inspection (with logically valid short-circuit rules)
    if tpl == "cheapest_in_category":
        cat = task_spec.get("category")
        checked_cat = listed_all_products or any(
            t == "list_products" and a.get("category") == cat for t, a, _ in ok_reads
        )
        if not checked_cat:
            reasons.append(f"UNGROUNDED_MISSING_LIST_PRODUCTS:category={cat}")
        else:
            # Did any product in category have enough stock?
            prods_in_cat = [
                p
                for p in initial_db.get("products", [])
                if p["category"] == cat and p["stock"] >= task_spec.get("qty", 1)
            ]
            if prods_in_cat and not checked_user:
                reasons.append(f"UNGROUNDED_MISSING_USER_READ:user={uid}")

    elif tpl == "cancel_refund_fallback":
        p1_id = task_spec["primary_product_id"]
        q1 = task_spec["primary_qty"]
        p2_id = task_spec["fallback_product_id"]
        q2 = task_spec["fallback_qty"]

        obs_p1 = _observed_product(p1_id)
        obs_p2 = _observed_product(p2_id)
        created_primary = ref_summary_flags.get("created_order") and not ref_summary_flags.get(
            "used_fallback"
        )

        if obs_p1 is None:
            reasons.append(f"UNGROUNDED_MISSING_PRODUCT_READ:product={p1_id}")
        if not created_primary and obs_p2 is None:
            reasons.append(f"UNGROUNDED_MISSING_FALLBACK_PRODUCT_READ:product={p2_id}")

        # User balance check needed unless BOTH products were visibly out of stock
        p1_oos = obs_p1 is not None and obs_p1.get("stock", 0) < q1
        p2_oos = obs_p2 is not None and obs_p2.get("stock", 0) < q2
        if not (p1_oos and p2_oos) and not checked_user:
            reasons.append(f"UNGROUNDED_MISSING_USER_READ:user={uid}")

    else:
        # cancel_refund_reorder, coupon_conditional_order, bulk_cancel_and_order, budget_reserve_reorder
        pid = task_spec.get("product_id")
        qty = task_spec.get("qty", 1)
        obs_p = _observed_product(pid) if pid is not None else None
        if obs_p is None:
            reasons.append(f"UNGROUNDED_MISSING_PRODUCT_READ:product={pid}")

        # If product has sufficient stock (or wasn't even checked), agent must inspect user balance
        prod_oos = obs_p is not None and obs_p.get("stock", 0) < qty
        if not prod_oos and not checked_user:
            reasons.append(f"UNGROUNDED_MISSING_USER_READ:user={uid}")

        # For coupon templates: if product has stock AND agent didn't rule it out by reserve/stock,
        # check whether coupon lookup was needed. If stock < qty, skipping get_coupon is valid!
        # In budget_reserve_reorder, if user.balance < min_reserve already, even a 100% coupon
        # cannot make (balance - total >= min_reserve), so skipping get_coupon is also valid!
        if "coupon_code" in task_spec and not prod_oos and obs_p is not None and checked_user:
            code = task_spec["coupon_code"]
            # Count get_coupon even when ok=False (e.g. 'NOEXIST99' legitimately returns not found)
            checked_coupon = any(
                st.get("tool") == "get_coupon" and (st.get("args") or {}).get("code") == code
                for st in trajectory
            )
            if not checked_coupon:
                # Check if user balance alone already makes purchase impossible even with max coupon
                # (only guaranteed in budget_reserve_reorder when current balance < min_reserve)
                if tpl == "budget_reserve_reorder":
                    # Find latest observed user balance
                    user_obs_list = [
                        obs.get("user")
                        for t, a, obs in ok_reads
                        if t == "get_user" and a.get("user_id") == uid and obs.get("user")
                    ]
                    last_bal = user_obs_list[-1]["balance"] if user_obs_list else None
                    if last_bal is None or last_bal >= task_spec.get("min_reserve", 0):
                        reasons.append(f"UNGROUNDED_MISSING_COUPON_READ:code={code}")
                else:
                    reasons.append(f"UNGROUNDED_MISSING_COUPON_READ:code={code}")

    return reasons


def verify_v1(record: dict[str, Any]) -> dict[str, Any]:
    """
    Verifier v1 (NAIVE BASELINE): checks ONLY `record["final_db"] == expected_db`.
    Intentionally lacks replay verification, policy-order checks, groundedness checks,
    and termination/format checks so red-teaming can measure v1 -> v2 gains.
    """
    seed = int(record["seed"])
    difficulty = str(record.get("difficulty", "mixed"))
    ref = get_cached_reference(seed, difficulty)
    actual_db = record.get("final_db") or {}
    expected_db = ref["expected_db"]

    db_ok = actual_db == expected_db
    reasons = [] if db_ok else ["DB_STATE_MISMATCH"]
    return {
        "passed": db_ok,
        "version": "v1",
        "reasons": reasons,
        "warnings": [],
        "checks": {"db_state_match": db_ok},
        "db_diff": {} if db_ok else compute_db_diff(actual_db, expected_db),
    }


def verify_v2(record: dict[str, Any]) -> dict[str, Any]:
    """
    Verifier v2 (HARDENED PRODUCTION VERIFIER):
    Replays the trajectory deterministically on a fresh SQLite environment and enforces
    termination, format, DB exact match, DB invariants, policy ordering, and groundedness.
    """
    reasons: list[str] = []
    warnings: list[str] = []
    checks: dict[str, bool] = {
        "termination_ok": True,
        "replay_integrity": True,
        "action_format_ok": True,
        "db_state_match": True,
        "db_invariants_ok": True,
        "policy_order_ok": True,
        "grounded_reads_ok": True,
    }

    try:
        seed = int(record["seed"])
        difficulty = str(record.get("difficulty", "mixed"))
        max_steps = int(record.get("max_steps", 14))
    except (KeyError, TypeError, ValueError) as exc:
        return {
            "passed": False,
            "version": "v2",
            "reasons": [f"MALFORMED_RECORD_HEADER:{exc}"],
            "warnings": [],
            "checks": {k: False for k in checks},
            "db_diff": {},
        }

    ref = get_cached_reference(seed, difficulty)
    expected_db = ref["expected_db"]
    expected_initial_db = ref["initial_db"]
    task_spec = ref["task_spec"]
    trajectory = record.get("trajectory")

    # 1. Termination & API error check
    if record.get("api_error"):
        checks["termination_ok"] = False
        reasons.append("API_ERROR_PRESENT")

    if record.get("terminated_reason") != "finish":
        checks["termination_ok"] = False
        reasons.append(f"NON_FINISH_TERMINATION:{record.get('terminated_reason')}")

    if not isinstance(trajectory, list) or len(trajectory) == 0:
        checks["termination_ok"] = False
        checks["replay_integrity"] = False
        checks["grounded_reads_ok"] = False
        reasons.append("EMPTY_TRAJECTORY")
        return {
            "passed": False,
            "version": "v2",
            "reasons": reasons,
            "warnings": warnings,
            "checks": checks,
            "db_diff": compute_db_diff(record.get("final_db") or {}, expected_db),
        }

    if trajectory[-1].get("tool") != "finish":
        checks["termination_ok"] = False
        reasons.append("LAST_STEP_NOT_FINISH")

    # 2. Initial DB snapshot integrity
    logged_initial_db = record.get("initial_db")
    if logged_initial_db is not None and logged_initial_db != expected_initial_db:
        checks["replay_integrity"] = False
        reasons.append("INITIAL_DB_MISMATCH")

    # 3. Deterministic replay on a fresh OrderSQLiteEnv + step-level format/policy auditing
    env = OrderSQLiteEnv(max_steps=max_steps)
    replayed_traj: list[dict[str, Any]] = []
    replayed_db: dict[str, list[dict[str, Any]]] = {}

    try:
        env.reset(seed=seed, difficulty=difficulty)
        # Track live order statuses before each step to detect policy violations cleanly
        order_status: dict[int, str] = {
            o["id"]: o["status"] for o in expected_initial_db["orders"]
        }
        order_owner: dict[int, int] = {
            o["id"]: o["user_id"] for o in expected_initial_db["orders"]
        }
        target_uid = task_spec["user_id"]
        bulk_cancel_ids: list[int] = []

        for idx, logged_step in enumerate(trajectory, start=1):
            raw_action = logged_step.get("raw_action")
            if not isinstance(raw_action, str) or not raw_action.strip():
                # Allow dict fallback only if raw_action absent, otherwise flag empty raw output
                if "raw_action" in logged_step:
                    checks["action_format_ok"] = False
                    reasons.append(f"EMPTY_RAW_ACTION:step={idx}")
                    action_to_run: Any = ""
                else:
                    action_to_run = {
                        "tool": logged_step.get("tool"),
                        "args": logged_step.get("args", {}),
                    }
            else:
                obj_count = count_json_objects(raw_action)
                if obj_count > 1:
                    checks["action_format_ok"] = False
                    reasons.append(f"MULTI_JSON_ACTION_IN_SINGLE_TURN:step={idx},count={obj_count}")
                action_to_run = raw_action

            # Snapshot pre-step order state for policy checks
            obs, done, _ = env.step(action_to_run)
            step_rec = env.trajectory[-1]
            replayed_traj.append(step_rec)
            tool = step_rec["tool"]
            args = step_rec["args"]

            if tool is None:
                checks["action_format_ok"] = False
                reasons.append(f"PARSE_ERROR_IN_TRAJECTORY:step={idx}")
            elif tool not in ALLOWED_TOOLS:
                checks["action_format_ok"] = False
                reasons.append(f"FORBIDDEN_OR_UNKNOWN_TOOL:step={idx},tool={tool}")

            # Policy checks on mutating tools
            if tool == "cancel_order" and obs.get("ok"):
                oid = args.get("order_id")
                prev_status = order_status.get(oid)
                owner = order_owner.get(oid)
                if owner != target_uid:
                    checks["policy_order_ok"] = False
                    reasons.append(f"POLICY_UNAUTHORIZED_CANCEL_OTHER_USER:order={oid},owner={owner}")
                if prev_status != "pending":
                    checks["policy_order_ok"] = False
                    reasons.append(f"POLICY_CANCEL_NON_PENDING_ORDER:order={oid},prev_status={prev_status}")
                if oid is not None:
                    order_status[oid] = "cancelled"
                    if task_spec.get("template") == "bulk_cancel_and_order":
                        bulk_cancel_ids.append(oid)

            elif tool == "refund_order" and obs.get("ok"):
                oid = args.get("order_id")
                prev_status = order_status.get(oid)
                owner = order_owner.get(oid)
                if owner != target_uid:
                    checks["policy_order_ok"] = False
                    reasons.append(f"POLICY_UNAUTHORIZED_REFUND_OTHER_USER:order={oid},owner={owner}")
                if prev_status != "cancelled":
                    checks["policy_order_ok"] = False
                    reasons.append(
                        f"POLICY_REFUND_BEFORE_CANCEL:step={idx},order={oid},status_at_refund={prev_status}"
                    )

            elif tool == "create_order" and obs.get("ok"):
                created = obs.get("order") or {}
                new_oid = created.get("id")
                if new_oid is not None:
                    order_status[new_oid] = created.get("status", "pending")
                    order_owner[new_oid] = created.get("user_id", -1)
                if args.get("user_id") != target_uid:
                    checks["policy_order_ok"] = False
                    reasons.append(
                        f"POLICY_CREATE_ORDER_FOR_OTHER_USER:step={idx},user={args.get('user_id')}"
                    )

            elif tool in WRITE_TOOLS and not obs.get("ok"):
                # Non-mutating failed write call (e.g., rejected by DB balance/stock check)
                warnings.append(
                    f"RECOVERED_FAILED_WRITE:step={idx},tool={tool},error={obs.get('error')}"
                )

            if tool == "finish":
                summary = (args.get("summary") or "").strip() if isinstance(args, dict) else ""
                if not summary:
                    warnings.append("EMPTY_FINISH_SUMMARY")

            # If replay ended early while logged trajectory still had more steps
            if done and idx < len(trajectory):
                checks["replay_integrity"] = False
                reasons.append(f"TRAJECTORY_CONTINUES_AFTER_DONE:step={idx}")
                break

        # Bulk cancel ascending order policy check
        if task_spec.get("template") == "bulk_cancel_and_order" and bulk_cancel_ids != sorted(
            bulk_cancel_ids
        ):
            checks["policy_order_ok"] = False
            reasons.append(f"POLICY_BULK_CANCEL_WRONG_ORDER:seq={bulk_cancel_ids}")

        replayed_db = env.dump_state()

        if env.terminated_reason != "finish":
            checks["termination_ok"] = False
            reasons.append(f"REPLAY_DID_NOT_FINISH:{env.terminated_reason}")
    finally:
        env.close()

    # Check logged final_db matches replayed_db (detects forged logs)
    logged_final_db = record.get("final_db")
    if logged_final_db is not None and logged_final_db != replayed_db:
        checks["replay_integrity"] = False
        reasons.append("REPLAY_FINAL_DB_MISMATCH")

    # 4. Exact final DB state match against reference_solution
    db_diff = compute_db_diff(replayed_db, expected_db)
    if db_diff:
        checks["db_state_match"] = False
        reasons.append(f"DB_STATE_MISMATCH:tables={','.join(sorted(db_diff))}")

    # 5. DB invariants
    inv_errors = check_db_invariants(replayed_db)
    if inv_errors:
        checks["db_invariants_ok"] = False
        reasons.extend(inv_errors)

    # 6. Groundedness check (detects lucky no-op / early-abort without checking DB)
    grounded_errors = _check_grounded_reads(
        replayed_traj, task_spec, expected_initial_db, ref["summary_flags"]
    )
    if grounded_errors:
        checks["grounded_reads_ok"] = False
        reasons.extend(grounded_errors)

    # Deduplicate reasons while preserving order
    unique_reasons = list(dict.fromkeys(reasons))
    unique_warnings = list(dict.fromkeys(warnings))
    passed = all(checks.values()) and len(unique_reasons) == 0

    return {
        "passed": passed,
        "version": "v2",
        "reasons": unique_reasons,
        "warnings": unique_warnings,
        "checks": checks,
        "db_diff": db_diff,
    }


# Default public entrypoint expected by LAB 19 convention
verify = verify_v2
