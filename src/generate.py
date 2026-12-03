"""
Raw trajectory generator for OrderSQLiteEnv (Person A).

Runs an LLM agent inside `OrderSQLiteEnv` for N seeds × k runs/seed and writes
unfiltered raw logs (messages, actions, observations, initial_db, final_db)
to JSONL for Person B's verifier and evaluation pipeline.

Supports:
  - Gemini REST API with multi-key rotation (from .env GEMINI_API_KEY*)
  - OpenRouter API (from .env OPENROUTER_API_KEY*)
  - OpenAI-compatible endpoints (Ollama / vLLM / proxy via OPENAI_BASE_URL)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import itertools
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values

from src.env import OrderSQLiteEnv, TOOL_SPECS

DEFAULT_ENV_PATHS = [
    Path(".env"),
    Path(r"D:\code_lab_tren_lop\.env"),
]


def build_system_prompt() -> str:
    tool_lines = []
    for t in TOOL_SPECS:
        args_str = ", ".join(f"{k}: {v}" for k, v in t["args"].items())
        tool_lines.append(f"- {t['name']}({args_str}): {t['description']}")
    tools_block = "\n".join(tool_lines)

    return (
        "Bạn là một agent xử lý đơn hàng làm việc với cơ sở dữ liệu cửa hàng thông qua các tool.\n"
        "Mỗi lượt, bạn CHỈ được trả về ĐÚNG MỘT JSON object duy nhất theo định dạng:\n"
        '{"tool": "<tên_tool>", "args": {<tham_số>}}\n\n'
        "Quy tắc:\n"
        "1. Không kèm văn bản thừa bên ngoài JSON (hoặc chỉ đặt JSON trong 1 khối ```json ... ```).\n"
        "2. Luôn đọc dữ liệu hiện tại từ DB trước khi quyết định hủy đơn, hoàn tiền hoặc tạo đơn mới.\n"
        "3. Chính sách giá: subtotal = price * qty. Nếu user.tier == 'vip', giảm 10% subtotal trước "
        "(integer floor: subtotal - subtotal // 10). Nếu áp coupon hợp lệ (tồn tại, used=0, subtotal >= min_order_total), "
        "trừ tiếp discount_amount (tối thiểu 0).\n"
        "4. Chính sách đơn hàng: chỉ hủy đơn khi đúng của khách hàng và đang ở trạng thái 'pending'; "
        "chỉ hoàn tiền sau khi đã hủy đơn.\n"
        "5. Khi hoàn tất yêu cầu (kể cả khi không cần thay đổi DB), bắt buộc gọi tool 'finish'.\n\n"
        f"Danh sách tool hợp lệ:\n{tools_block}"
    )


def load_env_map(env_file: str | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    paths = [Path(env_file)] if env_file else DEFAULT_ENV_PATHS
    for p in paths:
        if p.exists():
            for k, v in dotenv_values(p).items():
                if v:
                    merged.setdefault(k, v)
    for k, v in os.environ.items():
        if v:
            merged.setdefault(k, v)
    return merged


class LLMClient:
    """Thread-safe LLM caller supporting Gemini key rotation, OpenRouter, and OpenAI-compatible APIs."""

    def __init__(
        self,
        provider: str,
        model: str,
        temperature: float = 0.8,
        max_tokens: int = 400,
        env_file: str | None = None,
        timeout: float = 45.0,
        gemini_keys: list[str] | None = None,
    ) -> None:
        self.provider = provider
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.timeout = timeout
        self._env = load_env_map(env_file)
        self._lock = threading.Lock()
        self._client = httpx.Client(timeout=timeout)

        if provider == "gemini":
            if gemini_keys:
                keys = [self._env[k] for k in gemini_keys if k in self._env]
            else:
                # Prefer known-working keys or all GEMINI_API_KEY* sorted
                keys = [
                    v
                    for k, v in sorted(self._env.items())
                    if k.startswith("GEMINI_API_KEY") and v
                ]
            if not keys:
                raise RuntimeError("No GEMINI_API_KEY* found in environment or .env file.")
            self._keys = keys
            self._dead_keys: set[str] = set()
            self._key_ready_at: dict[str, float] = {k: 0.0 for k in keys}
            self._min_key_interval: float = 2.5
            self._key_cycle = itertools.cycle(keys)

        elif provider == "openrouter":
            key = (
                self._env.get("OPENROUTER_API_KEY2")
                or self._env.get("OPENROUTER_API_KEY")
                or next(
                    (v for k, v in sorted(self._env.items()) if k.startswith("OPENROUTER_API_KEY") and v),
                    None,
                )
            )
            if not key:
                raise RuntimeError("No OPENROUTER_API_KEY found.")
            self._api_key = key
            self._base_url = "https://openrouter.ai/api/v1/chat/completions"

        elif provider == "openai":
            key = self._env.get("OPENAI_API_KEY", "ollama")
            base = (self._env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
            self._api_key = key
            self._base_url = f"{base}/chat/completions"

        else:
            raise ValueError(f"Unsupported provider: {provider!r}")

    def _acquire_gemini_key(self) -> str:
        """Select the soonest-available live Gemini key and pace requests to avoid 429 bursts."""
        while True:
            wait_sec = 0.0
            with self._lock:
                live = [k for k in self._keys if k not in self._dead_keys]
                if not live:
                    raise RuntimeError("All Gemini API keys failed authentication/billing.")
                now = time.time()
                # Pick key with earliest ready_at timestamp
                best = min(live, key=lambda k: self._key_ready_at[k])
                ready_at = self._key_ready_at[best]
                if ready_at <= now:
                    self._key_ready_at[best] = now + self._min_key_interval
                    return best
                wait_sec = min(ready_at - now, 2.0)
            time.sleep(wait_sec)

    def _cooldown_gemini_key(self, key: str, seconds: float) -> None:
        with self._lock:
            self._key_ready_at[key] = max(self._key_ready_at.get(key, 0.0), time.time() + seconds)

    def _mark_gemini_key_dead(self, key: str) -> None:
        with self._lock:
            self._dead_keys.add(key)

    @staticmethod
    def _parse_retry_delay(resp_text: str, default: float = 18.0) -> float:
        try:
            body = json.loads(resp_text)
            for detail in body.get("error", {}).get("details", []):
                rd = detail.get("retryDelay")
                if isinstance(rd, str) and rd.endswith("s"):
                    return max(5.0, min(65.0, float(rd[:-1]) + 1.0))
        except Exception:
            pass
        return default

    def chat(self, messages: list[dict[str, str]], max_retries: int = 10) -> str:
        if self.provider == "gemini":
            return self._chat_gemini(messages, max_retries=max_retries)
        return self._chat_openai_compat(messages, max_retries=max_retries)

    def _chat_gemini(self, messages: list[dict[str, str]], max_retries: int) -> str:
        system_parts = [m["content"] for m in messages if m["role"] == "system"]
        contents = []
        for m in messages:
            if m["role"] == "system":
                continue
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": self.temperature,
                "maxOutputTokens": self.max_tokens,
            },
        }
        if system_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}

        last_err: Exception | None = None
        for attempt in range(max_retries):
            key = self._acquire_gemini_key()
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={key}"
            )
            try:
                r = self._client.post(url, json=payload)
                if r.status_code == 200:
                    data = r.json()
                    cands = data.get("candidates") or []
                    if not cands:
                        return ""
                    parts = cands[0].get("content", {}).get("parts", [])
                    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")]
                    return "\n".join(t for t in texts if t).strip()
                if r.status_code in (401, 403):
                    self._mark_gemini_key_dead(key)
                    last_err = RuntimeError(f"Gemini key auth/billing error HTTP {r.status_code}")
                    continue
                if r.status_code == 429:
                    cd = self._parse_retry_delay(r.text, default=18.0)
                    self._cooldown_gemini_key(key, cd)
                    last_err = RuntimeError(f"Gemini HTTP 429 (cooldown {cd:.0f}s): {r.text[:140]}")
                    continue
                if r.status_code in (500, 502, 503, 504):
                    self._cooldown_gemini_key(key, 6.0)
                    last_err = RuntimeError(f"Gemini transient HTTP {r.status_code}: {r.text[:160]}")
                    time.sleep(min(10.0, 1.0 * (2**min(attempt, 3))))
                    continue
                raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:200]}")
            except httpx.HTTPError as exc:
                last_err = exc
                time.sleep(min(10.0, 1.0 * (2**min(attempt, 3))))

        raise RuntimeError(f"Gemini failed after {max_retries} retries: {last_err}")

    def _chat_openai_compat(self, messages: list[dict[str, str]], max_retries: int) -> str:
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
        }
        last_err: Exception | None = None
        for attempt in range(max_retries):
            try:
                r = self._client.post(self._base_url, headers=headers, json=payload)
                if r.status_code == 200:
                    data = r.json()
                    msg = data["choices"][0]["message"]
                    return (msg.get("content") or "").strip()
                if r.status_code in (429, 500, 502, 503, 504):
                    last_err = RuntimeError(f"HTTP {r.status_code}: {r.text[:160]}")
                    time.sleep(min(15.0, 1.5 * (2**attempt)))
                    continue
                raise RuntimeError(f"API HTTP {r.status_code}: {r.text[:200]}")
            except httpx.HTTPError as exc:
                last_err = exc
                time.sleep(min(10.0, 1.2 * (2**attempt)))

        raise RuntimeError(f"API failed after {max_retries} retries: {last_err}")

    def close(self) -> None:
        self._client.close()


def run_single_episode(
    client: LLMClient,
    seed: int,
    run_id: int,
    difficulty: str,
    max_steps: int,
    system_prompt: str,
) -> dict[str, Any]:
    """Execute one full multi-turn rollout and return raw record dict."""
    t0 = time.time()
    env = OrderSQLiteEnv(max_steps=max_steps)
    api_error: str | None = None
    try:
        reset_obs = env.reset(seed=seed, difficulty=difficulty)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": reset_obs["task_prompt"]},
        ]

        while not env.done:
            try:
                assistant_text = client.chat(messages)
            except Exception as exc:
                api_error = str(exc)
                env.done = True
                env.terminated_reason = "api_error"
                break

            messages.append({"role": "assistant", "content": assistant_text})
            obs, done, _ = env.step(assistant_text)
            if not done:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Tool observation:\n{json.dumps(obs, ensure_ascii=False)}\n"
                            "Hãy gọi tool tiếp theo (trả về 1 JSON object) hoặc gọi 'finish'."
                        ),
                    }
                )

        traj = env.get_trajectory()
        actions = [{"tool": s["tool"], "args": s["args"]} for s in traj]
        final_db = env.dump_state()

        return {
            "seed": seed,
            "run_id": run_id,
            "difficulty": difficulty,
            "template": env.task_spec["template"],
            "task_spec": env.task_spec,
            "task_prompt": reset_obs["task_prompt"],
            "model": client.model,
            "provider": client.provider,
            "temperature": client.temperature,
            "max_steps": max_steps,
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "elapsed_sec": round(time.time() - t0, 3),
            "terminated_reason": env.terminated_reason,
            "api_error": api_error,
            "num_steps": len(traj),
            "messages": messages,
            "trajectory": traj,
            "actions": actions,
            "initial_db": reset_obs["initial_db"],
            "final_db": final_db,
        }
    finally:
        env.close()


def load_existing_pairs(output_path: Path) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    if not output_path.exists():
        return pairs
    with output_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                pairs.add((int(rec["seed"]), int(rec["run_id"])))
            except Exception:
                continue
    return pairs


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate raw agent trajectories for OrderSQLiteEnv.")
    parser.add_argument("--provider", choices=["gemini", "openrouter", "openai"], default="gemini")
    parser.add_argument("--model", type=str, default="gemini-3.1-flash-lite")
    parser.add_argument("--env-file", type=str, default=None)
    parser.add_argument(
        "--gemini-keys",
        type=str,
        default="GEMINI_API_KEY2,GEMINI_API_KEY4,GEMINI_API_KEY5",
        help="Comma-separated Gemini env var names to rotate.",
    )
    parser.add_argument("--seed-start", type=int, default=0)
    parser.add_argument("--num-tasks", type=int, default=15)
    parser.add_argument("--runs-per-task", type=int, default=2)
    parser.add_argument("--difficulty", choices=["easy", "medium", "hard", "mixed"], default="mixed")
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--max-steps", type=int, default=14)
    parser.add_argument("--max-tokens", type=int, default=384)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--output", type=str, default="data/raw_trajectories.jsonl")
    parser.add_argument("--resume", action="store_true", help="Skip (seed, run_id) already in output.")
    args = parser.parse_args()

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    existing = load_existing_pairs(out_path) if args.resume else set()
    if not args.resume and out_path.exists():
        out_path.unlink()

    jobs = [
        (seed, run_id)
        for seed in range(args.seed_start, args.seed_start + args.num_tasks)
        for run_id in range(args.runs_per_task)
        if (seed, run_id) not in existing
    ]

    print(
        f"Starting generation: provider={args.provider}, model={args.model}, "
        f"difficulty={args.difficulty}, temp={args.temperature}, "
        f"tasks={args.num_tasks} (seeds {args.seed_start}..{args.seed_start + args.num_tasks - 1}), "
        f"k={args.runs_per_task}, pending_jobs={len(jobs)}, workers={args.workers}"
    )

    if not jobs:
        print("Nothing to generate (all jobs already present).")
        return

    gemini_key_names = [k.strip() for k in args.gemini_keys.split(",") if k.strip()]
    client = LLMClient(
        provider=args.provider,
        model=args.model,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        env_file=args.env_file,
        gemini_keys=gemini_key_names if args.provider == "gemini" else None,
    )
    system_prompt = build_system_prompt()
    write_lock = threading.Lock()

    t_start = time.time()
    completed = 0
    reason_counts: dict[str, int] = {}

    try:
        with out_path.open("a", encoding="utf-8") as fout:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
                future_to_job = {
                    pool.submit(
                        run_single_episode,
                        client,
                        seed,
                        run_id,
                        args.difficulty,
                        args.max_steps,
                        system_prompt,
                    ): (seed, run_id)
                    for seed, run_id in jobs
                }
                for fut in concurrent.futures.as_completed(future_to_job):
                    rec = fut.result()
                    with write_lock:
                        fout.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        fout.flush()
                        completed += 1
                        r = rec["terminated_reason"] or "unknown"
                        reason_counts[r] = reason_counts.get(r, 0) + 1
                        if completed % 10 == 0 or completed == len(jobs):
                            elapsed = time.time() - t_start
                            print(
                                f"[{completed}/{len(jobs)}] elapsed={elapsed:.1f}s "
                                f"reasons={reason_counts}"
                            )
    finally:
        client.close()

    total_time = time.time() - t_start
    print(f"Done! Wrote {completed} raw trajectories to {out_path} in {total_time:.1f}s.")
    print(f"Termination breakdown: {reason_counts}")


if __name__ == "__main__":
    main()
