"""逐时刻推演引擎：默认 1ms 步长，模拟脏页产生、后台写回、过期写回和写入节流。

每个 tick 的顺序（与内核行为对应）：
1. 各进程产生日志数据，先进应用侧 backlog；
2. flusher 判断：全局/单盘脏数据超过 background 阈值、或有脏页过期且到了周期唤醒点、
   或全局已超过节流阈值 -> 该盘按磁盘速度写回（最旧的页先写回）；
3. 各进程把 backlog 写进页缓存：若任一适用阈值（全局 / 本盘 bdi / 容器 memcg）被超过，
   则脏一小批后睡眠 pause 毫秒（balance_dirty_pages 的节流），否则按内存速度写入。
"""
from collections import deque

BUCKET_MS = 100.0          # 脏页年龄桶粒度
MEMCPY_BPS = 2e9           # 未被节流时写页缓存的速度（内存拷贝量级）
MIN_BATCH = 64 * 1024      # 被节流时每次睡眠前允许脏的最小批量


def thresholds(params, dirtyable):
    """按比例/按字节两种配法求 (background, limit)，字节数非 0 时覆盖比例。"""
    bg = params.dirty_background_bytes if params.dirty_background_bytes > 0 \
        else params.dirty_background_ratio * dirtyable
    lim = params.dirty_bytes if params.dirty_bytes > 0 \
        else params.dirty_ratio * dirtyable
    return min(bg, lim), lim


def _add_bucket(disk, t, nbytes):
    bt = t // BUCKET_MS * BUCKET_MS
    if disk.buckets and disk.buckets[-1][0] == bt:
        disk.buckets[-1][1] += nbytes
    else:
        disk.buckets.append([bt, nbytes])


def _drain(disk, nbytes):
    """从最旧的桶开始写回 nbytes，维护过期计数。"""
    rem = nbytes
    bs = disk.buckets
    while rem > 0 and bs:
        b = bs[0]
        take = b[1] if b[1] <= rem else rem
        b[1] -= take
        rem -= take
        if disk.exp_idx > 0:           # 前缀是过期桶
            disk.expired -= take
            if b[1] <= 0:
                bs.popleft()
                disk.exp_idx -= 1
        elif b[1] <= 0:
            bs.popleft()


def reset(machine):
    for d in machine.disks:
        d.dirty = d.written = 0.0
        d.buckets = deque()
        d.exp_idx = 0
        d.expired = 0.0
        d.procs = []
    for c in machine.containers:
        c.dirty = 0.0
        c.procs = []
    for p in machine.procs:
        p.backlog = p.dirty = p.generated = 0.0
        p.sleep_until = -1.0
        p.stalls = []
        p.disk.procs.append(p)
        if p.container is not None:
            p.container.procs.append(p)


