"""测试场景：几 G 到几百 G 内存、机械盘/固态盘、平稳写/突发写、快慢盘混插、容器。

每个场景提供 build(params=None) -> Machine 和 meta 字典（含工作负载说明、
平均/峰值入口速率，用于和"只看平均速度"的朴素估计对比）。
"""
from .model import Disk, Container, Proc, Machine, KernelParams

GB = 1e9
MB = 1e6


# ---------- 工作负载曲线（t 单位 ms，返回字节/秒） ----------
def steady(rate):
    return lambda t: rate


def burst(base, peak, burst_ms, period_ms, offset_ms=0.0):
    """周期性突发：每个周期前 burst_ms 毫秒以 peak 速率写，其余时间 base。"""
    def f(t):
        ph = (t + offset_ms) % period_ms
        return peak if ph < burst_ms else base
    return f


def _workload_stats(procs_spec, duration_ms, step_ms=10.0):
    """数值积分出平均/峰值入口速率。"""
    total = 0.0
    peak = 0.0
    n = int(duration_ms / step_ms)
    for i in range(n):
        t = i * step_ms
        r = sum(fn(t) for _, fn in procs_spec)
        total += r * step_ms / 1000.0
        if r > peak:
            peak = r
    return total / (duration_ms / 1000.0), peak


def _mk_machine(name, desc, mem_bytes, disks_spec, procs_spec, params,
                containers_spec=None, duration_ms=120_000):
    disks = {nm: Disk(nm, spd) for nm, spd in disks_spec}
    containers = {}
    for cnm, climit in (containers_spec or []):
        containers[cnm] = Container(cnm, climit)
    procs = []
    for pname, dname, fn, cname in procs_spec:
        c = containers[cname] if cname else None
        procs.append(Proc(pname, disks[dname], fn, c))
    m = Machine(name, desc, mem_bytes, list(disks.values()), procs, params,
                list(containers.values()))
    return m


def _scenario(name, desc, mem_bytes, disks_spec, procs_spec, duration_ms,
              containers_spec=None):
    avg, peak = _workload_stats([(p[0], p[2]) for p in procs_spec], duration_ms)
    disk_total = sum(s for _, s in disks_spec)

    def build(params=None):
        spec = [(p[0], p[1], p[2], p[3] if len(p) > 3 else None) for p in procs_spec]
        return _mk_machine(name, desc, mem_bytes, disks_spec, spec,
                           params or KernelParams(), containers_spec, duration_ms)

    meta = {
        "name": name, "desc": desc, "mem_gb": mem_bytes / GB,
        "disks": {nm: spd / MB for nm, spd in disks_spec},
        "disk_total_mbps": disk_total / MB,
        "avg_ingress_mbps": avg / MB, "peak_ingress_mbps": peak / MB,
        "duration_ms": duration_ms,
        "procs": [p[0] for p in procs_spec],
        "containers": {c[0]: c[1] / MB for c in (containers_spec or [])},
    }
    return build, meta


def get_scenarios():
    """返回 [(build, meta), ...]。"""
    out = []

    # S1: 8GB 小内存 + 单机械盘，平稳写 + 周期性突发。平均速率 < 盘速（朴素估计说没事）。
    s1_procs = [
        ("log-a", "hdd", steady(15 * MB)),
        ("log-b", "hdd", steady(15 * MB)),
        ("log-c", "hdd", steady(15 * MB)),
        ("log-d", "hdd", steady(5 * MB)),
        ("log-burst", "hdd", burst(5 * MB, 900 * MB, 2_000, 30_000)),
    ]
    out.append(_scenario(
        "s1-small-hdd", "8GB 内存 / 单机械盘 120MB/s，4 路平稳写 + 1 路每 30s 突发 900MB/s×2s",
        8 * GB, [("hdd", 120 * MB)], s1_procs, 120_000))

    # S2: 384GB 大内存 + SATA SSD。平均入口 < 盘速（朴素估计说没事），但比例阈值高达
    # bg=38.4GB / limit=76.8GB：脏数据常年几十 GB，断电丢失窗口巨大；偶发的大突发
    # 顶到 limit 后，一次节流期以百秒计。
    s2_procs = [
        ("svc-1", "ssd", steady(20 * MB)),
        ("svc-2", "ssd", steady(20 * MB)),
        ("svc-3", "ssd", steady(20 * MB)),
        ("svc-4", "ssd", steady(20 * MB)),
        ("svc-burst1", "ssd", burst(0.0, 1_200 * MB, 6_000, 60_000, 0)),
        ("svc-burst2", "ssd", burst(0.0, 1_200 * MB, 6_000, 60_000, 30_000)),
        ("svc-mega", "ssd", burst(0.0, 5_000 * MB, 12_000, 400_000, 200_000)),
    ]
    out.append(_scenario(
        "s2-huge-mem", "384GB 大内存 / SATA SSD 500MB/s，默认比例阈值 bg=38.4GB limit=76.8GB，平稳+周期突发+偶发大突发",
        384 * GB, [("ssd", 500 * MB)], s2_procs, 400_000))

    # S3: 快慢盘混插。慢盘上的进程持续超写，验证 per-bdi 限额是否保护快盘进程。
    s3_procs = [
        ("fast-1", "nvme", steady(150 * MB)),
        ("fast-2", "nvme", steady(150 * MB)),
        ("slow-hog", "hdd-slow", steady(150 * MB)),
    ]
    out.append(_scenario(
        "s3-mixed-disks", "16GB 内存 / NVMe 1000MB/s + 慢机械盘 90MB/s，慢盘进程 150MB/s 持续超写",
        16 * GB, [("nvme", 1_000 * MB), ("hdd-slow", 90 * MB)], s3_procs, 120_000))

    # S4: 容器。logbox 容器内存上限 2GB，容器内进程按 2GB 算脏页阈值（c_lim=400MB），
    # 远早于全局阈值（12.8GB）。容器内突发写触发 memcg 节流，宿主机进程不受影响。
    s4_procs = [
        ("host-1", "ssd", steady(30 * MB), None),
        ("host-2", "ssd", steady(30 * MB), None),
        ("ct-1", "ssd", burst(30 * MB, 500 * MB, 2_000, 20_000, 0), "logbox"),
        ("ct-2", "ssd", burst(30 * MB, 500 * MB, 2_000, 20_000, 10_000), "logbox"),
    ]
    out.append(_scenario(
        "s4-container", "64GB 内存 / SSD 400MB/s，logbox 容器限 2GB 内存，容器内 2 路突发写 + 宿主机 2 路平稳写",
        64 * GB, [("ssd", 400 * MB)], s4_procs, 120_000,
        containers_spec=[("logbox", 2 * GB)]))

    return out
