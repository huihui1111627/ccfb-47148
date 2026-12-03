"""数据模型：内核参数、磁盘、容器、写日志进程、机器。"""
from dataclasses import dataclass, field
from typing import Callable, List, Optional


@dataclass
class KernelParams:
    """对应 /proc/sys/vm/dirty_* 的一组内核参数。"""
    dirty_ratio: float = 0.20             # dirty_ratio，默认 20%
    dirty_background_ratio: float = 0.10  # dirty_background_ratio，默认 10%
    dirty_bytes: int = 0                  # 非 0 时覆盖 dirty_ratio
    dirty_background_bytes: int = 0       # 非 0 时覆盖 dirty_background_ratio
    dirty_expire_ms: float = 30_000.0     # dirty_expire_centisecs=3000 -> 30s
    dirty_writeback_ms: float = 5_000.0   # dirty_writeback_centisecs=500 -> 5s
    max_pause_ms: float = 200.0           # balance_dirty_pages 单次睡眠上限
    pause_gain_ms: float = 100.0          # pause = gain * (dirty/limit - 1)
    per_bdi: bool = True                  # 是否按 per-bdi 限额节流（3.2+ 内核行为）
    dirtyable_fraction: float = 1.0       # 可脏内存占总内存比例（free + 可回收页缓存）

    def label(self):
        def mb(b):
            return f"{b/1e6:.0f}MB" if b < 1e9 else f"{b/1e9:.1f}GB"
        lim = f"bytes={mb(self.dirty_bytes)}" if self.dirty_bytes else f"ratio={self.dirty_ratio:.0%}"
        bg = f"bytes={mb(self.dirty_background_bytes)}" if self.dirty_background_bytes \
            else f"ratio={self.dirty_background_ratio:.0%}"
        return (f"dirty[{lim}] bg[{bg}] expire={self.dirty_expire_ms/1000:.0f}s "
                f"wb={self.dirty_writeback_ms/1000:.1f}s max_pause={self.max_pause_ms:.0f}ms "
                f"per_bdi={'on' if self.per_bdi else 'off'}")


@dataclass
class Disk:
    name: str
    write_bps: float            # 持续写速度，字节/秒
    # 运行时状态
    dirty: float = 0.0
    written: float = 0.0
    buckets: object = None      # deque[[ts_ms, bytes]] 脏页年龄桶（100ms 粒度）
    exp_idx: int = 0            # buckets 前缀中已过期的桶数
    expired: float = 0.0
    bdi_bg: float = 0.0         # 按带宽份额分到的阈值（仿真初始化时填）
    bdi_lim: float = 0.0
    procs: list = field(default_factory=list)


@dataclass
class Container:
    name: str
    mem_limit: int              # cgroup 内存上限，字节
    dirty: float = 0.0
    bg: float = 0.0
    lim: float = 0.0
    procs: list = field(default_factory=list)


@dataclass
class Proc:
    name: str
    disk: Disk
    rate_fn: Callable[[float], float]   # t(ms) -> 日志产生速率 字节/秒
    container: Optional[Container] = None
    # 运行时状态
    backlog: float = 0.0        # 已产生但还没写进页缓存的数据（应用侧缓冲）
    dirty: float = 0.0          # 该进程在页缓存里的脏页
    sleep_until: float = -1.0
    generated: float = 0.0
    stalls: list = field(default_factory=list)  # (start_ms, end_ms, reason)


@dataclass
class Machine:
    name: str
    desc: str
    mem_bytes: int
    disks: List[Disk]
    procs: List[Proc]
    params: KernelParams
    containers: List[Container] = field(default_factory=list)
