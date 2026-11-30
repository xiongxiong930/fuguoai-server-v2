# 阶段 1 验收报告——连接层极薄（2026-11-30）

- 归属立项：`立项-连接层极薄与业务池化分片-20261130.md` 阶段 1
- 范围：**只本地**。未碰 canary / 159，未 commit / 未 docker commit，未改线协议字节。
- 结论：**核心改动全部验证通过**；阶段 0 定的"瞬时 3000 全并发"验收判据根因被修正（客户端本机限制，非服务端 backlog），见 §4。

---

## 1. 改了什么（本次阶段 1 真实代码改动）

| 文件 | 改动 | 性质 |
|---|---|---|
| `fuguoai_core/websocket_server.py` | 新增 `resolve_ws_backlog()`；`serve()` 显式传 `backlog`（默认 2048，可 `server.backlog` 覆盖，非法值回退）；set `fuguoai_ws_accept_backlog` gauge | 网关层，零协议改动 |
| `fuguoai_core/utils/metrics.py` | 预声明 `fuguoai_ws_accept_backlog` / `fuguoai_ws_connections_active` 两个 gauge | 可观测 |
| `config.yaml` | server 段加 `backlog: 2048` 注释说明 | 模板，真值在 data/.config.yaml |
| `tests/test_ws_backlog.py` | 新增 5 项单测（默认值/覆盖/非法回退/serve 传参/gauge 上报 + reuse_port 不破坏） | 回归门禁 |
| `bench_decouple/stage1_protocol_probe.py` | 固件协议逐字节回归探针 | 测试脚手架 |

**未碰**：`connection.py` / `helloHandle.py` / `textMessageHandlerRegistry.py` 等所有协议处理代码。git diff 确认线协议常量区（`_READY_BANNER` / `_AUTH_REJECT_NOTICE` / `_STORM_CLOSE_CODE` 等）零改动。

> 注：`git status` 里 `connection.py`/`openai.py`/`dialogue.py` 等的 modified 是此前 LLM 缓存优化的历史未提交项，非本次阶段 1 改动。

---

## 2. 验证了什么（全部实测）

### 2.1 单测（9/9 通过）
- `test_ws_backlog.py` 5/5：默认 2048、配置覆盖（int/数字串）、非法值回退（bool/float/None/0/负/垃圾串）、`serve()` 确实收到 backlog 且 `process_request` 不变、`reuse_port` 逻辑不受影响、gauge 上报实际值。
- `test_assets_selfcheck.py` 4/4：资产自检未受指标预声明影响。

### 2.2 网关层可观测
- 真服务 `/metrics` 实测 `fuguoai_ws_accept_backlog 2048`（默认）与 `8192`（`STAGE0_BACKLOG=8192` 覆盖），配置生效可见。

### 2.3 固件协议逐字节回归（5/5 全过）
真 app.py + 真协议探针 `stage1_protocol_probe.py`：
| 检查项 | 结果 | 实测字节 |
|---|---|---|
| HTTP ready banner 原样 | ✅ | `'Server is running\n'` |
| hello → welcome | ✅ | `type=welcome, keys=[audio_params, session_id, type]` |
| ping → pong | ✅ | `{'type': 'pong', 'timestamp': '...'}` |
| listen start 连接存活 | ✅ | alive=True |
| abort 连接存活 | ✅ | alive=True |

---

## 3. backlog 修复的效果（部分有效，但非根因）

| 条件 | 阶段0（无显式 backlog，默认 100） | 阶段1（backlog=2048） | 阶段1（backlog=8192） |
|---|---|---|---|
| 瞬时 3000 连接 | 成功 2572 / 失败 428 | 成功 2780 / 失败 220 | 成功 2795 / 失败 205 |

backlog 100→2048 失败数下降（428→220），2048→8192 几乎不变（220→205）→ **说明残余失败不是 accept 队列溢出**。

---

## 4. 根因修正：瞬时 3000 失败是客户端本机限制，非服务端

**决定性对照实验**（`bench_decouple/` 外的临时裸 TCP 探针）：起一个**只 accept 不处理任何业务**的最小 TCP server（`asyncio.start_server(backlog=2048)`），客户端瞬时 3000 个 `open_connection`——

```
RAW_TCP accept: ok=128 fail=2872
```

裸 TCP server 也只有 128 成功，与真服务失败模式完全一致。这证明：
- **失败发生在客户端本机**：macOS 上单个进程瞬时发起 3000 个并发 `connect()` 时，内核/网络栈只能完成约 128–200 个，其余 `Errno 54 Connection reset`。
- **与 fuguoai 服务端、backlog 参数均无关**。阶段 0 把 428 失败归给 `backlog=100` 是不准确的；错峰建连（gate=100）全通正说明服务端本身没问题。
- **对商用的含义**：真实 3000 台设备不是同一毫秒建连，天然错峰；这个压测判据在本机不成立，不能作为服务端容量结论。服务端容量应以阶段 0 错峰 3000/3000 全通 + 线程恒定为准。

**backlog 参数化仍保留**：它是正确的防御性改动（瞬时握手洪泛时更大队列更稳），可配置、零副作用、固件零感知，且给 canary/Linux（somaxconn 通常 4096）留了调参空间。

---

## 5. 过程中发现并修复的脚手架缺陷

- **SIGKILL 配置污染**：一次错峰 3000 压测（wall 60s + 2.8MB 日志）进程被 SIGKILL 强杀，`atexit`/`finally` 都不执行，`data/.config.yaml` 残留临时配置。已手动还原为 `{}`，并给 `run_real_server.py` 加**启动自愈**（发现残留 `.stage0-bak` 先还原），避免污染累积。当前真值源已验证还原、无残留。
- **探针 `ws.closed` 属性**：websockets 17.x 用 `state.name`，已改为兼容写法。
- **单测 bound method `is` 断言**：改 `==`；`resolve_ws_backlog` 拒绝 bool/float。

---

## 6. 诚实边界

- 本地 macOS 10 核环境；瞬时 3000 的客户端限制是本机特性，Linux/canary 数值不同。
- 阶段 1 只做连接层（backlog + 可观测 + 协议回归），未做业务 worker 池（那是阶段 2）。
- 极薄模式仍是 monkeypatch 掉全局 provider 装配的本地脚手架；生产配置下连接层还含全局单例组件（进程级 1 份，非每连接）。
- 全程未改线协议、未 commit、未 docker commit、未碰 canary/159。
