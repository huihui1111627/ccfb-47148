"""参数推荐：给定"单次暂停不超过 S 毫秒、断电丢失不超过 L 秒数据"，反推 dirty_* 配置。

约束推导：
- 断电丢失：丢的脏数据最多为 limit 字节，换算成数据秒数 = limit / 平均入口速率，
  要求 <= L  ->  dirty_bytes <= avg_ingress * L
- 单次卡顿：进程被节流后要等 flusher 把脏数据从 limit 排回 background 才彻底缓解，
  排量 (limit - bg) 按最慢盘速度排，要求 <= S  ->  limit - bg <= slowest_disk * S
- 脏页过期时间直接决定"最老一页"的年龄上限，取 <= L
- 单次睡眠上限 max_pause 取 <= S
- 比例字段保留默认值：全局阈值用字节数（字节优先），容器 memcg 阈值仍按比例
  作用于容器内存上限（与内核 memcg 行为一致）
"""
from .model import KernelParams

MIN_LIMIT = 32 * 1e6  # 下限保护，避免把系统卡死


def recommend(machine, avg_ingress_bps, max_stall_ms, max_loss_s):
    slowest = min((d.write_bps for d in machine.disks if d.procs), default=None) \
        or min(d.write_bps for d in machine.disks)
    lim = avg_ingress_bps * max_loss_s / 1.15  # 1.15: 节流平衡点的脏数据会超调 limit 约 10-15%
    lim = min(lim, 0.5 * machine.mem_bytes * machine.params.dirtyable_fraction)
    lim = max(lim, MIN_LIMIT)
    drain_budget = slowest * max_stall_ms / 1000.0
    bg = lim - drain_budget
    if bg < 0.2 * lim:
        bg = 0.2 * lim
    return KernelParams(
        dirty_bytes=int(lim), dirty_background_bytes=int(bg),
        dirty_expire_ms=min(30_000.0, max_loss_s * 1000.0),
        dirty_writeback_ms=min(5_000.0, max(200.0, max_stall_ms * 5)),
        max_pause_ms=max_stall_ms,
        per_bdi=machine.params.per_bdi,
        dirtyable_fraction=machine.params.dirtyable_fraction,
    )


def sysctl_lines(params):
    """生成对应的 sysctl 配置行。"""
    return [
        f"vm.dirty_ratio = 0",
        f"vm.dirty_background_ratio = 0",
        f"vm.dirty_bytes = {params.dirty_bytes}",
        f"vm.dirty_background_bytes = {params.dirty_background_bytes}",
        f"vm.dirty_expire_centisecs = {int(params.dirty_expire_ms / 10)}",
        f"vm.dirty_writeback_centisecs = {int(params.dirty_writeback_ms / 10)}",
    ]
