"""结果分析：卡顿事件合并、周期与触发原因、断电丢失量、朴素估计对比。"""

MERGE_GAP_MS = 2.0  # 间隔小于该值的连续暂停合并为一次"卡顿"


def attach_loss(series, avg_bps):
    """断电丢失秒数 = 脏数据量 / 工作负载长期平均入口速率（"丢了多少秒的数据"）。"""
    series["loss_s"] = [round(d * 1e6 / avg_bps, 3) if avg_bps > 0 else 0.0
                        for d in series["dirty_mb"]]


def merge_episodes(stalls, gap_ms=MERGE_GAP_MS):
    """把 (start,end,reason) 列表合并为卡顿事件 [(start,end,reasons)]。"""
    eps = []
    for s, e, r in sorted(stalls):
        if eps and s - eps[-1][1] <= gap_ms:
            eps[-1][1] = max(eps[-1][1], e)
            eps[-1][2].add(r)
        else:
            eps.append([s, e, {r}])
    return [(s, e, sorted(rs)) for s, e, rs in eps]


def proc_stats(stalls):
    """stalls: (start,end,reason) 单次暂停列表。返回单次暂停与合并卡顿事件两套指标。"""
    eps = merge_episodes(stalls)
    total = sum(e - s for s, e, _ in eps)
    longest = max((e - s for s, e, _ in eps), default=0.0)
    pause_max = max((e - s for s, e, _ in stalls), default=0.0)
    reasons = {}
    for _, _, rs in eps:
        for r in rs:
            reasons[r] = reasons.get(r, 0) + 1
    return {"episodes": [[round(s, 1), round(e, 1)] for s, e, _ in eps],
            "count": len(eps), "total_ms": round(total, 1),
            "max_ms": round(longest, 1),
            "pause_count": len(stalls), "pause_max_ms": round(pause_max, 1),
            "reasons": reasons}


def onset_periods(all_episodes, cluster_gap_ms=2_000.0):
    """卡顿周期：先把间隔 < cluster_gap 的事件并成"卡顿簇"（一次突发往往引起
    一串密集节流），再取簇起始间隔的中位数。"""
    starts = sorted(s for eps in all_episodes.values() for s, e in eps)
    if not starts:
        return None
    clusters = [starts[0]]
    for s in starts[1:]:
        if s - clusters[-1] > cluster_gap_ms:
            clusters.append(s)
    if len(clusters) < 3:
        return None
    diffs = sorted(b - a for a, b in zip(clusters, clusters[1:]))
    return diffs[len(diffs) // 2]


def dirty_crossings(ts, dirty_mb, lim_mb):
    """脏数据曲线向上穿越节流阈值的次数和间隔中位数（带 5% 滞回）。"""
    times = []
    above = False
    for t, v in zip(ts, dirty_mb):
        if v >= lim_mb * 0.999 and not above:
            times.append(t)
            above = True
        elif v < lim_mb * 0.95:
            above = False
    if len(times) >= 2:
        diffs = sorted(b - a for a, b in zip(times, times[1:]))
        return len(times), diffs[len(diffs) // 2]
    return len(times), None


def max_loss(series):
    return max(series["loss_s"]) if series["loss_s"] else 0.0


def naive_estimate(meta):
    """朴素估计：平均入口速率 < 磁盘总速度 => 断言不会卡。"""
    ok = meta["avg_ingress_mbps"] < meta["disk_total_mbps"]
    return {"ok": ok,
            "verdict": "平均写入 %.0fMB/s < 磁盘 %.0fMB/s，判定：不会卡顿"
                       % (meta["avg_ingress_mbps"], meta["disk_total_mbps"]) if ok else
                       "平均写入 %.0fMB/s >= 磁盘 %.0fMB/s，判定：有问题"
                       % (meta["avg_ingress_mbps"], meta["disk_total_mbps"])}


def summarize(result, meta):
    stalls = result["stalls"]
    per_proc = {name: proc_stats(s) for name, s in stalls.items()}
    all_eps = {n: p["episodes"] for n, p in per_proc.items()}
    series = result["series"]
    total_stall = sum(p["total_ms"] for p in per_proc.values())
    max_stall = max((p["max_ms"] for p in per_proc.values()), default=0.0)
    pause_max = max((p["pause_max_ms"] for p in per_proc.values()), default=0.0)
    pause_count = sum(p["pause_count"] for p in per_proc.values())
    n_ep = sum(p["count"] for p in per_proc.values())
    reasons = {}
    for p in per_proc.values():
        for r, c in p["reasons"].items():
            reasons[r] = reasons.get(r, 0) + c
    hits, cross_period = dirty_crossings(series["t"], series["dirty_mb"], series["lim_mb"][0])
    period = cross_period if cross_period is not None else onset_periods(all_eps)
    return {
        "per_proc": per_proc,
        "n_episodes": n_ep,
        "total_stall_ms": round(total_stall, 1),
        "max_stall_ms": round(max_stall, 1),
        "pause_max_ms": round(pause_max, 1),
        "pause_count": pause_count,
        "max_dirty_mb": round(result["max_dirty"] / 1e6, 1),
        "max_loss_s": round(max_loss(series), 2),
        "period_ms": period,
        "limit_hits": hits,
        "reasons": reasons,
    }
