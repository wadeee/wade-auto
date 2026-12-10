# -*- coding: utf-8 -*-
"""批量并发提交视频生成任务，并把每个 prompt 的真实结果汇总成 CSV。

设计原则：**不做任何重试 / 兜底**。
一次请求失败了就如实记为失败（含异常类型、HTTP 状态、最后轮询状态），
这样才能测出真实的失败率。超时设置只是为了不让线程无限挂住，超时同样计为失败。

关于视频地址（重要）：
    平台在任务完成之后才异步把成片归档到自己的对象存储，通常需要 10~60 秒。
    所以「刚看到 completed 就立刻读 url」大概率拿到的是上游临时直链
    （storage_mode=direct，剪映/火山 CDN，几小时后失效）。
    本脚本会：
      1. 优先认 storage_mode == "bucket" 的顶层 url；
      2. 否则轮询 /v1/tasks/{id}/video-storage，直到 source == "bucket"；
      3. 超过 BUCKET_WAIT 秒仍拿不到，才退回上游直链，并在 CSV 里标记 fallback。

用法：
    python get_video_model_test.py                     # 按下方配置全并发跑一遍
    python get_video_model_test.py --concurrency 5     # 指定并发数
    python get_video_model_test.py --dry-run           # 只验证流程，不发请求
    python get_video_model_test.py --no-wait-bucket    # 不等归档，直接记当前 url
"""

import argparse
import csv
import json
import os
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests

# ================= 配置区域 =================
API_BASE_URL = "https://niuniuapis.top"
# 替换为你的实际 API Key
API_TOKEN = "sk-LL5iriYqDmsB188fase92Udy7BjWuesP859CpcZNvtksstje"

MODEL = "niuniu-seedance-2-0-mini-s"
SECONDS = 5
RESOLUTION = "480p"
ASPECT_RATIO = "16:9"

PROMPTS = [
    "电影感雨夜地铁口，人物从伞下抬头望向霓虹招牌，镜头从背后缓慢推进",
    "复古日系小巷雨天，撑伞少女缓缓回头，镜头横向平移跟拍",
    "清晨森林薄雾，人物背着背包穿过林间小路，镜头缓慢环绕拍摄",
    "雪夜城市街头，男孩独自站在路灯下，镜头缓慢变焦拉远",
    "暖调落日公路，人物骑着单车向前，远景长镜头平稳跟随",
    "老城区傍晚，人物坐在台阶上望向远方，固定镜头轻微手持晃动",
    "深夜便利店门口，人物推门走出，慢动作镜头轻微仰拍",
    "秋日金黄银杏大道，人物抬手接住飘落树叶，镜头缓慢俯拍",
    "江边夜色，人物靠在护栏远眺江面，镜头从人物侧脸缓缓摇向水面",
    "沙漠星空下的夜晚，人物站在车旁仰望银河，镜头环绕并缓慢升起",
]

# 默认全并发：同时发出 len(PROMPTS) 个任务
CONCURRENCY = len(PROMPTS)

# 连接/读取超时（秒）。只为避免线程卡死，超时会记为 failure。
REQUEST_TIMEOUT = (15, 120)
# 单个任务轮询上限：视频生成较慢，默认 15 分钟
POLL_TIMEOUT = 900
# 轮询间隔（秒）
POLL_INTERVAL = 10

# 等待归档进桶的最长时间与查询间隔（秒）
BUCKET_WAIT = 120
BUCKET_INTERVAL = 3

OUT_DIR = os.path.dirname(os.path.abspath(__file__))

HEADERS = {
    "Authorization": f"Bearer {API_TOKEN}",
    "Content-Type": "application/json",
}

# CSV 列顺序
FIELDS = [
    "index",          # prompt 序号
    "prompt",         # 原始 prompt
    "model",
    "seconds",
    "resolution",
    "aspect_ratio",
    "outcome",        # success / error / timeout
    "total_seconds",  # 端到端总耗时（提交 + 轮询）
    "create_seconds",  # 提交接口耗时
    "poll_seconds",   # 轮询阶段耗时
    "poll_count",     # 轮询次数
    "last_status",    # 最后一次看到的任务状态
    "task_id",
    "storage_mode",   # bucket / direct / flovd / unknown
    "url_source",     # video-object / video-storage / fallback-upstream
    "bucket_wait_seconds",  # 等桶链额外花的时间
    "video_url",
    "http_status",    # 最后一次 HTTP 状态码
    "error_type",     # 异常类型，如 SSLError / HTTPError / ReadTimeout
    "error_message",  # 异常内容（截断 400 字）
    "started_at",
    "finished_at",
]
# ============================================

