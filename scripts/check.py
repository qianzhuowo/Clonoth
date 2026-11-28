"""One entry point for local / server checks: backend tests, node+config self-check, optional frontend tests + build.

    python scripts/check.py [--suite all|backend|nodes|frontend] [--skip-frontend] [--with-frontend]
                            [--jobs N] [--output DIR] [pytest targets...]

Default suites: backend + nodes; frontend only with --with-frontend (servers do not build
the frontend). The nodes suite runs scripts/doctor.py against the tracked config.example.yaml
(a pre-push gate for repository content); after deploying, run scripts/doctor.py itself to
check the local data/config.yaml. Results go to test-results/check-<yyyymmdd-HHMMSS>/ (git-ignored): one
<suite>.log per suite, backend.xml (JUnit), doctor.json and summary.json. Only the latest
5 check-* runs are kept. Exit code 0 when every suite passes, otherwise 1.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS_DIR = ROOT / "test-results"
FRONTEND_DIR = ROOT / "adapters" / "web" / "frontend"
KEEP_RUNS = 5
SUITE_TIMEOUT_SEC = 1800
FRONTEND_TIMEOUT_SEC = 600
TIMEOUT_EXIT = 124


def _niced(cmd: list[str]) -> list[str]:
    # 低配服务器上降低优先级，不和正在运行的服务抢 CPU；Windows 没有 nice，原样执行。
    if os.name == "posix" and shutil.which("nice"):
        return ["nice", "-n", "10", *cmd]
    return cmd


def _run(cmd: list[str], log_path: Path, *, timeout: int, stdout_path: Path | None = None,
         cwd: Path = ROOT, env: dict[str, str] | None = None) -> int:
    with open(log_path, "w", encoding="utf-8") as log:
        out = open(stdout_path, "w", encoding="utf-8") if stdout_path else log
        try:
            proc = subprocess.run(_niced(cmd), cwd=str(cwd), env=env, stdout=out,
                                  stderr=subprocess.STDOUT if stdout_path is None else log,
                                  timeout=timeout)
            return proc.returncode
        except subprocess.TimeoutExpired:
            log.write(f"\n[check] timed out after {timeout}s\n")
            return TIMEOUT_EXIT
        finally:
            if stdout_path:
                out.close()


def suite_backend(out: Path, args: argparse.Namespace) -> int:
    cmd = [sys.executable, "-X", "utf8", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
           "--tb=short", *(args.targets or ["tests"]),
           f"--junitxml={out / 'backend.xml'}", f"--basetemp={out / 'tmp'}"]
    if args.jobs and args.jobs > 1:
        if importlib.util.find_spec("xdist") is not None:
            cmd += ["-n", str(args.jobs)]
        else:
            print("[check] pytest-xdist 未安装，--jobs 忽略，串行执行")
    code = _run(cmd, out / "backend.log", timeout=SUITE_TIMEOUT_SEC)
    if code == 0:
        # 通过时临时目录没有排查价值，删掉省磁盘。
        shutil.rmtree(out / "tmp", ignore_errors=True)
    return code


def suite_nodes(out: Path, args: argparse.Namespace) -> int:
    # check 是推送前门禁，只管入库内容：固定以 config.example.yaml 为配置，不受本机 data/config.yaml 影响。
    # 部署后自检（查 data/config.yaml）直接运行 scripts/doctor.py。
    cmd = [sys.executable, "-X", "utf8", "-B", str(ROOT / "scripts" / "doctor.py"), "--json",
           "--config", "config.example.yaml"]
    return _run(cmd, out / "nodes.log", timeout=SUITE_TIMEOUT_SEC, stdout_path=out / "doctor.json")


def suite_frontend(out: Path, args: argparse.Namespace) -> int:
    log_path = out / "frontend.log"
    npm = shutil.which("npm")
    if not (FRONTEND_DIR / "node_modules").is_dir() or npm is None:
        # 不自动安装依赖：安装要联网且耗内存，由开发者在构建机上手动 npm ci。
        log_path.write_text(f"node_modules 或 npm 缺失：先在 {FRONTEND_DIR} 执行 npm ci\n", encoding="utf-8")
        return 1
    env = dict(os.environ)
    env["NODE_OPTIONS"] = f"--max-old-space-size={os.environ.get('CHECK_NODE_MEM_MB', '1024')}"
    # 先跑前端单测（vitest，纯函数，几秒内完成），失败就不必再构建；日志分开写，build 不依赖测试。
    code = _run([npm, "run", "test:run"], out / "frontend-test.log", timeout=FRONTEND_TIMEOUT_SEC,
                cwd=FRONTEND_DIR, env=env)
    if code != 0:
        log_path.write_text("前端单测失败，未执行构建，见 frontend-test.log\n", encoding="utf-8")
        return code
    return _run([npm, "run", "build"], log_path, timeout=FRONTEND_TIMEOUT_SEC, cwd=FRONTEND_DIR, env=env)


SUITES = {"backend": suite_backend, "nodes": suite_nodes, "frontend": suite_frontend}


def _selected(args: argparse.Namespace) -> list[str]:
    if args.suite == "all":
        names = list(SUITES)
    elif args.suite:
        names = [args.suite]
    else:
        names = ["backend", "nodes"] + (["frontend"] if args.with_frontend else [])
    if args.skip_frontend:
        names = [n for n in names if n != "frontend"]
    return names


def _git_head() -> str | None:
    try:
        proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True,
                              text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _prune_runs() -> None:
    runs = sorted(p for p in RESULTS_DIR.glob("check-*") if p.is_dir())
    for old in runs[:-KEEP_RUNS]:
        shutil.rmtree(old, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Clonoth checks on repository content (nodes suite uses config.example.yaml; "
                    "run scripts/doctor.py after deploying to check data/config.yaml)")
    parser.add_argument("--suite", choices=["all", *SUITES])
    parser.add_argument("--skip-frontend", action="store_true")
    parser.add_argument("--with-frontend", action="store_true")
    parser.add_argument("--jobs", type=int, default=0, help="pytest-xdist workers (only if installed)")
    parser.add_argument("--output", help="output directory (default: test-results/check-<timestamp>)")
    parser.add_argument("targets", nargs="*", help="pytest targets (default: tests)")
    args = parser.parse_args(argv)

    if args.output:
        out = Path(args.output).resolve()
    else:
        out = RESULTS_DIR / f"check-{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)

    results = []
    for name in _selected(args):
        print(f"[check] {name} ...", flush=True)
        started = time.monotonic()
        code = SUITES[name](out, args)
        elapsed = round(time.monotonic() - started, 1)
        results.append({"suite": name, "exit_code": code, "elapsed_sec": elapsed})
        log_path = out / f"{name}.log"
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines() if log_path.is_file() else []
        print(f"[check] {name}: {'ok' if code == 0 else f'FAILED (exit {code})'} in {elapsed}s", flush=True)
        # 失败时打印日志尾部，通过时只打印最后一行摘要（如 pytest 的 passed 计数）。
        for line in (lines[-40:] if code else lines[-1:]):
            print(f"    {line}")

    summary = {"suites": results, "git_head": _git_head()}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.output:
        _prune_runs()
    failed = [r["suite"] for r in results if r["exit_code"] != 0]
    print(f"[check] results: {out}")
    print(f"[check] {'all passed' if not failed else 'failed: ' + ', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
