#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""依次运行 ETF 看板的数据构建脚本，并落一份日志和一份状态文件。

单独成脚本的理由：浏览器启动（`server.py --build`）和定时任务都需要同一套
「跑三个脚本 + 记日志 + 记成败」的逻辑，写成两份迟早会长歪。

产出：
- `data/build.log`        逐次追加的运行日志，超过 2MB 砍掉前一半
- `data/build_status.json` 最近一次构建的触发来源、时间、耗时与每个脚本的退出码，
                            看板「数据口径」页读它显示「上次数据构建」
- `data/build_in_progress.json` 构建进行中的标记（触发来源、开始时间、pid），
                            看板据此在构建期间暂缓重载；收尾时删除

退出码：ETF 三个脚本全部成功返回 0，任一失败返回 1；板块资金流链不参与退出码，
只写进 build_status.json 的 sector / sector_failed。
"""

from __future__ import annotations

import argparse
import atexit
import datetime as dt
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD_SCRIPTS = ("build_flow_periods.py", "build_flow_history.py", "build_index_weights.py")
# 板块资金流链：sync_data.py 要按批请求 496 个板块（每批 100 个、批间 60 秒），单次约 8 分钟，
# 所以只在定时任务或显式 --with-sector 时跑，随看板启动的构建不碰它。
SECTOR_SCRIPTS = ("sync_data.py", "build_weekly.py")
DATA_DIR = ROOT / "data"
LOG_FILE = DATA_DIR / "build.log"
STATUS_FILE = DATA_DIR / "build_status.json"
BUILD_MARKER_FILE = DATA_DIR / "build_in_progress.json"
LOG_MAX_BYTES = 2_000_000
LOG_LINE_CHARS = 500
TIMEOUT_SECONDS = 900
SECTOR_TIMEOUT_SECONDS = 1800


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def clip(text: str, limit: int = LOG_LINE_CHARS) -> str:
    """单行截断：build_flow_periods.py 会把整个周期快照打成一行 JSON，原样入日志会撑爆文件。"""
    text = text.rstrip()
    return text if len(text) <= limit else text[:limit] + f"…（此行共 {len(text)} 字符，已截断）"


def write_build_marker(trigger: str, started_at: str) -> None:
    """构建一开始就挂标记。

    页面读到这个标记就暂缓重载：三个脚本是顺序写的，periods 已换、history 未换的
    那几秒里重载，图上会缺当天那根柱。HTTP 服务直接读这个文件，所以标记写在 data/ 下。
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_MARKER_FILE.write_text(
        json.dumps({"trigger": trigger, "started_at": started_at, "pid": os.getpid()}, ensure_ascii=False),
        encoding="utf-8",
    )


def clear_build_marker() -> None:
    """只删自己写的标记：两次构建重叠时，先结束的一方不能把还在跑的那次标记删掉。"""
    try:
        marker = json.loads(BUILD_MARKER_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 读不出来就不碰它是谁的
        return
    if marker.get("pid") != os.getpid():
        return
    try:
        BUILD_MARKER_FILE.unlink()
    except OSError:
        pass


def touch_build_marker() -> None:
    """每跑一步刷一次 mtime：服务端按 mtime 判标记是否陈旧，所以它就是一个心跳。"""
    try:
        BUILD_MARKER_FILE.touch()
    except OSError:
        pass


def append_log(lines: list[str]) -> None:
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line.rstrip("\n") + "\n")