# requests.Session 不是线程安全的，每个线程各自持有一个
_local = threading.local()
_print_lock = threading.Lock()

# 由 main() 根据命令行设置
WAIT_BUCKET = True


def get_session():
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        _local.session = s
    return s


def log(msg):
    with _print_lock:
        print(msg, flush=True)


def make_payload(prompt, model):
    return {
        "model": model,
        "prompt": prompt,
        "seconds": SECONDS,
        "resolution": RESOLUTION,
        "aspect_ratio": ASPECT_RATIO,
        # 需要参考素材时在这里补 "references"，并在 prompt 里用 @图1 引用
    }


def create_task(prompt, model, stats):
    """提交任务，返回 task_id。任何失败都向上抛，由调用方记账。"""
    url = f"{API_BASE_URL}/v1/videos"
    t0 = time.time()
    resp = get_session().post(
        url, headers=HEADERS, json=make_payload(prompt, model), timeout=REQUEST_TIMEOUT
    )
    stats["create_seconds"] = round(time.time() - t0, 3)
    stats["http_status"] = resp.status_code
    resp.raise_for_status()

    result = resp.json()
    task_id = (
        result.get("task_id")
        or result.get("id")
        or (result.get("data") or {}).get("task_id")
    )
    if not task_id:
        raise RuntimeError(f"响应中没有 task_id: {json.dumps(result, ensure_ascii=False)[:300]}")
    return task_id


def pick_url_from_object(result):
    """从 OpenAI Video 对象里取地址（顶层 url / video_url 同值）。"""
    return (
        result.get("video_url")
        or result.get("url")
        or (result.get("metadata") or {}).get("url")
        or ((result.get("data") or {}).get("metadata") or {}).get("url")
        or ""
    )


def fetch_storage_url(task_id, stats):
    """查询桶链专用接口，返回 (url, source, status) ；失败返回 (None, None, None)。"""
    url = f"{API_BASE_URL}/v1/tasks/{task_id}/video-storage"
    try:
        resp = get_session().get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
    except requests.exceptions.RequestException:
        return None, None, None
    stats["http_status"] = resp.status_code
    if resp.status_code != 200:
        return None, None, None
    try:
        data = resp.json()
    except ValueError:
        return None, None, None
    return data.get("url"), data.get("source"), data.get("status")


def resolve_video_url(task_id, result, stats):
    """拿到最终的视频地址，尽量保证是桶链。

    返回 (url, storage_mode, url_source)。
    """
    mode = str(result.get("storage_mode") or "").lower()
    object_url = pick_url_from_object(result)

    if mode == "bucket" and object_url:
        return object_url, mode, "video-object"

    if not WAIT_BUCKET:
        return object_url, mode or "unknown", "fallback-upstream"

    # 任务对象里还不是桶链：说明归档还没落库，轮询 video-storage 等它
    deadline = time.time() + BUCKET_WAIT
    stats["bucket_wait_start"] = time.time()
    while time.time() < deadline:
        storage_url, source, status = fetch_storage_url(task_id, stats)
        if storage_url and source == "bucket":
            return storage_url, "bucket", "video-storage"
        stats["last_status"] = f"completed+archiving({status or 'pending'})"
        time.sleep(BUCKET_INTERVAL)

    # 等不到就退回当前对象里的地址（可能是上游直链），CSV 会标记出来
    return object_url, mode or "unknown", "fallback-upstream"


