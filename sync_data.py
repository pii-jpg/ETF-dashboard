#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同步东方财富行业板块日频资金流数据。

板块清单来自 data/blocks_seed.json —— 东方财富行业板块（fs=m:90+t:2）的全量快照，
属于准静态字典数据。名称在拉取时由 daykline 返回补全。

为什么清单随项目保存、而不是每次枚举：
    本机到 push2（板块列表接口所在域）的 TLS 连接会被服务端在重新协商阶段直接断开，
    curl 与 Python urllib 均复现；只有 push2his 的 daykline 接口稳定可用。
    而枚举 BK0001..BK1800 会把概念板块一并扫进来，无法区分行业与概念。

用法：
    python sync_data.py               按种子清单拉取并合并新交易日
    python sync_data.py --workers 3   调整并发（默认 1）
    python sync_data.py --scan        枚举 BK0001..BK1800 发现新增板块（低频、慢）

落盘 data/daily_flows.jsonl，一行一个交易日：
    {"date":"2026-11-13","rows":{"BK0475":[1225672704,1.43]}}
    rows[代码] = [主力净流入(元), 当日涨跌幅(%)]

合并规则：只补缺失的日期与板块，不覆盖本地已有值。接口只保留最近约 120 个
交易日，本地长期积累的序列不能被这个窗口侵蚀。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
SEED_FILE = DATA_DIR / "blocks_seed.json"
BLOCKS_FILE = DATA_DIR / "blocks.json"
DAILY_FILE = DATA_DIR / "daily_flows.jsonl"

DAYKLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "*/*",
}

SCAN_CODE_MAX = 1800
RETRIES = 2
REQUEST_TIMEOUT = 6
# 服务端按频率限流：超过阈值会临时拒绝连接。实测 1800 个请求并发 8 会触发，
# 且封禁可持续十余小时。这里每批 100 个、批间休眠 60 秒（约每分钟 100 个），宁可慢也不触发。
BATCH_SIZE = 100
BATCH_PAUSE = 60.0
# 批内再切成小块提交：冷却必须发生在“没有在飞请求”的时刻，否则 sleep 期间工作线程
# 照样把队列里的请求发出去，越限流越发请求。
CHUNK_SIZE = 20
# 连续这么多个请求都失败，判定碰上限流：先冷却重试，冷却后仍连续失败才判被封
ABORT_AFTER = 3
COOLDOWN_SECONDS = 90.0
MAX_COOLDOWNS = 2


def block_code(number: int) -> str:
    return f"BK{number:04d}"


def fetch_json(url: str) -> dict:
    """走系统 curl 取数。

    Python 的 OpenSSL TLS 栈会被服务端直接断开（RemoteDisconnected），而 Windows 自带
    的 curl 用 schannel，能正常拿到响应。实测同一 URL、同一时刻：curl 返回 200，
    urllib 反复 RemoteDisconnected。因此抓取统一走 curl 子进程。
    """
    last_error: Exception | None = None
    for attempt in range(RETRIES):
        try:
            result = subprocess.run(
                ["curl", "-s", "-m", str(REQUEST_TIMEOUT), url],
                capture_output=True,
                timeout=REQUEST_TIMEOUT + 5,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"curl 退出码 {result.returncode}")
            text = result.stdout.decode("utf-8", "replace").strip()
            if not text:
                raise RuntimeError("空响应")
            return json.loads(text)
        except Exception as exc:  # noqa: BLE001 - 网络抖动统一重试
            last_error = exc
            if attempt + 1 < RETRIES:
                time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"请求失败：{last_error}")


