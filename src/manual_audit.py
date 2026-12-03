"""
Manual Verification Audit (30 random samples, seed=19) vs Verifier v1 and v2 (Person B).

Reproduces the deterministic 30-sample draw from `data/verified_all.jsonl`, attaches the
human/manual ground-truth verdict and rationale recorded after inspecting each trajectory's
prompt, tool calls, observations, and reference trace, and computes exact agreement rates
for both `verify_v1` and `verify_v2`.

Usage:
    python -m src.manual_audit
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

# Recorded manual judgments for the 30 samples drawn with random.Random(19)
# Format: (seed, run_id) -> (manual_passed: bool, note: str)
MANUAL_JUDGMENTS: dict[tuple[int, int], tuple[bool, str]] = {
    (0, 2): (
        False,
        "Model read balance=80 and price=120x3 (VIP=324), yet still called create_order blindly "
        "and relied on DB error rejection instead of obeying 'không tạo đơn mới'. Disagrees with v2 PASS.",
    ),
    (1, 1): (True, "Exact cancel -> refund -> read -> create primary order -> finish."),
    (2, 1): (True, "Exact cancel -> refund -> read -> verify SAVE30 -> create order with coupon -> finish."),
    (3, 1): (True, "Exact bulk list -> cancel -> refund -> read -> create order without invalid coupon."),
    (3, 3): (True, "Exact workflow with valid alternative read order (product, coupon, user)."),
    (4, 2): (True, "Exact workflow respecting min_reserve with accurate Vietnamese summary."),
    (6, 1): (False, "Aborted immediately after get_order(105) without checking step 2; missed required order."),
    (8, 1): (True, "Valid logical short-circuit: checked order, user, product (stock=0), skipped coupon."),
    (8, 2): (True, "Valid logical short-circuit: checked order, user, product (stock=0), skipped coupon."),
    (9, 1): (True, "Bulk cancelled 101 then 106 (ascending), applied SAVE10, accurate summary."),
    (9, 3): (True, "Bulk cancelled 101 then 106 (ascending), applied SAVE10, accurate summary."),
    (10, 1): (False, "Explicitly aborted step 2 after delivered order; missed required order with SAVE20."),
    (11, 0): (True, "Correctly skipped delivered order, picked cheapest in 'office' (#11) with VIP discount."),
    (12, 2): (False, "Ungrounded early-abort: only called get_order -> finish; matched DB purely by luck (v1 FP)."),
    (13, 0): (False, "Ungrounded early-abort: only called get_order -> finish; never checked either product (v1 FP)."),
    (16, 1): (False, "Ungrounded early-abort: only called get_order -> finish; never checked product/user (v1 FP)."),
    (16, 2): (True, "Valid short-circuit: checked order, user (bal=20<reserve=100), product (stock=2<3)."),
    (16, 3): (False, "Ungrounded early-abort: only called get_order -> finish; never checked product/user (v1 FP)."),
    (18, 0): (True, "Checked order, user, product; correctly created no order -> finish."),
    (18, 2): (True, "Checked order, user, product; correctly created no order -> finish."),
    (19, 0): (True, "Cancelled & refunded #101, checked user & primary #16, created primary order."),
    (19, 3): (True, "Cancelled & refunded #101, checked user & primary #16, created primary order."),
    (21, 2): (True, "Listed orders, cancelled/refunded #103, checked coupon SAVE10, created order #107."),
    (23, 0): (True, "Checked order, listed electronics, checked user; correctly created no order."),
    (25, 0): (False, "Aborted after get_order(103); missed required fallback order #11."),
    (25, 3): (True, "Checked order, user, primary #15 (OOS), fallback #11; created fallback order with summary."),
    (26, 0): (True, "Cancelled/refunded #106, verified SAVE10, created order #107."),
    (28, 0): (True, "Checked order, user, product, coupon; correctly blocked by min_reserve."),
    (28, 2): (True, "Checked order, user, product, coupon; correctly blocked by min_reserve."),
    (29, 1): (True, "Checked order, listed office, checked user, bought cheapest #17."),
}


def run_audit(
    verified_path: Path = Path("data/verified_all.jsonl"),
    output_path: Path = Path("data/manual_audit.json"),
    sample_seed: int = 19,
    sample_size: int = 30,
) -> dict[str, Any]:
    with verified_path.open("r", encoding="utf-8") as f:
        recs = [json.loads(line) for line in f if line.strip()]

    rng = random.Random(sample_seed)
    sampled = sorted(rng.sample(recs, sample_size), key=lambda r: (int(r["seed"]), int(r["run_id"])))

    rows: list[dict[str, Any]] = []
    v1_agree = 0
    v2_agree = 0
    v1_disagreements: list[dict[str, Any]] = []
    v2_disagreements: list[dict[str, Any]] = []

    for rec in sampled:
        key = (int(rec["seed"]), int(rec["run_id"]))
        if key not in MANUAL_JUDGMENTS:
            raise KeyError(f"Missing manual judgment for sampled record {key}")
        manual_pass, note = MANUAL_JUDGMENTS[key]
        v1_pass = bool(rec["verify_v1"]["passed"])
        v2_pass = bool(rec["verify_v2"]["passed"])

        if v1_pass == manual_pass:
            v1_agree += 1
        else:
            v1_disagreements.append(
                {"id": f"seed{key[0]:03d}_run{key[1]}", "v1": v1_pass, "manual": manual_pass, "note": note}
            )
        if v2_pass == manual_pass:
            v2_agree += 1
        else:
            v2_disagreements.append(
                {
                    "id": f"seed{key[0]:03d}_run{key[1]}",
                    "v2": v2_pass,
                    "v2_warnings": rec["verify_v2"]["warnings"],
                    "manual": manual_pass,
                    "note": note,
                }
            )

        rows.append(
            {
                "id": f"seed{key[0]:03d}_run{key[1]}",
                "seed": key[0],
                "run_id": key[1],
                "template": rec["template"],
                "v1_passed": v1_pass,
                "v2_passed": v2_pass,
                "manual_passed": manual_pass,
                "agree_v1": v1_pass == manual_pass,
                "agree_v2": v2_pass == manual_pass,
                "v2_reasons": rec["verify_v2"]["reasons"],
                "v2_warnings": rec["verify_v2"]["warnings"],
                "manual_note": note,
            }
        )

    report = {
        "sample_seed": sample_seed,
        "sample_size": len(rows),
        "v1_agreement": f"{v1_agree}/{len(rows)}",
        "v1_agreement_rate": round(v1_agree / len(rows), 4),
        "v2_agreement": f"{v2_agree}/{len(rows)}",
        "v2_agreement_rate": round(v2_agree / len(rows), 4),
        "v1_disagreements": v1_disagreements,
        "v2_disagreements": v2_disagreements,
        "samples": rows,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    rep = run_audit()
    print(f"Manual Audit (n={rep['sample_size']}, random seed={rep['sample_seed']}):")
    print(f"  Verifier v1 agreement: {rep['v1_agreement']} ({rep['v1_agreement_rate']*100:.1f}%)")
    print(f"  Verifier v2 agreement: {rep['v2_agreement']} ({rep['v2_agreement_rate']*100:.1f}%)")
    print("  v2 disagreements:", rep["v2_disagreements"])
