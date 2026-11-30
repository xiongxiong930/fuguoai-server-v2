# 阶段 3 方案：多机分片 + 跨进程/跨机消息总线（2026-11-30）

- 归属立项：`立项-连接层极薄与业务池化分片-20261130.md` 阶段 3
- 状态：**本地 MVP 已验证（同机跨进程 + Redis 后端 fakeredis 6/6）**，真 Redis server / 跨机未验证（本机装 redis-server 失败）
- 范围：阶段3本体只本地验证，未 commit；续期收口仍只本地，未再碰 canary / 159。redis-py 已写入 requirements。

---

## 1. 已有资产（回源，不重复造轮子）

| 资产 | 状态 | 作用 |
|---|---|---|
| `run_multi.py` | 已有 | 父进程监管 N 个 `app.py` 子进程，`FUGUOAI_WORKERS` 启用；`FUGUOAI_WORKER_ID` 注入每 worker |
| `websocket_server.py` | 阶段1已改 | `FUGUOAI_WORKER_ID` 存在时 `reuse_port=True`，内核按连接分散到各 worker |
| `proc_ipc.py` | 已有 | 文件总线：`publish_device`/`unpublish_device`/`owner_of`/`route_message`/`start_poller` |
| `connection_registry.py` | 已有 | 三处接线：`mark_online`→publish、`mark_offline`→unpublish、`send_to_device` 本地未命中→route_message |
| `tests/test_proc_ipc_cross_process.py` | 本次新增 | 两真进程跨进程路由集成测试（2/2 PASS） |

---

## 2. 本次新增

- `fuguoai_core/utils/device_bus.py` + `device_bus_redis.py`：把 5 个原语抽象为可插拔后端（auto/file/noop/redis），另加 `touch_device` 心跳续期；registry 切换后端零改动。file 后端复用 proc_ipc（已验证）；redis 后端**已实现**（SET+TTL/Lua 原子删+续期/XADD/XREADGROUP+XACK+XAUTOCLAIM），用 fakeredis 验证 7/7，真 Redis server 未验。
- `tests/test_proc_ipc_cross_process.py`：验证跨进程路由全链路。

---

## 3. 本地验证结果（阶段3核心验收点）

`pytest tests/test_proc_ipc_cross_process.py` → **2 passed**：

| 检查 | 结果 |
|---|---|
| worker B publish devB → worker A 查 `owner_of("devB")=="2"`（跨进程可见） | ✅ |
| worker A `route_message("devB", msg)` → 写 inbox-2 → B 的 poller 回调收到，payload 字节一致 | ✅ |
| worker A 本地设备 `route_message` 返回 False（不误路由） | ✅ |
| worker A `unpublish_device("devB")` 返回 False（不误删 B 归属） | ✅ |
| 单进程（无 `FUGUOAI_WORKER_ID`）全部 no-op（零行为变化） | ✅ |

**结论**：同机多进程分片的设备归属与跨进程下行路由**正确**。配合阶段 1 的 `reuse_port`（内核分散连接）和阶段 0 的 3000 连接线程恒定，单机分片链路已闭环。

---

## 4. 跨机扩展：为什么文件总线不行，怎么换

### 4.1 局限

`proc_ipc` 的 `_dir()` 锚定本机 `data/.ipc` 目录。两台物理机的 `data/.ipc` 是各自本地文件系统，**互相不可见**，所以：
- 设备归属只在本机可见 → 跨机下行路由失败。
- 除非用共享 NFS 挂载（不推荐：延迟/一致性/单点）。

### 4.2 主选后端：Redis Streams

理由：pub/sub + 持久化 + 消费组 + 原子操作，正好覆盖 5 个原语；部署轻；已有 Redis 通常可复用。

| 原语 | Redis 实现 |
|---|---|
| `publish_device` | `SET fuguoai:dev:<device_id> <wid> EX <ttl>`（逐设备键，Hash field 无独立 TTL） |
| `touch_device` | Lua 仅 `GET == wid` 才 `EXPIRE ... EX <ttl>`；调用方按 TTL/3 节流，防 A 过期后 B 接管被 A 迟到心跳续上 |
| `unpublish_device` | Lua 脚本：仅当 `GET == wid` 才 `DEL`（原子，防误删） |
| `owner_of` | `GET fuguoai:dev:<device_id>` |
| `route_message` | `XADD fuguoai:inbox:<wid> * device_id <id> message <json>` |
| `start_poller` | 消费组 `XREADGROUP GROUP fuguoai <consumer> BLOCK 100 STREAMS fuguoai:inbox:<wid> >`，处理完 `XACK`；需 `XAUTOCLAIM` 兜底消费者崩溃 |

