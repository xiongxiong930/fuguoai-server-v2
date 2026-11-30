# 阶段 3 验收报告：多机分片 + 跨进程/跨机消息总线（2026-11-30）

- 归属立项：`立项-连接层极薄与业务池化分片-20261130.md` 阶段 3
- 前置：用户授权跳过阶段 2（provider 池化已被 P1 双报告证伪），直接进入阶段 3；第二轮"继续"授权跨机 Redis 后端落地
- 范围：**阶段3本体只本地**。未 commit / 未 docker commit；redis-py 已写入 requirements。续期收口仍只本地，未再碰 canary / 159（此前七文件部署按 11-30 日志已执行）。

---

## 1. 为什么跳过阶段 2

回源确认：阶段 2 立项目标"ASR/LLM/TTS 改为共享 worker 池"与自己的非目标（TTS 池化已证伪）矛盾。P1 双报告用硬数据否掉：ASR 无状态池化零收益、TTS 全量池化=重写级绑 conn、合成池化 K 必须≈并发说话数 → 高频全开 negative value。真实代码里所有 executor（chat 32 / asr 8 / intent 8 / judge 4…）早已是进程级共享池。继续做 = 重复劳动 + 违反实证原则，故用户选择直接跳阶段 3。

---

## 2. 改了什么

| 文件 | 改动 | 性质 |
|---|---|---|
| `fuguoai_core/utils/device_bus.py` | 新增：设备路由总线抽象，5 原语统一接口 + `touch_device` 续期，auto/file/noop/redis 后端分发 | 新增模块 |
| `fuguoai_core/utils/device_bus_redis.py` | 新增：Redis 跨机后端（SET+TTL 归属 / Lua 原子 unpublish + touch EXPIRE / XADD 路由 / XREADGROUP 消费组 + XACK + XAUTOCLAIM 兜底），client 可注入，续期按 TTL/3 节流 | 新增模块 |
| `fuguoai_core/utils/proc_ipc.py` | 补 `touch_device`（file 归属无 TTL，仅确认归属） | 新增原语 |
| `fuguoai_core/connection.py` | `_check_timeout()` 每 10s 调 `device_bus.touch_device()` 续期归属，单进程/file 零行为 | 生产接线 |
| `fuguoai_core/utils/connection_registry.py` | 三处 `from proc_ipc` → `from device_bus`（mark_online/offline/send_to_device） | 生产接线 |
| `app.py` | 消费端 IPC poller 一处 `proc_ipc` → `device_bus`，print 文案通用化 | 生产接线 |
| `config.yaml` 无改动；`deploy/cross-machine.example.env` | 新增跨机 env 示例（后端选择/Redis URL/TTL/AUTOCLAIM/wid 唯一），无真实密钥 | 配置模板 |
| `requirements.txt` | 加 `redis==8.2.0`（阶段3 Redis 后端依赖） | 依赖声明 |
| `tests/test_proc_ipc_cross_process.py` / `test_device_bus.py` / `test_device_bus_redis.py` | 新增三组测试 | 测试 |
| `bench_decouple/STAGE3_SHARDING.md` / `STAGE3_REPORT.md` | 方案 + 本报告 | 文档 |

**auto 模式零行为变化**：无 worker id → noop；有 worker id → file（复用 proc_ipc）。只有显式 `DEVICE_BUS_BACKEND=redis` + `FUGUOAI_REDIS_URL` 才走 Redis。

---

## 3. 验证了什么（全实测）

### 3.1 同机跨进程路由（2/2 PASS）
两独立进程（wid=1/2，共享临时文件总线）：跨进程归属可见、A 发消息 B poller 收到字节一致、本地设备不误路由、不误删对端归属、单进程 no-op。

### 3.2 Redis 后端（7/7 PASS，fakeredis 内存实现，Redis 命令语义真实）
- publish/owner_of + TTL 生效（掉线自动过期）
- Lua 原子 unpublish：非归属者删不掉、归属者可删
- touch 续期：仅归属者可 EXPIRE；节流窗口内不重复打 Redis；非归属者不能续别人的归属
- 跨 wid 路由：XADD 到正确 inbox、本地归属不路由
- 消费组 poller：消息投递 + XACK 后 pending 清零
- XAUTOCLAIM：悬挂消息（读未 ACK）被新 consumer 认领
- 未配 URL 时 no-op 不崩溃

### 3.3 接线回归（19/19 PASS）
device_bus / Redis / 跨进程 / backlog 四组混跑全绿；另有连接注册表事件测试 14/14 直跑通过（pytest 缺 async 插件时走脚本入口，非代码失败）。

### 3.4 真服务协议回归（5/5 PASS）
registry 改接线后起真 app.py：HTTP banner、hello→welcome、ping→pong、listen/abort 连接存活——字节形状全部不变，单进程行为零回归。

---

## 4. 完整链路

```
reuse_port（阶段1，内核按连接分散）
  → mark_online → device_bus.publish_device（file 或 redis 后端）
  → send_to_device 本地未命中 → device_bus.route_message
  → app.py 的 _on_ipc_message → 目标 worker 本地 registry.send_to_device → 设备
```
每段均有代码与测试覆盖。切换 file/redis 只改 env，registry/app 零改动。

---

## 5. 诚实边界

- 同机跨进程：真文件总线 + 真两进程，**已验证**。
- Redis 后端：逻辑用 fakeredis（内存实现，Redis 命令语义真实）验证 6/6；**未用真 Redis server 进程验证**（本机 brew/pip 装 redis-server 均失败），**未多机验证**。
- 分片容量未本机压测（本机 2 核 + 隐藏负载，多进程实测更差）；真容量需 canary/多机。
- 对讲 relay / 广播跨分片是否全覆盖，需真机验证。
- 设备归属 TTL 续期已落地：connection.py `_check_timeout()` 每 10s 调 `device_bus.touch_device()`；Redis 后端 Lua 仅归属者 EXPIRE + TTL/3 节流。真跨机心跳仍需多机实测。
- 阶段3代码未改协议、未 commit、未 docker commit；续期收口只本地验证，未再动 canary/159。

---

## 6. 下一步（需授权 + 真 Redis + 多机环境）

1. 部署真 Redis（本机 pip/brew 均失败，需用户环境或 apt/镜像）。
2. 用真 Redis 重跑 `test_device_bus_redis.py`（把 fakeredis client 换真 Redis.from_url）。
3. 跨机部署 ≥2 台 + 共享 Redis，`FUGUOAI_WORKER_ID` 全局唯一（host-pid 组合）。
4. 跨机验收：A 在机 1、B 在机 2，下行可达 + 对讲建链 + 熔断独立。
5. canary 灰度 → 用户确认 → 才动 159。
