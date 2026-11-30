# P0 会话懒初始化——实现与验证报告（2026-11-30）

## 做了什么

在 `fuguoai-server-v2` 真实后端代码上实现 P0 会话懒初始化（`lazy_init` 配置开关，**默认 false**）：

- 连接建立时不再立刻建全套 TTS/ASR/memory/intent/report 组件，只保留私有配置拉取（绑定判定必需）。
- 重组件推迟到首个"真实活动"消息到达时才建：
  - 文本类：`listen` / `start_listening` / `stop_listening` / `abort` / `abort_speaking` / `speak_request` / `wake_word_in_session` / `wake_word_detected` / `audio_playback_ref`
  - 二进制音频帧（真实说话强信号，在 vad/asr 判空丢弃之前 await 就绪）
  - 不触发：hello / iot / ping / pong / clock / auth / server / mcp / nfc / schedule 等握手与控制类
- 让"在线但不说话"的连接组件成本接近零。

## 改动文件

| 文件 | 改动 |
|---|---|
| `fuguoai_core/connection.py` | `__init__` 加开关/锁/future；新增 `_ensure_components_ready()`（幂等、并发只建一次、失败可重试、有界等待 15s）；`_background_initialize` 开关打开时跳过组件预建；`_route_message` 文本/二进制两处触发 |
| `config.yaml` | 新增顶层 `lazy_init: {enabled: false}` 段（真值由 data/.config.yaml 覆盖） |
| `tests/test_lazy_init.py` | 新增 19 项单测 |
| `bench_decouple/verify_lazy_init_local.py` | 本地模拟连接验证脚本 |

## 验证了什么（全部实测通过）

1. **单测 19/19**：开关默认关闭、关闭时立即返回不构建、控制消息不触发、真实活动触发、并发只构建一次、失败后重试。
2. **本地模拟连接 4/4**：
   - lazy 模式 hello 后 `tts=None, asr=None`（在线不说话零成本）
   - listen 消息触发构建出组件
   - 二进制音频帧触发生成（首帧不被静默丢弃）
   - 非 lazy 模式初始化即建组件（行为不变）
3. **回归测试全通过**：`test_shared_chat_executor` 4/4、`test_executor_isolation` 2/2、`test_conn_uid_dual_ws` 4/4 —— 未破坏共享 executor、executor 隔离、连接 UID 双 WS 等既有性质。
4. **语法/配置**：connection.py AST 解析通过；yaml 解析出 `lazy_init={enabled: False}`。
5. **diff 复核**：确认本次只动了懒初始化相关代码；config.yaml 其余改动是历史未提交的自进化 2.0 段，非本次误改。
6. **可观测性埋点**（补充完成）：新增 4 个 counter——`fuguoai_lazy_init_skipped_prebuild_total`（跳过预建）、`fuguoai_lazy_init_builds_total`（首次构建）、`fuguoai_lazy_init_ready_total`（构建就绪）、`fuguoai_lazy_init_build_errors_total`（构建失败/超时）。体检 API 通过 `METRICS.snapshot_counters()` 直接暴露，无需改体检代码。单测新增埋点断言，验证计数递增且可从 snapshot 读到（21/21 通过）。这样部署后能确认"跳过预建数 > 0 且构建数远小于连接数"，实证懒初始化生效。

## 边界与诚实说明

- **对高频对话场景收益有限**（上一轮已告知）：你的设备连上就高频说话，照样每条触发一次组件构建。P0 主要解决"大量在线但少数说话"的连接成本，让连接数不再与业务实例数绑定。真正把 100 路推向千级的是 P1（TTS/ASR/LLM provider 池化）。
- **首轮延迟**：开关打开后首轮对话多一次组件构建（约 0.3~0.5s），仅影响首次；后续轮次无感。
- **默认关闭**：开关 false 时行为与旧版完全一致，零回归风险。生产 159/canary 均未改动、未开启。
- **未 commit / 未部署**：所有改动在本地工作区，未 git commit，未 docker commit，未上 canary/159。
- **离线依赖**：本地测试环境补装了 portalocker、jinja2（仅测试依赖），未改 requirements。

## 下一步（待用户决策）

1. 是否把 lazy_init 部署到 canary 真跑一轮（开启开关，用真实设备验证 hello 不建组件、首轮对话延迟增量可接受）。
2. 是否进入 P1（provider 池化）——这才是从 100 路到千级的关键，但属于架构级改造，风险更高。
3. git commit 时机（当前 11-29/11-30 大批改动均未提交，含自进化 2.0、并发优化、多进程 IPC、本次懒初始化）。
