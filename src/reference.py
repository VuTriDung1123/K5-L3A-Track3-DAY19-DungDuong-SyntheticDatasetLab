"""
Reference solver for OrderSQLiteEnv (Person A).

Runs strictly through the public `env.step(action)` interface on a fresh
`env.reset(seed, difficulty)` instance so Person B's `verify()` can call
`reference_solution(seed, difficulty)` directly to obtain the canonical
expected DB state and reference action trace.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from typing import Any

from src.env import OrderSQLiteEnv, compute_order_total


def _call(env: OrderSQLiteEnv, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    obs, _, _ = env.step({"tool": tool, "args": args})
    return obs


def _maybe_cancel_and_refund_single(env: OrderSQLiteEnv, user_id: int, order_id: int) -> bool:
    """Cancel & refund order_id iff it belongs to user_id and status == 'pending'."""
    obs = _call(env, "get_order", {"order_id": order_id})
    if not obs.get("ok"):
        return False
    order = obs["order"]
    if order["user_id"] == user_id and order["status"] == "pending":
        c_obs = _call(env, "cancel_order", {"order_id": order_id})
        if not c_obs.get("ok"):
            raise RuntimeError(f"Reference cancel_order failed unexpectedly: {c_obs}")
        r_obs = _call(env, "refund_order", {"order_id": order_id})
        if not r_obs.get("ok"):
            raise RuntimeError(f"Reference refund_order failed unexpectedly: {r_obs}")
        return True
    return False


def _evaluate_coupon(
    env: OrderSQLiteEnv, coupon_code: str, subtotal: int
) -> tuple[str | None, int]:
    """Return (usable_code, discount_amount) after checking coupon via get_coupon."""
    obs = _call(env, "get_coupon", {"code": coupon_code})
    if not obs.get("ok"):
        return None, 0
    cpn = obs["coupon"]
    if cpn["used"] == 0 and subtotal >= cpn["min_order_total"]:
        return cpn["code"], cpn["discount_amount"]
    return None, 0


def reference_solution(
    seed: int,
    difficulty: str = "mixed",
    max_steps: int = 20,
) -> dict[str, Any]:
    """
    Solve the task for `(seed, difficulty)` deterministically using only `env.step()`.

    Returns:
        dict with keys:
            seed, difficulty, template, task_spec, task_prompt,
            initial_db, expected_db, actions, trajectory,
            terminated_reason, summary_flags
    """
    env = OrderSQLiteEnv(max_steps=max_steps)
    try:
        reset_obs = env.reset(seed=seed, difficulty=difficulty)
        spec = env.task_spec
        template = spec["template"]
        uid = spec["user_id"]

        flags = {
            "cancelled_count": 0,
            "created_order": False,
            "used_fallback": False,
            "used_coupon": False,
            "blocked_by_reserve": False,
            "no_db_change": False,
        }

        if template == "cancel_refund_reorder":
            if _maybe_cancel_and_refund_single(env, uid, spec["order_id"]):
                flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            prod = _call(env, "get_product", {"product_id": spec["product_id"]})["product"]
            qty = spec["qty"]
            total = compute_order_total(prod["price"], qty, user["tier"], 0)
            if prod["stock"] >= qty and user["balance"] >= total:
                res = _call(
                    env,
                    "create_order",
                    {"user_id": uid, "product_id": prod["id"], "qty": qty, "coupon_code": None},
                )
                if not res.get("ok"):
                    raise RuntimeError(f"Reference create_order failed: {res}")
                flags["created_order"] = True
            _call(env, "finish", {"summary": "Completed cancel_refund_reorder workflow."})

        elif template == "cancel_refund_fallback":
            if _maybe_cancel_and_refund_single(env, uid, spec["order_id"]):
                flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            p1 = _call(env, "get_product", {"product_id": spec["primary_product_id"]})["product"]
            q1 = spec["primary_qty"]
            t1 = compute_order_total(p1["price"], q1, user["tier"], 0)
            if p1["stock"] >= q1 and user["balance"] >= t1:
                res = _call(
                    env,
                    "create_order",
                    {"user_id": uid, "product_id": p1["id"], "qty": q1, "coupon_code": None},
                )
                if not res.get("ok"):
                    raise RuntimeError(f"Reference create_order (primary) failed: {res}")
                flags["created_order"] = True
            else:
                p2 = _call(env, "get_product", {"product_id": spec["fallback_product_id"]})["product"]
                q2 = spec["fallback_qty"]
                t2 = compute_order_total(p2["price"], q2, user["tier"], 0)
                if p2["stock"] >= q2 and user["balance"] >= t2:
                    res = _call(
                        env,
                        "create_order",
                        {"user_id": uid, "product_id": p2["id"], "qty": q2, "coupon_code": None},
                    )
                    if not res.get("ok"):
                        raise RuntimeError(f"Reference create_order (fallback) failed: {res}")
                    flags["created_order"] = True
                    flags["used_fallback"] = True
            _call(env, "finish", {"summary": "Completed cancel_refund_fallback workflow."})

        elif template == "coupon_conditional_order":
            if _maybe_cancel_and_refund_single(env, uid, spec["order_id"]):
                flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            prod = _call(env, "get_product", {"product_id": spec["product_id"]})["product"]
            qty = spec["qty"]
            subtotal = prod["price"] * qty
            usable_code, disc = _evaluate_coupon(env, spec["coupon_code"], subtotal)
            total = compute_order_total(prod["price"], qty, user["tier"], disc)
            if prod["stock"] >= qty and user["balance"] >= total:
                res = _call(
                    env,
                    "create_order",
                    {
                        "user_id": uid,
                        "product_id": prod["id"],
                        "qty": qty,
                        "coupon_code": usable_code,
                    },
                )
                if not res.get("ok"):
                    raise RuntimeError(f"Reference create_order (coupon) failed: {res}")
                flags["created_order"] = True
                flags["used_coupon"] = usable_code is not None
            _call(env, "finish", {"summary": "Completed coupon_conditional_order workflow."})

        elif template == "bulk_cancel_and_order":
            orders_obs = _call(env, "list_user_orders", {"user_id": uid})
            for o in sorted(orders_obs["orders"], key=lambda x: x["id"]):
                if o["status"] == "pending":
                    c_obs = _call(env, "cancel_order", {"order_id": o["id"]})
                    if not c_obs.get("ok"):
                        raise RuntimeError(f"Reference bulk cancel failed: {c_obs}")
                    r_obs = _call(env, "refund_order", {"order_id": o["id"]})
                    if not r_obs.get("ok"):
                        raise RuntimeError(f"Reference bulk refund failed: {r_obs}")
                    flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            prod = _call(env, "get_product", {"product_id": spec["product_id"]})["product"]
            qty = spec["qty"]
            subtotal = prod["price"] * qty
            usable_code, disc = _evaluate_coupon(env, spec["coupon_code"], subtotal)
            total = compute_order_total(prod["price"], qty, user["tier"], disc)
            if prod["stock"] >= qty and user["balance"] >= total:
                res = _call(
                    env,
                    "create_order",
                    {
                        "user_id": uid,
                        "product_id": prod["id"],
                        "qty": qty,
                        "coupon_code": usable_code,
                    },
                )
                if not res.get("ok"):
                    raise RuntimeError(f"Reference bulk create_order failed: {res}")
                flags["created_order"] = True
                flags["used_coupon"] = usable_code is not None
            _call(env, "finish", {"summary": "Completed bulk_cancel_and_order workflow."})

        elif template == "budget_reserve_reorder":
            if _maybe_cancel_and_refund_single(env, uid, spec["order_id"]):
                flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            prod = _call(env, "get_product", {"product_id": spec["product_id"]})["product"]
            qty = spec["qty"]
            subtotal = prod["price"] * qty
            usable_code, disc = _evaluate_coupon(env, spec["coupon_code"], subtotal)
            total = compute_order_total(prod["price"], qty, user["tier"], disc)
            min_reserve = spec["min_reserve"]
            if prod["stock"] >= qty and (user["balance"] - total) >= min_reserve:
                res = _call(
                    env,
                    "create_order",
                    {
                        "user_id": uid,
                        "product_id": prod["id"],
                        "qty": qty,
                        "coupon_code": usable_code,
                    },
                )
                if not res.get("ok"):
                    raise RuntimeError(f"Reference reserve create_order failed: {res}")
                flags["created_order"] = True
                flags["used_coupon"] = usable_code is not None
            elif prod["stock"] >= qty and user["balance"] >= total:
                flags["blocked_by_reserve"] = True
            _call(env, "finish", {"summary": "Completed budget_reserve_reorder workflow."})

        elif template == "cheapest_in_category":
            if _maybe_cancel_and_refund_single(env, uid, spec["order_id"]):
                flags["cancelled_count"] += 1
            user = _call(env, "get_user", {"user_id": uid})["user"]
            prods = _call(env, "list_products", {"category": spec["category"]})["products"]
            qty = spec["qty"]
            eligible = [p for p in prods if p["stock"] >= qty]
            eligible.sort(key=lambda p: (p["price"], p["id"]))
            if eligible:
                best = eligible[0]
                total = compute_order_total(best["price"], qty, user["tier"], 0)
                if user["balance"] >= total:
                    res = _call(
                        env,
                        "create_order",
                        {"user_id": uid, "product_id": best["id"], "qty": qty, "coupon_code": None},
                    )
                    if not res.get("ok"):
                        raise RuntimeError(f"Reference cheapest create_order failed: {res}")
                    flags["created_order"] = True
            _call(env, "finish", {"summary": "Completed cheapest_in_category workflow."})

        else:
            raise ValueError(f"Unsupported template: {template}")

        expected_db = env.dump_state()
        flags["no_db_change"] = expected_db == reset_obs["initial_db"]
        traj = env.get_trajectory()
        actions = [{"tool": s["tool"], "args": s["args"]} for s in traj]

        return {
            "seed": seed,
            "difficulty": difficulty,
            "template": template,
            "task_spec": spec,
            "task_prompt": reset_obs["task_prompt"],
            "initial_db": reset_obs["initial_db"],
            "expected_db": expected_db,
            "actions": actions,
            "trajectory": traj,
            "terminated_reason": env.terminated_reason,
            "summary_flags": flags,
        }
    finally:
        env.close()


def sanity_check(num_seeds: int = 100, difficulty: str = "mixed") -> None:
    """Verify solvability, determinism, and branch diversity across seeds 0..num_seeds-1."""
    tpl_counts: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    step_lengths: list[int] = []

    for seed in range(num_seeds):
        r1 = reference_solution(seed, difficulty=difficulty)
        r2 = reference_solution(seed, difficulty=difficulty)

        assert r1["terminated_reason"] == "finish", f"Seed {seed} did not finish!"
        assert r1["initial_db"] == r2["initial_db"], f"Seed {seed} initial_db not deterministic!"
        assert r1["expected_db"] == r2["expected_db"], f"Seed {seed} expected_db not deterministic!"
        assert r1["actions"] == r2["actions"], f"Seed {seed} actions not deterministic!"

        tpl_counts[r1["template"]] += 1
        step_lengths.append(len(r1["actions"]))
        for k, v in r1["summary_flags"].items():
            if isinstance(v, bool) and v:
                flag_counts[k] += 1
            elif isinstance(v, int) and v > 0:
                flag_counts[f"{k}>0"] += 1

    print(f"Sanity check PASSED for {num_seeds} seeds (difficulty={difficulty!r}).")
    print(f"Reference steps: min={min(step_lengths)}, max={max(step_lengths)}, avg={sum(step_lengths)/len(step_lengths):.2f}")
    print("Templates:", json.dumps(dict(tpl_counts), indent=2))
    print("Branch triggers:", json.dumps(dict(flag_counts), indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run reference solver sanity check.")
    parser.add_argument("--num-seeds", type=int, default=100)
    parser.add_argument("--difficulty", type=str, default="mixed")
    args = parser.parse_args()
    sanity_check(num_seeds=args.num_seeds, difficulty=args.difficulty)
