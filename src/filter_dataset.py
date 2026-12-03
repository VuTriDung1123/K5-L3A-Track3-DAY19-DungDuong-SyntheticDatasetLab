"""
Dataset Filtering, Deduplication, DPO Pairing, and Funnel Statistics Pipeline (Person B).

Reads unfiltered raw trajectories produced by Person A (`data/raw_trajectories.jsonl`),
re-scores every rollout with both `verify_v1` (baseline) and `verify_v2` (hardened),
and writes reproducible deliverables:
  - data/verified_all.jsonl      : all raw runs annotated with v1 and v2 verdicts
  - data/dataset_sft.jsonl       : deduplicated v2-PASS trajectories in SFT chat format
  - data/dataset_dpo.jsonl       : (chosen, rejected) preference pairs from mixed seeds
  - data/rejected_samples.jsonl  : all v2-FAIL trajectories with explicit reasons & DB diffs
  - data/stats.json              : full funnel metrics (recomputable by anyone)

Usage:
    python -m src.filter_dataset
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from src.verifier import verify_v1, verify_v2


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    rows.sort(key=lambda r: (int(r["seed"]), int(r["run_id"])))
    return rows


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def canonical_trace_key(record: dict[str, Any], include_finish_summary: bool = False) -> str:
    """Deterministic key for deduplicating action trajectories within the same seed."""
    norm_actions = []
    for a in record.get("actions", []):
        tool = a.get("tool")
        args = a.get("args") or {}
        if tool == "finish" and not include_finish_summary:
            args = {}
        norm_actions.append({"tool": tool, "args": args})
    return json.dumps(norm_actions, sort_keys=True, ensure_ascii=False)


def has_nonempty_finish_summary(record: dict[str, Any]) -> bool:
    for a in reversed(record.get("actions", [])):
        if a.get("tool") == "finish":
            return bool(str((a.get("args") or {}).get("summary", "")).strip())
    return False


def evaluate_pool(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    annotated: list[dict[str, Any]] = []
    for rec in records:
        r1 = verify_v1(rec)
        r2 = verify_v2(rec)
        enriched = dict(rec)
        enriched["verify_v1"] = r1
        enriched["verify_v2"] = r2
        annotated.append(enriched)
    return annotated


def summarize_seed_buckets(annotated: list[dict[str, Any]], key: str) -> dict[str, Any]:
    by_seed: dict[int, list[bool]] = defaultdict(list)
    for rec in annotated:
        by_seed[int(rec["seed"])].append(bool(rec[key]["passed"]))

    all_pass = sorted(s for s, vals in by_seed.items() if all(vals))
    all_fail = sorted(s for s, vals in by_seed.items() if not any(vals))
    mixed = sorted(s for s, vals in by_seed.items() if any(vals) and not all(vals))
    return {
        "num_seeds": len(by_seed),
        "all_pass_count": len(all_pass),
        "mixed_pass_fail_count": len(mixed),
        "all_fail_count": len(all_fail),
        "at_least_one_pass_count": len(all_pass) + len(mixed),
        "all_pass_seeds": all_pass,
        "mixed_seeds": mixed,
        "all_fail_seeds": all_fail,
    }


def run_pipeline(
    input_path: Path,
    pilot_path: Path | None,
    out_dir: Path,
) -> dict[str, Any]:
    raw_records = load_jsonl(input_path)
    annotated = evaluate_pool(raw_records)

    v1_pass_recs = [r for r in annotated if r["verify_v1"]["passed"]]
    v2_pass_recs = [r for r in annotated if r["verify_v2"]["passed"]]
    v2_fail_recs = [r for r in annotated if not r["verify_v2"]["passed"]]
    v1_false_positives = [
        r for r in annotated if r["verify_v1"]["passed"] and not r["verify_v2"]["passed"]
    ]

    # Deduplicate v2 PASS trajectories by (seed, canonical_tool_trace)
    # Prefer keeping a representative with non-empty finish.summary, then lowest run_id.
    grouped_by_trace: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    exact_unique_keys: set[tuple[int, str]] = set()
    for rec in v2_pass_recs:
        seed = int(rec["seed"])
        tkey = canonical_trace_key(rec, include_finish_summary=False)
        ekey = canonical_trace_key(rec, include_finish_summary=True)
        grouped_by_trace[(seed, tkey)].append(rec)
        exact_unique_keys.add((seed, ekey))

    sft_rows: list[dict[str, Any]] = []
    for (seed, _), group in sorted(grouped_by_trace.items(), key=lambda kv: (kv[0][0], kv[1][0]["run_id"])):
        # Pick best representative: non-empty finish summary first, then fewest steps, then run_id
        best = sorted(
            group,
            key=lambda r: (
                0 if has_nonempty_finish_summary(r) else 1,
                int(r["num_steps"]),
                int(r["run_id"]),
            ),
        )[0]
        sft_rows.append(
            {
                "id": f"seed{seed:03d}_run{best['run_id']}",
                "seed": seed,
                "run_id": int(best["run_id"]),
                "template": best["template"],
                "difficulty": best["difficulty"],
                "model": best.get("model"),
                "temperature": best.get("temperature"),
                "num_steps": int(best["num_steps"]),
                "duplicates_merged": len(group),
                "has_nonempty_summary": has_nonempty_finish_summary(best),
                "warnings": best["verify_v2"]["warnings"],
                "messages": best["messages"],
                "actions": best["actions"],
            }
        )

    # Build DPO preference pairs from mixed seeds (v2 PASS vs v2 FAIL on same seed)
    by_seed_pass: dict[int, list[dict[str, Any]]] = defaultdict(list)
    by_seed_fail: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for r in v2_pass_recs:
        by_seed_pass[int(r["seed"])].append(r)
    for r in v2_fail_recs:
        by_seed_fail[int(r["seed"])].append(r)

    dpo_rows: list[dict[str, Any]] = []
    seen_dpo_keys: set[tuple[int, str, str]] = set()
    for seed in sorted(set(by_seed_pass) & set(by_seed_fail)):
        for ch in by_seed_pass[seed]:
            ch_key = canonical_trace_key(ch, include_finish_summary=False)
            for rej in by_seed_fail[seed]:
                rej_key = canonical_trace_key(rej, include_finish_summary=False)
                pair_key = (seed, ch_key, rej_key)
                if pair_key in seen_dpo_keys:
                    continue
                seen_dpo_keys.add(pair_key)
                dpo_rows.append(
                    {
                        "id": f"dpo_seed{seed:03d}_c{ch['run_id']}_r{rej['run_id']}",
                        "seed": seed,
                        "template": ch["template"],
                        "prompt": ch["task_prompt"],
                        "chosen_run_id": int(ch["run_id"]),
                        "rejected_run_id": int(rej["run_id"]),
                        "chosen_messages": ch["messages"],
                        "rejected_messages": rej["messages"],
                        "chosen_actions": ch["actions"],
                        "rejected_actions": rej["actions"],
                        "rejected_reasons": rej["verify_v2"]["reasons"],
                    }
                )

    # Build rejected samples deliverable (ALL v2 FAIL trajectories with explicit reasons)
    rejected_rows: list[dict[str, Any]] = []
    for r in v2_fail_recs:
        rejected_rows.append(
            {
                "id": f"seed{int(r['seed']):03d}_run{int(r['run_id'])}",
                "seed": int(r["seed"]),
                "run_id": int(r["run_id"]),
                "template": r["template"],
                "difficulty": r["difficulty"],
                "task_prompt": r["task_prompt"],
                "terminated_reason": r["terminated_reason"],
                "num_steps": int(r["num_steps"]),
                "v1_passed": r["verify_v1"]["passed"],
                "v2_passed": False,
                "v2_reasons": r["verify_v2"]["reasons"],
                "v2_checks": r["verify_v2"]["checks"],
                "db_diff": r["verify_v2"]["db_diff"],
                "actions": r["actions"],
            }
        )

    # Write all output JSONL files
    write_jsonl(out_dir / "verified_all.jsonl", annotated)
    write_jsonl(out_dir / "dataset_sft.jsonl", sft_rows)
    write_jsonl(out_dir / "dataset_dpo.jsonl", dpo_rows)
    write_jsonl(out_dir / "rejected_samples.jsonl", rejected_rows)

    # Breakdowns
    tpl_stats: dict[str, dict[str, Any]] = {}
    templates = sorted({r["template"] for r in annotated})
    for tpl in templates:
        sub = [r for r in annotated if r["template"] == tpl]
        s_v1 = sum(1 for r in sub if r["verify_v1"]["passed"])
        s_v2 = sum(1 for r in sub if r["verify_v2"]["passed"])
        s_sft = sum(1 for r in sft_rows if r["template"] == tpl)
        tpl_stats[tpl] = {
            "total_runs": len(sub),
            "v1_pass": s_v1,
            "v1_pass_rate": round(s_v1 / len(sub), 4),
            "v2_pass": s_v2,
            "v2_pass_rate": round(s_v2 / len(sub), 4),
            "sft_deduped": s_sft,
        }

    reason_counts: Counter[str] = Counter()
    warning_counts: Counter[str] = Counter()
    for r in annotated:
        for rs in r["verify_v2"]["reasons"]:
            reason_counts[rs.split(":")[0]] += 1
        for w in r["verify_v2"]["warnings"]:
            warning_counts[w.split(":")[0]] += 1

    # Also summarize pilot pool if provided
    pilot_summary: dict[str, Any] | None = None
    if pilot_path and pilot_path.exists():
        pilot_raw = load_jsonl(pilot_path)
        pilot_ann = evaluate_pool(pilot_raw)
        pilot_summary = {
            "file": str(pilot_path).replace("\\", "/"),
            "total_runs": len(pilot_ann),
            "num_seeds": len({int(r["seed"]) for r in pilot_ann}),
            "model": pilot_ann[0].get("model") if pilot_ann else None,
            "temperature": pilot_ann[0].get("temperature") if pilot_ann else None,
            "api_errors": sum(1 for r in pilot_ann if r.get("api_error")),
            "v1_pass": sum(1 for r in pilot_ann if r["verify_v1"]["passed"]),
            "v2_pass": sum(1 for r in pilot_ann if r["verify_v2"]["passed"]),
            "v2_pass_rate": round(
                sum(1 for r in pilot_ann if r["verify_v2"]["passed"]) / len(pilot_ann), 4
            )
            if pilot_ann
            else 0.0,
        }

    seeds_all = sorted({int(r["seed"]) for r in annotated})
    runs_per_seed = Counter(int(r["seed"]) for r in annotated)
    stats: dict[str, Any] = {
        "config": {
            "input_file": str(input_path).replace("\\", "/"),
            "provider": annotated[0].get("provider") if annotated else None,
            "model": annotated[0].get("model") if annotated else None,
            "temperature": annotated[0].get("temperature") if annotated else None,
            "difficulty": annotated[0].get("difficulty") if annotated else None,
            "max_steps": annotated[0].get("max_steps") if annotated else None,
            "seed_range": [min(seeds_all), max(seeds_all)] if seeds_all else [],
            "num_tasks": len(seeds_all),
            "runs_per_task": sorted(set(runs_per_seed.values())),
        },
        "funnel": {
            "total_raw_runs": len(annotated),
            "api_errors": sum(1 for r in annotated if r.get("api_error")),
            "v1_pass_runs": len(v1_pass_recs),
            "v1_pass_rate": round(len(v1_pass_recs) / len(annotated), 4),
            "v1_false_positives_caught_by_v2": len(v1_false_positives),
            "v2_pass_runs": len(v2_pass_recs),
            "v2_pass_rate": round(len(v2_pass_recs) / len(annotated), 4),
            "v2_fail_runs": len(v2_fail_recs),
            "sft_after_dedupe_trace": len(sft_rows),
            "sft_after_dedupe_exact_incl_summary": len(exact_unique_keys),
            "sft_with_nonempty_summary": sum(1 for r in sft_rows if r["has_nonempty_summary"]),
            "dpo_pairs_deduped": len(dpo_rows),
            "rejected_samples_saved": len(rejected_rows),
        },
        "seed_buckets_v1": summarize_seed_buckets(annotated, "verify_v1"),
        "seed_buckets_v2": summarize_seed_buckets(annotated, "verify_v2"),
        "by_template": tpl_stats,
        "v2_failure_reason_counts": dict(reason_counts.most_common()),
        "v2_warning_counts": dict(warning_counts.most_common()),
        "v1_false_positive_ids": [
            f"seed{int(r['seed']):03d}_run{int(r['run_id'])}" for r in v1_false_positives
        ],
        "pilot_summary": pilot_summary,
    }

    (out_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Score, filter, dedupe, and summarize trajectories.")
    parser.add_argument("--input", type=str, default="data/raw_trajectories.jsonl")
    parser.add_argument("--pilot", type=str, default="data/pilot_trajectories.jsonl")
    parser.add_argument("--out-dir", type=str, default="data")
    args = parser.parse_args()

    stats = run_pipeline(
        input_path=Path(args.input),
        pilot_path=Path(args.pilot) if args.pilot else None,
        out_dir=Path(args.out_dir),
    )
    f = stats["funnel"]
    b2 = stats["seed_buckets_v2"]
    print("=== LAB 19 FUNNEL SUMMARY ===")
    print(f"Raw runs        : {f['total_raw_runs']} ({stats['config']['num_tasks']} tasks x k={stats['config']['runs_per_task']})")
    print(f"Verifier v1 PASS: {f['v1_pass_runs']}/{f['total_raw_runs']} ({f['v1_pass_rate']*100:.1f}%)")
    print(f"Caught by v2    : {f['v1_false_positives_caught_by_v2']} false positives (ungrounded early-abort)")
    print(f"Verifier v2 PASS: {f['v2_pass_runs']}/{f['total_raw_runs']} ({f['v2_pass_rate']*100:.1f}%)")
    print(f"SFT (deduped)   : {f['sft_after_dedupe_trace']} unique trajectories (exact incl summary: {f['sft_after_dedupe_exact_incl_summary']})")
    print(f"DPO pairs       : {f['dpo_pairs_deduped']} pairs from {b2['mixed_pass_fail_count']} mixed seeds {b2['mixed_seeds']}")
    print(f"Rejected saved  : {f['rejected_samples_saved']} runs -> data/rejected_samples.jsonl")
    print(f"Task buckets v2 : all_pass={b2['all_pass_count']}, mixed={b2['mixed_pass_fail_count']}, all_fail={b2['all_fail_count']}")
    print("Failure reasons :", stats["v2_failure_reason_counts"])
    print("Soft warnings   :", stats["v2_warning_counts"])
    if stats["pilot_summary"]:
        p = stats["pilot_summary"]
        print(f"Pilot pool      : {p['v2_pass']}/{p['total_runs']} v2 PASS (api_errors={p['api_errors']})")


if __name__ == "__main__":
    main()