### 4.3 备选：NATS

JetStream 的 KV bucket 存归属 + subject 订阅做下行，延迟更低、无轮询；但需要额外部署 NATS 集群。适合对下行延迟敏感（对讲 relay）场景。

### 4.4 `device_bus.py` 切换方式

- 单进程：`DEVICE_BUS_BACKEND=noop`（默认 auto 下无 worker id 即 noop）。
- 同机分片：`DEVICE_BUS_BACKEND=file`（默认 auto 下有 worker id 即 file）。
- 跨机分片：`DEVICE_BUS_BACKEND=redis` + `FUGUOAI_REDIS_URL` → redis 后端已实现（本地 fakeredis 验证）。

registry 三处调用与 app.py 消费端已全部走 `device_bus`，切换后端时零改动。

---

## 5. 分片路由判据

- **连接方式**：`reuse_port` 由内核把新连接分散到 worker（已实现，11-30 实测 4 worker 同 bind 成功）。
- **设备归属**：以"实际建立连接的 worker"为准（`mark_online` 时 publish），不是 device_id hash 固定分片。原因：reuse_port 下内核按连接分配，无法预知设备落到哪个 worker；hash 分片需前置 L4 路由（Nginx stream hash），超出当前范围。
- **跨进程下行**：`owner_of` 查归属 → 非本地则 route 到 inbox → 目标 worker poller 回投本地 registry 发送（app.py:256 的 `_on_ipc_message` 已接）。

---

## 6. 跨机落地清单（✅=已完成，⬜=需真 Redis + 多机环境）

1. ✅ 实现 redis 后端（6 原语 + Lua 原子 unpublish/touch + 消费组 poller + AUTOCLAIM 兜底，fakeredis 7/7 验证）。
2. ✅ `connection_registry.py` 三处 + `app.py` 一处 `from proc_ipc` 改为 `from device_bus`（auto 模式零行为变化，真服务协议回归 5/5）。
3. ✅ Redis 依赖/配置：`deploy/cross-machine.example.env`（env 示例）；`requirements.txt` 已加 `redis==8.2.0`，生产仍需注入真 `FUGUOAI_REDIS_URL`。
4. ⬜ 跨机部署：≥2 台机器 + 共享 Redis；`FUGUOAI_WORKER_ID` 全局唯一（用 `host-pid` 组合，避免两机 worker-0 冲突）。
5. ✅ 验收脚本就绪：`tools/cross_machine_acceptance.py`（6 原语 + 跨 worker 路由 + 消费组 ACK + TTL 续期 + 快照，`--fakeredis` 本地自检 15/15 PASS；真机设 `FUGUOAI_REDIS_URL` 直接跑）。附两机操作清单 `bench_decouple/跨机验收操作清单.md`。
6. ⬜ 跨机验收执行：设备 A 在机 1、设备 B 在机 2，A→B 下行消息可达、对讲可建链、熔断状态独立（脚本+清单已备，待用户提供 ≥2 机 + 共享 Redis 环境）。
7. ⬜ canary 灰度 → 用户确认 → 才动 159。

---

## 7. 诚实边界

- 同机跨进程：真文件总线 + 真两进程，已验证。Redis 后端逻辑：fakeredis（内存实现，Redis 命令语义真实）验证 6/6；**真 Redis server 进程未验证**（本机 brew/pip 装 redis-server 均失败）、**跨机未验证**，不能声称"多机已可用"。
- 设备归属 TTL：心跳续期已落 `connection.py:_check_timeout()`（每 10s 调 `device_bus.touch_device`），Redis 后端 Lua 仅归属者续期 + TTL/3 节流；单进程/file 后端 no-op。真跨机心跳仍需多机实测。
- 分片容量未在本机压测（11-30 教训：本机 2 核 + 隐藏负载，多进程反而更差）；真容量需 canary/多机环境实测。
- 对讲 relay / 广播的跨分片转发目前只靠 `send_to_device` 路由，是否覆盖所有对讲路径需真机验证。
- 阶段3代码全程未改协议、未 commit、未 docker commit；续期收口只本地验证，未再动 canary/159（此前阶段0/1/3七文件已按授权热补两机，见 11-30 日志）。
