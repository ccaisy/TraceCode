"""Load test for the HTTP service (phase 5d).

Starts the server as a subprocess with the `loadtest` model (fixed TTFT and token
rate, no network, no cost), then runs N virtual users for D seconds. Each user
owns an API key and loops over a mix of scenarios:

- new    : POST /sessions, then a first turn in it
- chat   : another turn in the user's current session (history grows)
- tool   : a turn with one read_file round trip ("[tool]" prompt)

Reported per run: completed turns/s, turn latency and TTFT P50 / P95 / P99,
server overhead (latency minus the model's own scripted time), error rate by
status, and the server process' CPU and peak RSS.

    uv run python -m loadtest.run --users 50 --duration 30 [--label baseline] [--out FILE.json]
    uv run python -m loadtest.run --url http://127.0.0.1:8000 --keys key=t:u,...   # an already running server
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import multiprocessing
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx

MIX = (("chat", 0.6), ("tool", 0.3), ("new", 0.1))


@dataclass
class Sample:
    kind: str
    status: int
    latency_s: float
    ttft_s: float | None
    frames: int
    error: str = ""


@dataclass
class Result:
    label: str
    users: int
    duration_s: float
    model: dict
    samples: list[Sample] = field(default_factory=list)
    cpu_s: float = 0.0
    peak_rss_mb: float = 0.0
    wall_s: float = 0.0
    client_cpu_s: float = 0.0
    client_procs: int = 1


def pick(rng: random.Random) -> str:
    x, acc = rng.random(), 0.0
    for kind, share in MIX:
        acc += share
        if x < acc:
            return kind
    return MIX[-1][0]


async def one_turn(client: httpx.AsyncClient, headers: dict, sid: str, prompt: str, kind: str) -> Sample:
    start = time.perf_counter()
    ttft = None
    frames = 0
    error = ""
    try:
        async with client.stream("POST", f"/sessions/{sid}/turns", json={"prompt": prompt}, headers=headers) as r:
            if r.status_code != 200:
                await r.aread()
                return Sample(kind, r.status_code, time.perf_counter() - start, None, 0, r.text[:200])
            event = None
            async for line in r.aiter_lines():
                if line.startswith("event: "):
                    event = line[7:]
                    frames += 1
                    if event == "text_delta" and ttft is None:
                        ttft = time.perf_counter() - start
                    elif event == "error":
                        error = "error frame"
                elif line.startswith("data: ") and event == "turn_finished":
                    outcome = json.loads(line[6:])["outcome"]
                    if outcome != "done":
                        error = f"outcome {outcome}"
    except httpx.HTTPError as e:
        return Sample(kind, 0, time.perf_counter() - start, None, frames, f"{type(e).__name__}: {e}")
    return Sample(kind, 200, time.perf_counter() - start, ttft, frames, error)


async def user(client: httpx.AsyncClient, key: str, deadline: float, rng: random.Random, out: list[Sample]) -> None:
    headers = {"Authorization": f"Bearer {key}"}
    sid = None
    n = 0
    while time.perf_counter() < deadline:
        kind = pick(rng) if sid else "new"
        if kind == "new":
            try:
                r = await client.post("/sessions", headers=headers)
            except httpx.HTTPError as e:
                out.append(Sample("new", 0, 0.0, None, 0, f"{type(e).__name__}: {e}"))
                await asyncio.sleep(0.5)
                continue
            if r.status_code != 201:
                out.append(Sample("new", r.status_code, 0.0, None, 0, r.text[:200]))
                await asyncio.sleep(0.5)
                continue
            sid = r.json()["id"]
        n += 1
        prompt = ("[tool] read the readme " if kind == "tool" else "tell me more ") + str(n)
        out.append(await one_turn(client, headers, sid, prompt, kind))


def proc_stats(pid: int) -> tuple[float, float]:
    """(cpu seconds user+system, rss MB) of a Linux process."""
    with open(f"/proc/{pid}/stat") as f:
        parts = f.read().rsplit(")", 1)[1].split()
    tick = os.sysconf("SC_CLK_TCK")
    cpu = (int(parts[11]) + int(parts[12])) / tick
    with open(f"/proc/{pid}/status") as f:
        rss = next(int(line.split()[1]) for line in f if line.startswith("VmRSS:")) / 1024
    return cpu, rss


async def sample_server(pid: int, stop: asyncio.Event, result: Result) -> None:
    cpu0, _ = proc_stats(pid)
    while not stop.is_set():
        _, rss = proc_stats(pid)
        result.peak_rss_mb = max(result.peak_rss_mb, rss)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), 0.5)
    result.cpu_s = proc_stats(pid)[0] - cpu0


def start_server(data: Path, port: int, users: int, model: dict, env_extra: dict) -> subprocess.Popen:
    ws_root = data / "workspaces" / "load"
    for i in range(users):
        (ws_root / f"u{i}").mkdir(parents=True, exist_ok=True)
        (ws_root / f"u{i}" / "README.md").write_text("# readme\n" + "some text\n" * 50)
    env = {
        **os.environ,
        "TRACECODE_DATA": str(data),
        "TRACECODE_API_KEYS": ",".join(f"lt{i}=load:u{i}" for i in range(users)),
        "TRACECODE_RATE_PER_MIN": "100000", "TRACECODE_RATE_BURST": "1000",
        "TRACECODE_LOADTEST_TTFT": str(model["ttft_s"]), "TRACECODE_LOADTEST_TPS": str(model["tokens_per_s"]),
        "TRACECODE_LOADTEST_TOKENS": str(model["reply_tokens"]),
        **env_extra,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "tracecode.server", "--provider", "loadtest", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=data,
    )
    for _ in range(100):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=0.5).status_code == 200:
                return proc
        except httpx.HTTPError:
            time.sleep(0.1)
    proc.kill()
    raise RuntimeError("server did not start: " + proc.stderr.read().decode()[-2000:])


async def drive(url: str, keys: list[str], users: range, duration: float) -> tuple[list[Sample], float]:
    """Run virtual users `users` (indexes) against `url`; returns samples and this process' CPU seconds."""
    samples: list[Sample] = []
    n = len(users)
    limits = httpx.Limits(max_connections=n * 2, max_keepalive_connections=n * 2)
    t0 = os.times()
    async with httpx.AsyncClient(base_url=url, timeout=120, limits=limits) as client:
        deadline = time.perf_counter() + duration
        await asyncio.gather(*(user(client, keys[i % len(keys)], deadline, random.Random(i), samples) for i in users))
    t1 = os.times()
    return samples, (t1.user - t0.user) + (t1.system - t0.system)


