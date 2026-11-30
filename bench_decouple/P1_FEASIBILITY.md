# P1 provider 池化可行性评估（2026-11-30）

## 结论先行

P1 不是一个可"顺手做"的增量改造，而是 **TTS provider 接口的重写级改造**。回源代码 + 本地量化后，我的判断是：**当前不应在真实代码上动它**——风险远超收益，且无法在设备不在线的情况下充分验证重写后的全链路。

## 回源码事实（file:line 证据）

| 组件 | per-connection 状态 | 能否简单共享 | 池化收益 |
|---|---|---|---|
| **TencentASR** | 无状态（`secret_id/key/output_dir`），HTTP 请求丢全局 `_ASR_EXECUTOR(8)` | 能（本就无状态） | **零**：200 实例仅 19.55ms、内存 +0MB |
| **ASR 收音线程** | `conn.asr_priority_thread`（绑 conn，非 provider） | 不能（属于连接） | 池化 provider 省不掉这 1 线程/连接 |
| **TTS base** | `self.conn` 实例属性 + 2 队列 + opus_encoder + 独占 WSS；`open_audio_channels` 起 2 线程 | **不能**：conn 贯穿所有方法 | 高，但必须重写接口 |
| **LLM / Memory / Intent** | 已在用进程级共享 executor / 单例 | 基本已共享 | 低 |

## 本地量化（`bench_decouple/p1_pool_probe.py`）

```
ASR: 200 实例 = 19.55ms 总计（0.098ms/个），RSS 增量 0.0MB
TTS base: self.conn=conn → true；每实例 2 个 threading.Thread
TencentASR: 持久 WSS = false；无状态 HTTP = true
```

## 为什么不能顺手做

1. **TTS 深度绑定连接**：`self.conn` 在 tts/base.py 全程引用（sample_rate、client_abort、sentence_id、stop_event、队列…）。要池化必须把 conn 改成每个方法的参数、队列改成 per-session、线程从"每实例 2 个"改成"池级 2 个 + session 路由"。这是重写整个 TTS 播放管线。
2. **无法充分验证**：设备当前不在线（canary ws gauge 无数据），重写后跑不了真实 voice-to-voice 全链路；而 TTS 管线正是延迟优化（预建连接）和双 stop 兜底（设备卡"说话中"修复）所在，改动极易回退这些已验证修复。
3. **收益不确定**：即使 TTS 池化，QPS 受上游 TTS 服务约束；省下的是线程/WSS，但引入 session 路由复杂度和新的竞态面。

## 与 P0 的关系

- P0（懒初始化）已让"在线不说话"连接零组件成本——这已经把连接数和业务实例数解耦了一大步。
- **高频对话场景**（用户选定）：每台都说话，TTS 必建。此时瓶颈是"同时在合成的路数"，由上游 TTS 并发能力决定，池化 provider 并不能凭空增加上游并发。
- 真正从 100→千级靠的是：连接层极薄（已由 MVP 压测证明可撑 3000）+ 业务 worker 池弹性，而 TTS worker 池化=本次评估的重写级工程。

## 建议

- **不做** P1 重写（当前风险收益比不成立）。
- 若要追求千级：先确认真实业务模型（1000 台同时说话 vs 少量说话），若是后者，P0 已基本解决；若是前者，需要立项做 TTS provider 重写 + 多机，且必须有真实设备 + 多机环境验证。
- 本地压测 MVP（thin/heavy 对照）已证明架构方向正确，可作为立项依据。

## 产物

- `bench_decouple/p1_pool_probe.py` — 池化可行性量化脚本（只读，不改真实代码）
- 未改任何真实 provider 代码，未 commit，未部署。
