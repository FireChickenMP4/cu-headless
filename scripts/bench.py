#!/usr/bin/env python3
"""Reproducible local benchmark for cu-headless on an isolated temporary session."""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CU = str(ROOT / "cu-headless")


def timed(args: list[str], env: dict) -> tuple[float, str]:
    t0 = time.perf_counter()
    r = subprocess.run(
        [CU, *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return (time.perf_counter() - t0) * 1000.0, r.stdout.strip()


def parse_args(argv: list[str]) -> tuple[bool, int]:
    as_json = False
    runs = 3
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--json":
            as_json = True
            i += 1
        elif a == "--runs":
            if i + 1 >= len(argv):
                raise SystemExit("[error] --runs requires a positive integer")
            try:
                runs = int(argv[i + 1])
            except ValueError as e:
                raise SystemExit(f"[error] invalid --runs value: {argv[i + 1]}") from e
            if runs <= 0:
                raise SystemExit(f"[error] --runs must be > 0: {runs}")
            i += 2
        else:
            raise SystemExit(f"[error] unknown option: {a} (usage: bench.py [--runs N] [--json])")
    return as_json, runs


def _summarize(command: str, samples: list[float], output: str) -> dict:
    return {
        "command": command,
        "ms": round(statistics.median(samples)),
        "min_ms": round(min(samples)),
        "max_ms": round(max(samples)),
        "output": output,
    }


def main():
    as_json, runs = parse_args(sys.argv[1:])
    if not shutil.which("mousepad"):
        print("[error] mousepad is required for scripts/bench.py", file=sys.stderr)
        sys.exit(1)

    tmp = Path(tempfile.mkdtemp(prefix="cu-bench-"))
    env = os.environ.copy()
    env["CU_STATE_DIR"] = str(tmp / "state")
    env["CU_CACHE_DIR"] = str(tmp / "cache")
    env["CU_SESSION"] = "bench"
    env["LC_ALL"] = "C.UTF-8"

    timings: dict[str, list[float]] = {
        "ax": [],
        "shot": [],
        "unchanged": [],
        "click": [],
        "diff": [],
    }
    outputs: dict[str, str] = {}
    full_px = 1280 * 800
    rows: list[dict] = []

    try:
        ms_start, out_start = timed(["start", "--size", "1280x800"], env)
        rows.append(_summarize("cu-headless start --size 1280x800 (1x)", [ms_start], out_start))

        subprocess.run([CU, "launch", "--wait", "mousepad"], env=env, check=True, stdout=subprocess.DEVNULL)
        subprocess.run([CU, "wait", "--stable", "--timeout", "5"], env=env, check=True, stdout=subprocess.DEVNULL)

        for idx in range(runs):
            ms_ax, out_ax = timed(["ax", "--app", "mousepad", "--interactive"], env)
            timings["ax"].append(ms_ax)
            outputs["ax"] = f"{len(out_ax.encode('utf-8'))} bytes / {len(out_ax.splitlines())} lines"

            ms_shot, _ = timed(["shot"], env)
            timings["shot"].append(ms_shot)
            outputs["shot"] = f"{full_px:,} px"

            ms_unch, out_unch = timed(["shot", "--diff"], env)
            timings["unchanged"].append(ms_unch)
            outputs["unchanged"] = f"{out_unch} (0 images sent)"

            ax_json = json.loads(
                subprocess.run(
                    [CU, "ax", "--app", "mousepad", "--interactive", "--json"],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=True,
                ).stdout
            )
            file_ref = next(k for k, v in ax_json["refs"].items() if v.get("name", "").strip() == "File")
            ms_click, _ = timed(["click", "--ref", file_ref], env)
            timings["click"].append(ms_click)
            outputs["click"] = "menu opened"

            # Let the menu finish rendering before timing the single diff command
            time.sleep(0.25)
            subprocess.run([CU, "wait", "--stable", "--timeout", "3"], env=env, check=True, stdout=subprocess.DEVNULL)
            ms_diff, out_diff = timed(["shot", "--diff", "--grid", "100"], env)
            if "diff=" not in out_diff:
                raise RuntimeError(f"expected diff crop after menu open, got: {out_diff}")
            timings["diff"].append(ms_diff)
            m = re.search(r"(\d+)x(\d+)px", out_diff)
            if m:
                dw, dh = int(m.group(1)), int(m.group(2))
                pct = (1.0 - (dw * dh) / full_px) * 100.0
                outputs["diff"] = f"{dw}x{dh} px ({pct:.1f}% fewer pixels)"
            else:
                outputs["diff"] = out_diff

            subprocess.run([CU, "key", "Escape"], env=env, check=True, stdout=subprocess.DEVNULL)
            if idx + 1 < runs:
                subprocess.run([CU, "wait", "--stable", "--timeout", "5"], env=env, check=True, stdout=subprocess.DEVNULL)

        for w in json.loads(
            subprocess.run(
                [CU, "ls", "--json"],
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
            ).stdout
        ):
            subprocess.run([CU, "close", w["hex"]], env=env, stdout=subprocess.DEVNULL)
    finally:
        subprocess.run([CU, "stop", "--all", "--purge"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        shutil.rmtree(tmp, ignore_errors=True)

    rows.extend(
        [
            _summarize("cu-headless ax --app mousepad --interactive", timings["ax"], outputs["ax"]),
            _summarize("cu-headless shot (full 1280x800)", timings["shot"], outputs["shot"]),
            _summarize("cu-headless shot --diff (no visual change)", timings["unchanged"], outputs["unchanged"]),
            _summarize("cu-headless click --ref <File>", timings["click"], outputs["click"]),
            _summarize("cu-headless shot --diff --grid 100 (menu open)", timings["diff"], outputs["diff"]),
        ]
    )

    meta = {
        "runs": runs,
        "geometry": "1280x800",
        "platform": platform.platform(),
        "python": platform.python_version(),
    }

    if as_json:
        print(json.dumps({"meta": meta, "results": rows}, ensure_ascii=False, indent=2))
        return

    print(f"Benchmark ({runs} run{'s' if runs != 1 else ''}, {meta['geometry']}, Python {meta['python']}):")
    print()
    if runs > 1:
        print("| Command | Median | Min-Max | Output |")
        print("| --- | --- | --- | --- |")
        for r in rows:
            span = f"{r['min_ms']}-{r['max_ms']} ms" if r["min_ms"] != r["max_ms"] else f"{r['ms']} ms"
            print(f"| `{r['command']}` | {r['ms']} ms | {span} | {r['output']} |")
    else:
        print("| Command | Time | Output |")
        print("| --- | --- | --- |")
        for r in rows:
            print(f"| `{r['command']}` | {r['ms']} ms | {r['output']} |")


if __name__ == "__main__":
    main()
