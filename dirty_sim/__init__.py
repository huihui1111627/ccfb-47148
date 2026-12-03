"""Linux 内核页缓存脏数据写回 / 写入节流仿真。

建模对象（对应真实内核机制）：
- dirty_background_ratio / dirty_background_bytes : 后台写回(flusher)启动阈值
- dirty_ratio / dirty_bytes                       : 进程被 balance_dirty_pages() 节流的阈值
- dirty_expire_centisecs                          : 脏页过期时间，过期页被周期写回
- dirty_writeback_centisecs                       : flusher 周期唤醒间隔
- balance_dirty_pages 的 pause                    : 超过节流阈值后进程每次脏一批页就睡 pause 毫秒
- per-bdi 限速（3.2+ 内核）                        : 每个块设备按带宽份额分配脏页限额，
  慢盘自己的脏页先顶到它自己的限额，写快盘的进程不被拖住
- memcg（容器）脏页限额                            : 容器内进程按 cgroup 内存上限单独算阈值
"""