def trim_log() -> None:
    """日志超过上限时从中间砍断，保留后半截（最近的运行）。"""
    try:
        if LOG_FILE.stat().st_size <= LOG_MAX_BYTES:
            return
        raw = LOG_FILE.read_bytes()
        at = raw.find(b"\n", len(raw) // 2)
        LOG_FILE.write_bytes(raw[at + 1:] if at > 0 else raw[len(raw) // 2:])
    except OSError:
        pass


def child_env() -> dict[str, str]:
    """强制子进程用 UTF-8 输出。

    子进程 stdout 被捕获后按 UTF-8 解码；不指定的话 Python 按控制台代码页输出，
    定时任务下没有 PYTHONIOENCODING，中文日志就变成乱码。
    """
    return {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}


def run_one(name: str, timeout: int = TIMEOUT_SECONDS) -> dict:
    script = ROOT / name
    if not script.exists():
        print(f"[数据构建] 跳过 {name}：文件不存在", flush=True)
        append_log([f"[跳过] {name} 文件不存在"])
        return {"name": name, "rc": None, "seconds": 0.0, "skipped": True}

    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(ROOT),
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=child_env(),
        )
    except subprocess.TimeoutExpired:
        took = time.time() - started
        print(f"[数据构建] {name} 超时（超过 {timeout}s）", flush=True)
        append_log([f"[超时] {name} 超过 {timeout}s"])
        return {"name": name, "rc": -1, "seconds": round(took, 1), "timeout": True}
    except OSError as exc:
        print(f"[数据构建] {name} 启动失败：{exc}", flush=True)
        append_log([f"[失败] {name} 无法启动：{exc}"])
        return {"name": name, "rc": -1, "seconds": 0.0, "error": str(exc)}

    took = time.time() - started
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    append_log([f"[{name}] {clip(line)}" for line in out.splitlines()])
    append_log([f"[{name}!] {clip(line)}" for line in err.splitlines()])

    if proc.returncode == 0:
        print(f"[数据构建] {name} 完成，用时 {took:.1f}s", flush=True)
    else:
        tail = (err or out).splitlines()[-3:]
        print(
            f"[数据构建] {name} 失败（退出码 {proc.returncode}），用时 {took:.1f}s：{' / '.join(tail)}",
            flush=True,
        )
    return {"name": name, "rc": proc.returncode, "seconds": round(took, 1)}


def sector_due() -> tuple[bool, str]:
    """板块链每天只跑一次。

    weekly.json 当天已聚合就跳过：随看板启动会一天触发好几次构建，
    每次都请求 496 个板块会撞上服务端限流。
    """
    weekly = DATA_DIR / "weekly.json"
    if not weekly.exists():
        return True, "weekly.json 不存在"
    last = dt.datetime.fromtimestamp(weekly.stat().st_mtime).date()
    if last >= dt.date.today():
        return False, f"weekly.json 今天已聚合（{last:%Y-%m-%d}）"
    return True, f"weekly.json 最后聚合于 {last:%Y-%m-%d}"


def main() -> int:
    parser = argparse.ArgumentParser(description="依次运行 ETF 看板的数据构建脚本")
    parser.add_argument(
        "--trigger",
        default="manual",
        choices=("startup", "scheduled", "manual"),
        help="触发来源，写进 build_status.json，看板据此显示是随启动还是定时任务更新",
    )
    parser.add_argument(
        "--with-sector",
        action="store_true",
        help="同时补齐板块资金流（sync_data.py + build_weekly.py，约 8 分钟）；--trigger scheduled 时默认打开",
    )
    args = parser.parse_args()

    started_at = now_iso()
    t0 = time.time()
    append_log(["", f"=== {started_at} 触发：{args.trigger} ==="])
    write_build_marker(args.trigger, started_at)
    atexit.register(clear_build_marker)

    results = []
    for name in BUILD_SCRIPTS:
        touch_build_marker()
        results.append(run_one(name))

    sector = []
    if args.with_sector:
        due, why = True, "--with-sector 指定，强制补齐"
    elif args.trigger == "scheduled":
        due, why = sector_due()
    else:
        due, why = False, "随启动/手动构建默认不拉，需要时加 --with-sector"
    if due:
        print(f"[数据构建] 板块资金流：{why}，开始补齐（约 8 分钟）", flush=True)
        append_log(["", f"=== 板块资金流：{why} ==="])
        sector = [run_one(SECTOR_SCRIPTS[0], SECTOR_TIMEOUT_SECONDS)]
        touch_build_marker()
        if sector[0].get("rc") != 0:
            print("[数据构建] 跳过 build_weekly.py：sync_data.py 未成功", flush=True)
            append_log(["[跳过] build_weekly.py：sync_data.py 未成功，不聚合陈旧日频库"])
            sector.append({"name": "build_weekly.py", "rc": None, "seconds": 0.0, "skipped": True})
        else:
            sector.append(run_one(SECTOR_SCRIPTS[1], SECTOR_TIMEOUT_SECONDS))
            touch_build_marker()
    else:
        print(f"[数据构建] 跳过板块资金流：{why}", flush=True)
        append_log([f"[跳过] 板块资金流：{why}"])

    seconds = round(time.time() - t0, 1)
    failed = [r["name"] for r in results if r.get("rc") not in (0, None)]
    sector_failed = [r["name"] for r in sector if r.get("rc") not in (0, None)]
    ok = not failed

    status = {
        "schema_version": 1,
        "trigger": args.trigger,
        "python": sys.executable,
        "started_at": started_at,
        "finished_at": now_iso(),
        "seconds": seconds,
        "ok": ok,
        "scripts": results,
        "failed_scripts": failed,
        "sector": sector,
        "sector_failed": sector_failed,
    }
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATUS_FILE.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    append_log(
        [
            f"=== 结束 {status['finished_at']} 用时 {seconds}s 结果 "
            f"{'成功' if ok else '失败：' + ', '.join(failed)} ==="
        ]
    )
    trim_log()

    if sector:
        print(
            f"[数据构建] 板块资金流：{'失败 ' + '、'.join(sector_failed) if sector_failed else '完成'}",
            flush=True,
        )
    if ok:
        print(
            f"[数据构建] 全部完成（{len(results)} 个脚本，{seconds}s），已打开的页面会在几秒内自动重载"
            "（升到带版本探针的版本后，已开着的旧页面需手动刷新一次）",
            flush=True,
        )
        return 0
    print(f"[数据构建] 有脚本失败：{', '.join(failed)}，详见 data/build.log", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
