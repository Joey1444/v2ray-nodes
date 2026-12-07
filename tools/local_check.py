#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从**本机所在网络**复验已发布的订阅，把当下真能用的挑出来。

为什么需要它：订阅每 6 小时才更新一次，而免费公开代理存活以小时计；
另外 Actions 从美国机房探测，你在别处用——机房能通不等于你这里能通。

用法：
    python tools/local_check.py                 # 默认查大陆，连测 3 次
    python tools/local_check.py --region us
    python tools/local_check.py --region cn --times 3 --min 2

输出：sub-<region>-local.txt（明文）+ 控制台表格。不改动仓库里的订阅文件。
"""
import argparse
import concurrent.futures
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import filter as F  # noqa: E402

RAW = "https://raw.githubusercontent.com/Joey1444/v2ray-nodes/main/sub-{}.txt"


def load_region(region: str):
    try:
        text = F.decode_sub(F.fetch(RAW.format(region)))
    except Exception as e:
        print(f"拉取订阅失败：{e}", file=sys.stderr)
        return []
    return [l.strip() for l in text.splitlines() if l.strip()]


def check(args):
    i, line, url, expect, times = args
    best, passes = None, 0
    for attempt in range(times):
        # 每次尝试用不同端口槽位：verify_node 按 idx 分配本地端口，同一个 idx 连跑会撞端口
        _l, _u, ms, _e = F.verify_node((i * 10 + attempt, line, url, expect))
        if ms is not None:
            passes += 1
            best = ms if best is None else min(best, ms)
    return line, passes, best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--region", default="cn")
    ap.add_argument("--times", type=int, default=3, help="每个节点测几次")
    ap.add_argument("--min", type=int, default=2, help="至少通过几次才算可用")
    a = ap.parse_args()

    region = a.region.lower()
    if region not in F.REGIONS:
        print(f"没有这个地区：{region}（可选 {'/'.join(F.REGIONS)}）", file=sys.stderr)
        return 1

    lines = load_region(region)
    if not lines:
        print("订阅为空")
        return 1
    url, expect = F.REGIONS[region]["verify"]
    print(f"{F.REGIONS[region]['label']}（{region}）：{len(lines)} 个节点，每个测 {a.times} 次，"
          f"通过 {a.min} 次以上才算可用\n")

    jobs = [(i, line, url, expect, a.times) for i, line in enumerate(lines)]
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(jobs))) as ex:
        for line, passes, best in ex.map(check, jobs):
            results.append((line, passes, best))

    results.sort(key=lambda x: (-x[1], x[2] or 9e9))
    good = [r for r in results if r[1] >= a.min]
    for line, passes, best in results:
        mark = "✓" if passes >= a.min else "✗"
        lat = f"{best / 1000:.1f}s" if best else "—"
        print(f"{mark} {passes}/{a.times} {lat:>6}  {line}")

    out = Path(__file__).resolve().parent.parent / f"sub-{region}-local.txt"
    out.write_text("\n".join(r[0] for r in good) + "\n", encoding="utf-8")
    print(f"\n可用 {len(good)} / {len(results)} → 已写入 {out.name}")
    if good:
        print("把它导入客户端即可（这个文件只代表你此刻这台机器能通）")
    return 0 if good else 2


if __name__ == "__main__":
    sys.exit(main())