def poll_task(task_id, stats):
    """轮询到终态，返回 (视频链接, storage_mode, url_source)。超时/失败都向上抛。"""
    url = f"{API_BASE_URL}/v1/videos/{task_id}"
    deadline = time.time() + POLL_TIMEOUT
    polls = 0

    while time.time() < deadline:
        polls += 1
        stats["poll_count"] = polls
        resp = get_session().get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
        stats["http_status"] = resp.status_code
        resp.raise_for_status()

        result = resp.json()
        status = str(
            result.get("status") or (result.get("data") or {}).get("status") or ""
        ).lower()
        stats["last_status"] = status

        if status in ("succeeded", "success", "completed"):
            video_url, mode, source = resolve_video_url(task_id, result, stats)
            if not video_url:
                raise RuntimeError(
                    f"任务成功但没有视频链接: {json.dumps(result, ensure_ascii=False)[:300]}"
                )
            return video_url, mode, source

        if status in ("failed", "error"):
            raise RuntimeError(f"任务失败: {json.dumps(result, ensure_ascii=False)[:300]}")

        time.sleep(POLL_INTERVAL)

    raise TimeoutError(f"轮询超时 {POLL_TIMEOUT}s，最后状态: {stats.get('last_status') or '未知'}")


def run_one(index, prompt, model, dry_run=False):
    """跑一个 prompt，返回一行结果。绝不吞异常——失败也返回带错误信息的行。"""
    row = {field: "" for field in FIELDS}
    row.update(
        index=index,
        prompt=prompt,
        model=model,
        seconds=SECONDS,
        resolution=RESOLUTION,
        aspect_ratio=ASPECT_RATIO,
    )
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row["started_at"] = started_at

    stats = {"http_status": "", "create_seconds": "", "poll_count": "", "last_status": ""}
    t0 = time.time()
    poll_start = None

    if dry_run:
        row["outcome"] = "skipped"
        row["total_seconds"] = 0
        row["finished_at"] = started_at
        return row

    try:
        task_id = create_task(prompt, model, stats)
        row["task_id"] = task_id
        log(f"[{index}] 已提交 task_id={task_id}（创建耗时 {stats['create_seconds']}s）")

        poll_start = time.time()
        video_url, mode, source = poll_task(task_id, stats)
        row["video_url"] = video_url
        row["storage_mode"] = mode
        row["url_source"] = source
        row["outcome"] = "success"
    except Exception as e:  # noqa: BLE001 这里就是要捕获一切并记账
        is_timeout = isinstance(e, (TimeoutError, requests.exceptions.Timeout))
        row["outcome"] = "timeout" if is_timeout else "error"
        row["error_type"] = type(e).__name__
        row["error_message"] = str(e).replace("\n", " ")[:400]
    finally:
        total = time.time() - t0
        row["total_seconds"] = round(total, 2)
        row["create_seconds"] = stats["create_seconds"]
        row["poll_seconds"] = round(time.time() - poll_start, 2) if poll_start else ""
        row["poll_count"] = stats["poll_count"]
        row["last_status"] = stats["last_status"]
        row["http_status"] = stats["http_status"]
        wait_start = stats.get("bucket_wait_start")
        row["bucket_wait_seconds"] = round(time.time() - wait_start, 1) if wait_start else ""
        row["finished_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    return row


def summarize(rows, elapsed):
    """真实成功率/失败率与耗时统计。"""
    total = len(rows)
    if total == 0:
        return
    counts = {}
    for r in rows:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1

    success = counts.get("success", 0)
    log("")
    log("=" * 62)
    log(f"总计 {total} 个 prompt | 总墙钟耗时 {elapsed:.1f}s")
    for k in ("success", "error", "timeout", "skipped"):
        if counts.get(k):
            log(f"  {k:<8} {counts[k]:>3} 个  ({counts[k] / total * 100:5.1f}%)")
    if total - counts.get("skipped", 0):
        real = total - counts.get("skipped", 0)
        log(f"  真实成功率 {success}/{real} = {success / real * 100:.1f}%"
            f" | 真实失败率 {(real - success) / real * 100:.1f}%")

    ok = [r for r in rows if r["outcome"] == "success"]
    if ok:
        times = [r["total_seconds"] for r in ok]
        log(f"  成功耗时: 平均 {statistics.mean(times):.1f}s | "
            f"中位 {statistics.median(times):.1f}s | "
            f"最快 {min(times):.1f}s | 最慢 {max(times):.1f}s")

        # 桶链命中情况：这才是「返回的是不是我的地址」的直接指标
        bucket = [r for r in ok if r["storage_mode"] == "bucket"]
        direct = [r for r in ok if r["storage_mode"] == "direct"]
        log(f"  桶链命中 {len(bucket)}/{len(ok)}"
            f"（storage_mode=bucket）"
            f"{f' | 仍为上游直链 {len(direct)} 条' if direct else ''}")
        waits = [r["bucket_wait_seconds"] for r in ok if r["bucket_wait_seconds"] != ""]
        if waits:
            log(f"  等归档耗时: 平均 {statistics.mean(waits):.1f}s | "
                f"最长 {max(waits):.1f}s")
        for r in ok:
            if r["storage_mode"] != "bucket":
                log(f"    ! #{r['index']} 未取到桶链: {r['url_source']} -> {r['video_url'][:80]}")

    fails = [r for r in rows if r["outcome"] in ("error", "timeout")]
    if fails:
        log("  失败明细:")
        for r in fails:
            log(f"    #{r['index']} {r['error_type']}: {r['error_message'][:110]}")
    log("=" * 62)


def main():
    global POLL_TIMEOUT, POLL_INTERVAL, WAIT_BUCKET, BUCKET_WAIT

    parser = argparse.ArgumentParser(description="并发跑视频生成任务并汇总 CSV")
    parser.add_argument("--concurrency", type=int, default=CONCURRENCY,
                        help=f"同时发出的请求数（默认 {CONCURRENCY}）")
    parser.add_argument("--model", default=MODEL, help="模型名")
    parser.add_argument("--poll-timeout", type=int, default=POLL_TIMEOUT, help="单任务轮询上限(秒)")
    parser.add_argument("--interval", type=float, default=POLL_INTERVAL, help="轮询间隔(秒)")
    parser.add_argument("--bucket-wait", type=int, default=BUCKET_WAIT,
                        help=f"等归档进桶的最长时间(秒，默认 {BUCKET_WAIT})")
    parser.add_argument("--no-wait-bucket", action="store_true",
                        help="不等归档，任务完成时看到什么地址就记什么")
    parser.add_argument("--out", default="", help="CSV 输出路径（默认自动带时间戳）")
    parser.add_argument("--dry-run", action="store_true", help="只跑流程写 CSV，不发网络请求")
    args = parser.parse_args()

    POLL_TIMEOUT, POLL_INTERVAL = args.poll_timeout, args.interval
    WAIT_BUCKET = not args.no_wait_bucket
    BUCKET_WAIT = args.bucket_wait

    out_path = args.out or os.path.join(
        OUT_DIR, f"batch_{datetime.now():%Y%m%d_%H%M%S}.csv"
    )

    log(f"--- 开始批量任务 | {len(PROMPTS)} 个 prompt | 并发 {args.concurrency} | "
        f"模型 {args.model} | 轮询超时 {POLL_TIMEOUT}s | "
        f"等桶链 {'开(' + str(BUCKET_WAIT) + 's)' if WAIT_BUCKET else '关'} ---")
    log(f"CSV 输出: {out_path}")

    rows = []
    wall_start = time.time()
    write_lock = threading.Lock()

    # 边跑边落盘：中途 Ctrl+C 也不会丢掉已完成的结果
    with open(out_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        fh.flush()

        with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
            futures = {
                pool.submit(run_one, i + 1, p, args.model, args.dry_run): (i + 1, p)
                for i, p in enumerate(PROMPTS)
            }
            done = 0
            for fut in as_completed(futures):
                index, _ = futures[fut]
                row = fut.result()
                done += 1
                with write_lock:
                    writer.writerow(row)
                    fh.flush()
                rows.append(row)
                log(f"[{done}/{len(PROMPTS)}] #{index} -> {row['outcome']} "
                    f"({row['total_seconds']}s)"
                    f"{' [' + str(row['storage_mode']) + ']' if row['storage_mode'] else ''}"
                    f"{' ' + row['video_url'] if row['video_url'] else ''}")

    summarize(rows, time.time() - wall_start)
    log(f"结果已保存: {out_path}")


if __name__ == "__main__":
    main()