def _worker(url: str, keys: list[str], start: int, stop: int, duration: float) -> tuple[list[Sample], float]:
    return asyncio.run(drive(url, keys, range(start, stop), duration))


async def run(args: argparse.Namespace) -> Result:
    model = {"ttft_s": args.ttft, "tokens_per_s": args.tps, "reply_tokens": args.tokens}
    result = Result(args.label, args.users, args.duration, model)
    data = Path(tempfile.mkdtemp(prefix="tracecode-load-"))
    proc = None
    url = args.url
    keys = [k.split("=")[0] for k in args.keys.split(",")] if args.keys else []
    try:
        if url is None:
            env_extra = dict(e.split("=", 1) for e in args.env)
            proc = start_server(data, args.port, args.users, model, env_extra)
            url = f"http://127.0.0.1:{args.port}"
            keys = [f"lt{i}" for i in range(args.users)]
        stop = asyncio.Event()
        sampler = asyncio.create_task(sample_server(proc.pid, stop, result)) if proc else None
        start = time.perf_counter()
        procs = max(1, min(args.procs, args.users))
        bounds = [(args.users * i // procs, args.users * (i + 1) // procs) for i in range(procs)]
        loop = asyncio.get_running_loop()
        with ProcessPoolExecutor(procs, mp_context=multiprocessing.get_context("spawn")) as pool:
            parts = await asyncio.gather(*(loop.run_in_executor(pool, _worker, url, keys, a, b, args.duration)
                                           for a, b in bounds))
        result.wall_s = time.perf_counter() - start
        for samples, cpu in parts:
            result.samples.extend(samples)
            result.client_cpu_s += cpu
        result.client_procs = procs
        stop.set()
        if sampler:
            await sampler
    finally:
        if proc is not None:
            proc.terminate()
            proc.wait(10)
        shutil.rmtree(data, ignore_errors=True)
    return result


def pct(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    values = sorted(values)
    k = max(0, min(len(values) - 1, round(p / 100 * (len(values) - 1))))
    return values[k]


def summarize(r: Result) -> dict:
    ok = [s for s in r.samples if s.status == 200 and not s.error]
    model_time = r.model["ttft_s"] + (r.model["reply_tokens"] / r.model["tokens_per_s"] if r.model["tokens_per_s"]
                                      else 0)
    scripted = {"chat": model_time, "new": model_time, "tool": model_time + r.model["ttft_s"]}
    overhead = [s.latency_s - scripted[s.kind] for s in ok]
    errors: dict[str, int] = {}
    for s in r.samples:
        if s.status != 200 or s.error:
            k = str(s.status) if s.status != 200 else s.error
            errors[k] = errors.get(k, 0) + 1
    lat = [s.latency_s for s in ok]
    ttft = [s.ttft_s for s in ok if s.ttft_s is not None]
    return {
        "label": r.label, "users": r.users, "duration_s": round(r.wall_s, 1), "turns_ok": len(ok),
        "turns_per_s": round(len(ok) / r.wall_s, 2) if r.wall_s else 0,
        "error_rate": round(1 - len(ok) / len(r.samples), 4) if r.samples else 0, "errors": errors,
        "latency_p50": round(pct(lat, 50), 3), "latency_p95": round(pct(lat, 95), 3),
        "latency_p99": round(pct(lat, 99), 3),
        "ttft_p50": round(pct(ttft, 50), 3), "ttft_p99": round(pct(ttft, 99), 3),
        "overhead_p50": round(pct(overhead, 50), 3), "overhead_p99": round(pct(overhead, 99), 3),
        "overhead_mean": round(statistics.fmean(overhead), 3) if overhead else None,
        "server_cpu_pct": round(100 * r.cpu_s / r.wall_s, 1) if r.wall_s else 0,
        "server_peak_rss_mb": round(r.peak_rss_mb, 1),
        "client_cpu_pct_per_proc": round(100 * r.client_cpu_s / r.wall_s / r.client_procs, 1) if r.wall_s else 0,
        "model": r.model,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--users", type=int, default=20)
    p.add_argument("--duration", type=float, default=20)
    p.add_argument("--label", default="run")
    p.add_argument("--port", type=int, default=8790)
    p.add_argument("--procs", type=int, default=6, help="load generator processes (one Python process "
                   "saturates at ~150 concurrent streams)")
    p.add_argument("--ttft", type=float, default=0.3)
    p.add_argument("--tps", type=float, default=50)
    p.add_argument("--tokens", type=int, default=60)
    p.add_argument("--env", action="append", default=[], metavar="K=V", help="extra server environment")
    p.add_argument("--url", help="use a running server instead of starting one")
    p.add_argument("--keys", help="with --url: key=tenant:user,... (one per virtual user, reused round robin)")
    p.add_argument("--out", type=Path, help="append the summary as one JSON line")
    args = p.parse_args(argv)
    result = asyncio.run(run(args))
    summary = summarize(result)
    print(json.dumps(summary, ensure_ascii=False))
    if args.out:
        with args.out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
