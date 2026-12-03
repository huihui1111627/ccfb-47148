# 内核页缓存脏数据写回 / 写入节流仿真

用纯 Python（无第三方依赖）模拟 Linux 内核 dirty page writeback 与 balance_dirty_pages
写入节流，逐毫秒推演脏数据量和每个写日志进程的状态，用来回答：

1. 脏数据涨到多少开始后台写回、涨到多少开始卡进程（比例/字节两种配法）；
2. 每台机器每个进程会被卡多少次、卡多久，卡顿周期和触发原因是什么；
3. 慢盘的脏数据会不会拖住写快盘的进程（per-bdi 对照）、容器内存限制怎么影响脏数据阈值；
4. 给定"单次暂停 ≤ S ms、断电丢失 ≤ L 秒数据"的目标，dirty_* 参数应该配多少。

## 运行

```bash
python3 run_all.py
```

产物在 `out/`：`report.html`（自包含报告，浏览器直接打开）、`results.json`（全部原始结果）。

## 模型假设（与内核机制的对应）

| 仿真 | 内核 |
|---|---|
| `dirty_background_ratio/_bytes` | 超过后 flusher 线程开始后台写回 |
| `dirty_ratio/_bytes` | 超过后 `balance_dirty_pages()` 让写进程睡眠节流 |
| `dirty_expire_ms` / `dirty_writeback_ms` | 脏页过期时间 / flusher 周期唤醒（`dirty_expire_centisecs` 等） |
| `pause = gain × (dirty/limit − 1)`，上限 `max_pause_ms` | 内核按超限程度决定睡眠时长 |
| per-bdi 限额 = 全局限额 × 盘带宽占比 | 3.2+ 内核按设备带宽份额分摊脏页限额，慢盘不拖快盘 |
| 容器阈值 = 比例 × cgroup 内存上限 | memcg 脏页记账（`memory.dirty_ratio` 等） |

指标口径：

- **单次暂停**：一次 `balance_dirty_pages` 睡眠，内核参数可直接控制其上限；
- **节流期**：连续被节流的合并事件（间隔 <2ms 的暂停算同一段），其长度由
  "突发数据量 / 磁盘速度"决定，是物理下限，参数消除不了；
- **断电丢失秒数** = 脏数据量 / 工作负载长期平均入口速率（"丢了多少秒的数据"）。

## 文件

- `dirty_sim/model.py` — 参数、磁盘、容器、进程、机器的数据模型
- `dirty_sim/engine.py` — 1ms 步长推演引擎（产生→写回→节流→采样）
- `dirty_sim/scenarios.py` — 4 类测试机器（8G/HDD、384G/SSD、快慢盘混插、容器）
- `dirty_sim/analysis.py` — 卡顿事件合并、周期检测、断电丢失、朴素估计对比
- `dirty_sim/recommend.py` — 由目标反推 dirty_* 参数并生成 sysctl 行
- `dirty_sim/report.py` — 自包含 HTML 报告生成
- `run_all.py` — 跑全部场景 + 验收核对（字节守恒、步长收敛、朴素估计对比）
