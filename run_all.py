#!/usr/bin/env python3
"""跑全部场景：调参前/后仿真、S3 的 per-bdi 开关对照、验收核对，输出 HTML 报告。"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dirty_sim import scenarios, analysis, recommend, report
from dirty_sim.engine import simulate
from dirty_sim.model import KernelParams

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
TARGET_STALL_MS = 200.0
TARGET_LOSS_S = 5.0

REASON_CN = {
    "global": "全局 dirty 阈值",
}


def reason_cn(r):
    if r == "global":
        return "全局 dirty 阈值"
    if r.startswith("bdi:"):
        return f"盘 {r[4:]} 的 per-bdi 限额"
    if r.startswith("cgroup:"):
        return f"容器 {r[7:]} 的 memcg 限额"
    return r


def analysis_text(sc_name, before, after, meta):
    s, a = before["summary"], after["summary"]
    parts = []
    if s["n_episodes"] == 0:
        parts.append("调参前没有发生节流，但这不代表安全——")
    else:
        parts.append(
            f"调参前：卡顿事件 <b>{s['n_episodes']}</b> 次，单次暂停最长 "
            f"<b>{s['pause_max_ms']:.0f}ms</b>，单个节流期最长 {s['max_stall_ms']/1000:.1f}s，"
            f"累计 {s['total_stall_ms']/1000:.1f}s。")
    if s["period_ms"]:
        parts.append(f"卡顿起始间隔中位数 ≈ <b>{s['period_ms']/1000:.1f}s</b>（锯齿周期）。")
    if s["reasons"]:
        rs = "、".join(f"{reason_cn(k)} {v} 次" for k, v in s["reasons"].items())
        parts.append(f"触发来源：{rs}。")
    parts.append(f"峰值脏数据 {s['max_dirty_mb']:.0f}MB，断电最多丢 {s['max_loss_s']:.1f}s 数据。")
    parts.append(
        f"调参后：单次暂停最长 {a['pause_max_ms']:.0f}ms、断电最多丢 {a['max_loss_s']:.2f}s。")
    if a["n_episodes"] > 0:
        parts.append(
            f"注意：仍有 {a['n_episodes']} 个节流期（最长 {a['max_stall_ms']/1000:.1f}s）——"
            "突发数据总量超过丢失目标允许的脏数据上限时，进程只能按盘速消化积压，"
            "这是物理下限，任何内核参数都消除不了；要完全不卡只能放宽丢失目标（增大 dirty_bytes）"
            "或削平突发。调参把每次暂停压在目标内，并把丢失量封了顶。")
    else:
        parts.append("全部指标满足目标。")
    return " ".join(parts)


def verdict_text(summary):
    v = []
    if summary["pause_max_ms"] > TARGET_STALL_MS:
        v.append(f"单次暂停最长 {summary['pause_max_ms']:.0f}ms 超过 {TARGET_STALL_MS:.0f}ms 目标")
    if summary["max_loss_s"] > TARGET_LOSS_S:
        v.append(f"断电最多丢 {summary['max_loss_s']:.1f}s 数据，超过 {TARGET_LOSS_S}s 目标")
    if summary["max_stall_ms"] > 1000:
        v.append(f"单个节流期最长 {summary['max_stall_ms']/1000:.1f}s（进程持续被限速）")
    return "；".join(v) if v else "各项均在目标内"


def run_one(machine, duration_ms, tick_ms=1.0):
    res = simulate(machine, duration_ms, tick_ms=tick_ms)
    return res


def main():
    os.makedirs(OUT, exist_ok=True)
    t0 = time.time()
    scens = scenarios.get_scenarios()
    data = {"targets": {"max_stall_ms": TARGET_STALL_MS, "max_loss_s": TARGET_LOSS_S},
            "scenarios": []}
    validation = {"conservation": [], "convergence": [], "naive": []}
    params_rows = []

    for build, meta in scens:
        name = meta["name"]
        avg_bps = meta["avg_ingress_mbps"] * 1e6
        print(f"[{name}] before ...", flush=True)
        m = build()
        res_b = run_one(m, meta["duration_ms"])
        analysis.attach_loss(res_b["series"], avg_bps)
        sum_b = analysis.summarize(res_b, meta)

        # 推荐参数并复跑（丢失约束用平均入口速率）
        m2 = build()
        rec = recommend.recommend(m2, avg_bps, TARGET_STALL_MS, TARGET_LOSS_S)
        m2.params = rec
        print(f"[{name}] after ...", flush=True)
        res_a = run_one(m2, meta["duration_ms"])
        analysis.attach_loss(res_a["series"], avg_bps)
        sum_a = analysis.summarize(res_a, meta)

        runs = [
            {"label": "调参前（默认比例）", "params_label": m.params.label(),
             "series": res_b["series"], "summary": sum_b,
             "stallEpisodes": {n: p["episodes"] for n, p in sum_b["per_proc"].items()}},
        ]
        # S3 追加一组：关闭 per-bdi（老内核全局节流行为）对照
        if name == "s3-mixed-disks":
            m3 = build()
            m3.params = KernelParams(per_bdi=False)
            print(f"[{name}] legacy(no per-bdi) ...", flush=True)
            res_l = run_one(m3, meta["duration_ms"])
            analysis.attach_loss(res_l["series"], avg_bps)
            sum_l = analysis.summarize(res_l, meta)
            runs.append({"label": "对照：无 per-bdi（老内核）", "params_label": m3.params.label(),
                         "series": res_l["series"], "summary": sum_l,
                         "stallEpisodes": {n: p["episodes"] for n, p in sum_l["per_proc"].items()}})
        runs.append({"label": "调参后（按字节推荐值）", "params_label": rec.label(),
                     "series": res_a["series"], "summary": sum_a,
                     "stallEpisodes": {n: p["episodes"] for n, p in sum_a["per_proc"].items()}})

        sc = {"meta": meta, "naive": analysis.naive_estimate(meta),
              "verdict": verdict_text(sum_b), "runs": runs,
              "analysis_text": analysis_text(name, runs[0], runs[-1], meta),
              "sysctl": "\n".join(recommend.sysctl_lines(rec))}
        data["scenarios"].append(sc)

        # 守恒核对
        gen = sum(res_b["generated"].values())
        wr = sum(res_b["written"].values())
        rest = res_b["final_dirty"] + res_b["final_backlog"]
        err = abs(gen - wr - rest) / max(gen, 1.0)
        validation["conservation"].append(
            [name, f"{gen/1e9:.2f}GB", f"{wr/1e9:.2f}GB",
             f"{rest/1e6:.1f}MB", f"{err:.2e}"])
        # 朴素对比
        validation["naive"].append(
            [name, f'{meta["avg_ingress_mbps"]:.0f}', f'{meta["disk_total_mbps"]:.0f}',
             "没问题" if sc["naive"]["ok"] else "有问题",
             f'{sum_b["max_stall_ms"]:.0f}ms / {sum_b["n_episodes"]}次',
             f'{sum_b["max_loss_s"]:.1f}s'])
        params_rows.append(
            [name, f'{meta["mem_gb"]:.0f}GB',
             f'{rec.dirty_background_bytes/1e6:.0f}MB', f'{rec.dirty_bytes/1e6:.0f}MB',
             f'{rec.dirty_expire_ms/1000:.0f}s', f'{rec.dirty_writeback_ms/1000:.1f}s',
             f'{sum_a["pause_max_ms"]:.0f}ms', f'{sum_a["max_loss_s"]:.2f}s'])

    # 步长核对：S1 以 1ms 为参考，对比更细(0.5ms)/更粗(2ms)应收敛；
    # 粗步长(10/100ms) 单列，展示为什么必须逐毫秒推演
    print("[validate] tick convergence ...", flush=True)
    build1, meta1 = scens[0]
    conv_rows = []
    coarse_rows = []
    for tick in (0.5, 1.0, 2.0):
        m = build1()
        r = simulate(m, meta1["duration_ms"], tick_ms=tick)
        analysis.attach_loss(r["series"], meta1["avg_ingress_mbps"] * 1e6)
        s = analysis.summarize(r, meta1)
        conv_rows.append([f"{tick}ms", s["n_episodes"], f'{s["pause_max_ms"]:.1f}',
                          f'{s["max_stall_ms"]:.0f}', f'{s["total_stall_ms"]:.0f}',
                          f'{s["max_dirty_mb"]:.0f}', f'{s["max_loss_s"]:.2f}'])
    for tick in (10.0, 100.0):
        m = build1()
        r = simulate(m, meta1["duration_ms"], tick_ms=tick)
        analysis.attach_loss(r["series"], meta1["avg_ingress_mbps"] * 1e6)
        s = analysis.summarize(r, meta1)
        coarse_rows.append([f"{tick:.0f}ms", s["n_episodes"], f'{s["pause_max_ms"]:.1f}',
                            f'{s["max_stall_ms"]:.0f}', f'{s["total_stall_ms"]:.0f}',
                            f'{s["max_dirty_mb"]:.0f}', f'{s["max_loss_s"]:.2f}'])
    validation["convergence"] = conv_rows
    validation["coarse"] = coarse_rows

    # 汇总 HTML
    def table(headers, rows):
        out = ["<table><tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"]
        for r in rows:
            out.append("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>")
        return "".join(out) + "</table>"

    validation["conservation_html"] = table(
        ["场景", "产生总量", "已写回磁盘", "残留(脏+积压)", "相对误差"],
        validation["conservation"])
    validation["convergence_html"] = (
        "<p>场景 s1-small-hdd，以 1ms 为参考基准，更细（0.5ms）与 2ms 步长的关键指标应一致：</p>" + table(
            ["步长", "卡顿事件数", "单次暂停max ms", "节流期最长 ms", "累计节流 ms", "峰值脏数据MB", "断电最多丢s"],
            validation["convergence"])
        + "<p>粗步长对照——10ms/100ms 步长下节流事件被严重错估，这就是要逐毫秒推演的原因：</p>" + table(
            ["步长", "卡顿事件数", "单次暂停max ms", "节流期最长 ms", "累计节流 ms", "峰值脏数据MB", "断电最多丢s"],
            validation["coarse"]))
    validation["naive_html"] = table(
        ["场景", "平均入口MB/s", "磁盘MB/s", "朴素判定", "仿真最长卡顿/次数", "仿真断电丢失"],
        validation["naive"])
    data["validation"] = validation
    data["params_html"] = table(
        ["场景", "内存", "dirty_background_bytes", "dirty_bytes", "expire", "writeback",
         "调参后最长卡顿", "调参后断电丢失"], params_rows)

    with open(os.path.join(OUT, "results.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    report.render(data, os.path.join(OUT, "report.html"))
    print(f"done in {time.time()-t0:.1f}s -> {OUT}/report.html")

    # 终端简报
    for sc in data["scenarios"]:
        b = sc["runs"][0]["summary"]
        a = sc["runs"][-1]["summary"]
        print(f'{sc["meta"]["name"]}: before pause_max={b["pause_max_ms"]:.0f}ms '
              f'ep={b["n_episodes"]} loss={b["max_loss_s"]:.1f}s | '
              f'after pause_max={a["pause_max_ms"]:.0f}ms ep={a["n_episodes"]} '
              f'loss={a["max_loss_s"]:.2f}s')


if __name__ == "__main__":
    main()