def simulate(machine, duration_ms, tick_ms=1.0, sample_ms=100.0):
    """跑一遍仿真，返回时间序列和每进程卡顿记录。"""
    reset(machine)
    p = machine.params
    dirtyable = machine.mem_bytes * p.dirtyable_fraction
    bg, lim = thresholds(p, dirtyable)
    tot_speed = sum(d.write_bps for d in machine.disks)
    for d in machine.disks:
        d.bdi_bg = bg * d.write_bps / tot_speed
        d.bdi_lim = lim * d.write_bps / tot_speed
    for c in machine.containers:
        # memcg：比例作用于容器内存上限；若全局配了字节数，容器取两者较小
        c.bg = p.dirty_background_ratio * c.mem_limit
        c.lim = p.dirty_ratio * c.mem_limit
        if p.dirty_background_bytes > 0:
            c.bg = min(c.bg, p.dirty_background_bytes)
        if p.dirty_bytes > 0:
            c.lim = min(c.lim, p.dirty_bytes)
        c.bg = min(c.bg, c.lim)

    series = {"t": [], "dirty_mb": [], "bg_mb": [], "lim_mb": [], "loss_s": [],
              "disks": {d.name: [] for d in machine.disks},
              "backlog_mb": {pr.name: [] for pr in machine.procs}}
    gen_total = 0.0         # 累计产生量，断电丢失秒数 = 脏数据 / 长期平均入口速率
    t = 0.0
    next_sample = 0.0
    last_wake = -1e18
    dt_s = tick_ms / 1000.0
    disks = machine.disks
    procs = machine.procs
    max_dirty = 0.0

    while t < duration_ms - 1e-9:
        # ---- 1. 日志产生 ----
        gen = 0.0
        for pr in procs:
            g = pr.rate_fn(t) * dt_s
            if g > 0:
                pr.backlog += g
                pr.generated += g
                gen += g
        gen_total += gen

        # ---- 2. flusher 写回 ----
        woke = False
        if t - last_wake >= p.dirty_writeback_ms:
            last_wake = t
            woke = True
        D = 0.0
        for d in disks:
            D += d.dirty
        for d in disks:
            # 过期扫描（前缀指针单调推进，摊还 O(1)）
            cut = t - p.dirty_expire_ms
            bs = d.buckets
            ei = d.exp_idx
            nb = len(bs)
            exp = d.expired
            while ei < nb and bs[ei][0] <= cut:
                exp += bs[ei][1]
                ei += 1
            d.exp_idx = ei
            d.expired = exp
            if d.dirty <= 0:
                continue
            cont_over_bg = any(pr.container is not None and pr.container.dirty > pr.container.bg
                               for pr in d.procs)
            active = (d.dirty > d.bdi_bg) or (woke and d.expired > 0) \
                or (D > lim) or cont_over_bg
            if not active:
                continue
            wb = d.write_bps * dt_s
            if wb > d.dirty:
                wb = d.dirty
            before = d.dirty
            _drain(d, wb)
            d.dirty -= wb
            d.written += wb
            f = wb / before
            for pr in d.procs:
                dec = pr.dirty * f
                pr.dirty -= dec
                if pr.container is not None:
                    pr.container.dirty -= dec
        D = 0.0
        for d in disks:
            D += d.dirty
        if D > max_dirty:
            max_dirty = D

        # ---- 3. 进程写页缓存（可能被节流） ----
        for pr in procs:
            if pr.backlog <= 0 or t < pr.sleep_until:
                continue
            d = pr.disk
            over = D / lim
            reason = "global"
            if p.per_bdi and d.bdi_lim > 0:
                o = d.dirty / d.bdi_lim
                if o > over:
                    over, reason = o, "bdi:" + d.name
            if pr.container is not None and pr.container.lim > 0:
                o = pr.container.dirty / pr.container.lim
                if o > over:
                    over, reason = o, "cgroup:" + pr.container.name
            if over > 1.0:
                chunk = pr.rate_fn(t) * dt_s
                if chunk < MIN_BATCH:
                    chunk = MIN_BATCH
                if chunk > pr.backlog:
                    chunk = pr.backlog
                pause = p.pause_gain_ms * (over - 1.0)
                if pause < 1.0:
                    pause = 1.0
                elif pause > p.max_pause_ms:
                    pause = p.max_pause_ms
                pr.stalls.append((t, t + pause, reason))
                pr.sleep_until = t + pause
            else:
                chunk = MEMCPY_BPS * dt_s
                if chunk > pr.backlog:
                    chunk = pr.backlog
            pr.backlog -= chunk
            pr.dirty += chunk
            d.dirty += chunk
            D += chunk
            if pr.container is not None:
                pr.container.dirty += chunk
            _add_bucket(d, t, chunk)

        # ---- 4. 采样 ----
        if t >= next_sample:
            series["t"].append(round(t, 1))
            series["dirty_mb"].append(round(D / 1e6, 2))
            series["bg_mb"].append(round(bg / 1e6, 2))
            series["lim_mb"].append(round(lim / 1e6, 2))
            rate = gen_total / t if t > 1000.0 and gen_total > 0 else 0.0  # 字节/ms
            series["loss_s"].append(round(D / rate / 1000.0, 3) if rate > 0 else 0.0)
            for d in disks:
                series["disks"][d.name].append(round(d.dirty / 1e6, 2))
            for pr in procs:
                series["backlog_mb"][pr.name].append(round(pr.backlog / 1e6, 2))
            next_sample += sample_ms
        t += tick_ms

    return {
        "series": series,
        "bg": bg, "lim": lim,
        "max_dirty": max_dirty,
        "stalls": {pr.name: list(pr.stalls) for pr in procs},
        "generated": {pr.name: pr.generated for pr in procs},
        "written": {d.name: d.written for d in disks},
        "final_dirty": sum(d.dirty for d in disks),
        "final_backlog": sum(pr.backlog for pr in procs),
    }