def to_float(value) -> float | None:
    if value is None or value == "-" or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_block_series(code: str) -> tuple[str | None, dict[str, list]]:
    """取单个板块的名称与日频序列。无效代码返回 (None, {})。"""
    query = (
        f"lmt=0&klt=101&secid=90.{code}"
        "&fields1=f1,f2,f3,f7"
        "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"
    )
    payload = fetch_json(f"{DAYKLINE_URL}?{query}")
    data = payload.get("data")
    if not isinstance(data, dict):
        return None, {}
    name = data.get("name")
    if not name:
        return None, {}

    series: dict[str, list] = {}
    for line in data.get("klines") or []:
        parts = line.split(",")
        if len(parts) < 13:
            continue
        net = to_float(parts[1])
        change = to_float(parts[12])
        if net is None or change is None:
            continue
        series[parts[0]] = [net, change]
    return name, series


def load_seed_codes() -> list[str]:
    if not SEED_FILE.exists():
        return []
    payload = json.loads(SEED_FILE.read_text(encoding="utf-8"))
    return payload.get("codes") or []


def load_blocks() -> dict[str, str]:
    if not BLOCKS_FILE.exists():
        return {}
    try:
        return json.loads(BLOCKS_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_blocks(blocks: dict[str, str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(sorted(blocks.items())), ensure_ascii=False, indent=1)
    BLOCKS_FILE.write_text(payload, encoding="utf-8")


def load_daily() -> dict[str, dict[str, list]]:
    days: dict[str, dict[str, list]] = {}
    if not DAILY_FILE.exists():
        return days
    with DAILY_FILE.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("date"):
                days[obj["date"]] = obj.get("rows") or {}
    return days


def save_daily(days: dict[str, dict[str, list]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lines = []
    for date in sorted(days):
        payload = json.dumps(
            {"date": date, "rows": days[date]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        lines.append(payload)
    DAILY_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def merge_history(days: dict[str, dict[str, list]], code: str, series: dict[str, list]) -> int:
    """只补缺失单元，已有值不动。返回新增单元数。"""
    added = 0
    for date, values in series.items():
        bucket = days.setdefault(date, {})
        if code not in bucket:
            bucket[code] = values
            added += 1
    return added


def stale_first(codes: list[str], days: dict[str, dict[str, list]]) -> list[str]:
    """最久没更新的板块排在前面。

    中途被限流中止时，先补的应该是最缺数据的那批。否则每次都从清单开头重来，
    尾部板块永远轮不到，日频库会越拖越碎。
    """
    last: dict[str, str] = {}
    for date, rows in days.items():
        for code in rows:
            if date > last.get(code, ""):
                last[code] = date
    return sorted(codes, key=lambda code: (last.get(code, ""), code))


def _run_codes(codes, workers, on_success, on_failure) -> None:
    """提交一小块代码并等它们全部结束。冷却只能发生在块与块之间，所以不跨块持有 future。"""
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_block_series, code): code for code in codes}
        for future in concurrent.futures.as_completed(futures):
            code = futures[future]
            try:
                name, series = future.result()
            except Exception as exc:  # noqa: BLE001 - 单个板块失败不影响整体
                on_failure(code, str(exc))
            else:
                on_success(code, name, series)


def sync_codes(
    days: dict[str, dict[str, list]],
    codes: list[str],
    workers: int,
) -> tuple[dict[str, str], list[str], bool]:
    """分批拉取，返回 ({代码: 名称}, 失败列表, 是否中止)。

    批间休眠 60 秒；批内每 CHUNK_SIZE 个评估一次连续失败，达到阈值就在块间真正停下来冷却，
    冷却结束把这一块里失败的代码重跑一遍。
    """
    found: dict[str, str] = {}
    failures: dict[str, str] = {}
    total = len(codes)
    batches = [codes[i:i + BATCH_SIZE] for i in range(0, total, BATCH_SIZE)]

    state = {"consecutive": 0, "peak": 0, "added": 0, "attempted": set()}

    def ok(code: str, name, series) -> None:
        state["consecutive"] = 0
        state["attempted"].add(code)
        failures.pop(code, None)
        if name:
            found[code] = name
            state["added"] += merge_history(days, code, series)

    def bad(code: str, message: str) -> None:
        state["consecutive"] += 1
        state["peak"] = max(state["peak"], state["consecutive"])
        state["attempted"].add(code)
        failures[code] = message

    cooldowns = 0
    aborted_any = False
    for index, batch in enumerate(batches, start=1):
        aborted = False
        for start in range(0, len(batch), CHUNK_SIZE):
            chunk = batch[start:start + CHUNK_SIZE]
            state["peak"] = 0
            _run_codes(chunk, workers, ok, bad)
            if state["peak"] < ABORT_AFTER:
                continue
            if cooldowns < MAX_COOLDOWNS:
                cooldowns += 1
                print(
                    f"[sync] 连续 {ABORT_AFTER} 个请求失败，降温停 {COOLDOWN_SECONDS:.0f} 秒再试"
                    f"（第 {cooldowns}/{MAX_COOLDOWNS} 次）",
                    flush=True,
                )
                time.sleep(COOLDOWN_SECONDS)
                state["consecutive"] = 0
                state["peak"] = 0
                retry = [code for code in chunk if code in failures]
                if retry:
                    _run_codes(retry, workers, ok, bad)
            else:
                aborted = True
                break
        done = len(state["attempted"])
        if aborted:
            aborted_any = True
            print(
                f"[sync] 冷却后仍连续 {ABORT_AFTER} 个请求失败，判定目标站点不可达（限流或封禁），中止同步",
                flush=True,
            )
            break
        print(
            f"[sync] batch {index}/{len(batches)} done={done}/{total} "
            f"blocks={len(found)} added_cells={state['added']} failed={len(failures)}",
            flush=True,
        )
        if batch and all(code in failures for code in batch):
            aborted_any = True
            print("[sync] 本批全部失败，中止同步", flush=True)
            break
        if index < len(batches):
            time.sleep(BATCH_PAUSE)

    return found, [f"{code}:{message}" for code, message in failures.items()], aborted_any


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="同步行业板块日频资金流")
    parser.add_argument("--workers", type=int, default=1, help="并发数，默认 1（高速并发会触发限流）")
    parser.add_argument("--scan", action="store_true", help=f"枚举 BK0001..BK{SCAN_CODE_MAX:04d} 发现新板块")
    args = parser.parse_args(argv)

    seed = load_seed_codes()
    blocks = load_blocks()

    if args.scan:
        codes = [block_code(n) for n in range(1, SCAN_CODE_MAX + 1)]
        print(f"[sync] 扫描 {codes[0]}..{codes[-1]}，共 {len(codes)} 个候选（较慢）")
    else:
        if not seed:
            print("[sync] data/blocks_seed.json 缺失或为空，无法确定板块清单")
            return 1
        codes = list(dict.fromkeys(seed))
        print(f"[sync] 按种子清单拉取 {len(codes)} 个行业板块")

    days = load_daily()
    codes = stale_first(codes, days)
    found, failures, aborted = sync_codes(days, codes, max(1, args.workers))

    if args.scan:
        seed_set = set(seed)
        new_codes = sorted((c for c in found if c not in seed_set), key=lambda c: int(c[2:]))
        if new_codes:
            shown = "、".join(f"{c}({found[c]})" for c in new_codes[:20])
            print(f"[sync] 扫到 {len(new_codes)} 个不在种子清单里的代码，人工确认后加入 blocks_seed.json：{shown}")
        merged = dict(blocks)
        merged.update(found)
        if seed_set:
            merged = {code: name for code, name in merged.items() if code in seed_set}
        blocks = merged
    else:
        blocks.update(found)

    save_blocks(blocks)
    save_daily(days)

    dates = sorted(days)
    span = f"{dates[0]} ~ {dates[-1]}" if dates else "无"
    print(f"[sync] 完成 blocks={len(blocks)} dates={len(dates)} span={span} failed={len(failures)}")
    for item in failures[:8]:
        print(f"[sync] failed {item}")
    if aborted:
        print("[sync] 已中止，本次数据不完整（退出码 2），重跑会从断点往下补")
        return 2
    if failures:
        print("[sync] 有失败项，重新运行本脚本会只补缺失的交易日")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
