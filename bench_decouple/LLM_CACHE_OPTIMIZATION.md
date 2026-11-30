# LLM 前缀缓存优化（2026-11-30）

## 背景

真实设备 `94a9901a8818` 端到端延迟中位 1474ms（门槛 800ms 的 1.84 倍）：
- ASR 中位 150ms
- **LLM 首 token 中位 901ms（61%）**
- TTS 合成首帧 429ms

此前「优化后 ~718ms」是分段推算，已被真实设备证伪。本轮针对最大头 LLM 做实证优化。

## 假设与实证

### 假设
`fuguoai_core/utils/dialogue.py::_render_dynamic_part()` 把当前分钟 `%H:%M` 写入
`<context>` 段开头的 `{{current_time}}`。DeepSeek 前缀缓存按 64-token 块工作，
分钟变化会让整段动态 system prompt 前缀失效。

### 实证 1：最小 API 探针（`bench_decouple/deepseek_cache_probe.py`，canary 真跑）

| 变体 | 第 2 轮 cached_tokens | 命中率 | 延迟变化 |
|---|---|---|---|
| 稳定前缀 | 1792/1957 | 91.6% | 681ms → 362ms |
| 时间放在 system 开头 | 0/1964 | 0% | 缓存完全失效 |
| 时间放在 system 尾部 | 1792/1964 | 91.2% | 仍命中 |

结论：**时间位置决定缓存死活**，不是「时间变化」本身。

### 实证 2：真实 prompt 结构（`bench_decouple/dialogue_cache_probe.py`）

用 `agent-base-prompt.txt` 真实模板 + `<context>` 静态/动态拆分：

| 变体 | 跨分钟 cached_tokens | 命中率 |
|---|---|---|
| A 现状（时间在动态段开头） | 1280/1976 | 64.8% |
| B 候选（时间移到动态段末尾） | 1792/1976 | **90.7%** |

多命中 512 token（8 个 64-token 缓存块）。

## 改动

1. `fuguoai_core/utils/dialogue.py::_render_dynamic_part()`
   - 从动态段前缀移除 `- Current time: {{current_time}}` 行；
   - 在动态段（含 `<memory>` 与 `<speakers_info>`）**末尾**统一追加真实时间；
   - memo 键仍含分钟，跨分钟正确重渲染，不丢时间语义。
2. `fuguoai_core/providers/llm/openai/openai.py`
   - 新增只读诊断 `_log_llm_cache_usage()`：把 `usage.prompt_tokens_details.cached_tokens`
     写进 `Token 消耗` 日志及 metrics：
     - `fuguoai_llm_cache_hit_ratio`（histogram）
     - `fuguoai_llm_cache_hit_rounds_total`（counter）
   - `response()` 与 `response_with_functions()` 两处 usage 日志均已接入。
3. `tests/test_dialogue_dyn_cache.py`
   - 测试契约从「与旧内联实现字节级一致」更新为「与时间放段尾的新契约一致」；
   - 新增 `test_time_relocated_to_tail_for_prefix_cache`，钉住 `<context>` 前缀内
     不得出现分钟串、时间位于动态段末尾。

## 验证

- 单测：`PYTHONPATH=$PWD python3 tests/test_dialogue_dyn_cache.py` → **5/5 PASS**。
- canary 部署：`dialogue.py` md5 对账、清 `__pycache__`、重启；
  8000/8002 = 200，10 分钟内 0 traceback。
- **真实 Dialogue 代码路径**（`bench_decouple/real_dialogue_cache_probe.py`，canary 真跑）：
  ```text
  roles: ['system', 'system', 'user']
  time_in_dynamic_prefix: False
  minute_shift: 09:49 -> 09:50
  round1:              prompt=1976 cached=1280 hit=0.648 latency=0.947s
  round2_next_minute:  prompt=1976 cached=1792 hit=0.907 latency=0.682s
  ```
  跨分钟命中 90.7%，延迟下降 265ms。

## 真实链路复核（2026-11-30 09:53，重要反证）

设备 `94a9901a8818` 在部署后产生 3 轮真实对话，埋点全部生效：

```text
Token 消耗：输入 3635，输出 35，共计 3670，缓存命中 2944   (81%)
Token 消耗：输入 3627，输出 107，共计 3734，缓存命中 3200  (88%)
Token 消耗：输入 3858，输出 67，共计 3925，缓存命中 3200   (83%)
fuguoai_llm_cache_hit_rounds_total 3
fuguoai_llm_cache_hit_ratio_sum 2.5216 / count 3  → 平均 84%
```

**但延迟没有改善，同口径对比：**

| 指标 | 修前 09:33–09:37（5 轮中位） | 修后 09:53（3 轮中位） |
|---|---|---|
| LLM 首 token | 0.901s | 1.026s |
| 首包延迟（首帧音频） | 1.345s | 1.587s |
| ASR 总处理耗时 | — | 0.135–0.154s |

结论修正：缓存命中在**成本**上收益明确（输入 token 计费减免 81–88%），但在**延迟**
上未能复现探针里的 265ms 收益。DeepSeek 首 token 耗时主要不在 prefill 缓存可省的
部分，而在未命中尾部 + 生成准备 / 网络。因此本改动应定位为**成本优化 + 可观测埋点**，
不能再当作延迟优化手段；探针收益只是特定样本下的现象，不可外推。

## 后续排查（同轮继续，09:56–10:05）

### 1. 本地构建耗时：记忆早有结论，本轮属重复排查
`LLM首token` 是**累积量**，包含本地阻塞 + API 首 token——这一点在
`.workbuddy/memory/2026-11-30.md:71` 当天已理清；真实设备 5 轮实测**本地阻塞只有
25ms，已很干净**（同文件 75 行）。`family_rag` 冷启动 294.8ms 也早在 38–42 行诊断
并用同步 `_warmup_embedding()` 修复（首轮 render 290ms→6.5ms）。

本轮又加了一遍分段埋点（`connection.py`，只读、已部署 canary、健康 200/0 traceback），
属于**未回源记忆的重复劳动**，不产生新结论。

### 2. 换 LLM 通道的捷径被证伪
`bench_decouple/llm_latency_probe.py` 用同一份真实 prompt 实测 canary 上 9 个 LLM 通道：

| 通道 | 结果 |
|---|---|
| AliLLM(qwen-flash) / DoubaoLLM / DeepSeekLLM / ChatGLMLLM / VolcesAiGateway | `UnicodeEncodeError`：key 是含中文的占位符，不可用 |
| LMStudioLLM | `APIConnectionError`：本地无服务 |
| OpenAILLM-Mem(deepseek-v4-flash) | 空响应 |
| **OpenAILLM(deepseek-chat，当前)** | **唯一可用，0.680s / 0.683s** |

结论：当前没有可直接切换的更快 LLM 通道。

### 3. prompt 长度不是瓶颈
`bench_decouple/prompt_length_probe.py`（canary 真跑）：

```text
agent-base-prompt chars: 5886
persona:     chars=54   ms=0.3
family_rag:  chars=0    ms=335.2   ← 冷启动首次调用
brand_kb:    chars=123  ms=0.4

memory~0    chars: prompt_chars=5883 first_token median=0.824s
memory~800  chars: prompt_chars=6542 first_token median=0.778s
memory~2400 chars: prompt_chars=7905 first_token median=0.636s
```

prompt 加长反而没变慢（样本 0.396–1.016s 噪声主导），**裁减注入内容不是有效手段**。
探针里 `family_rag` 冷调用 335ms 是**独立探针进程**的冷启动假象，不代表服务端进程
（服务端预热修复见 11-30 日志 38–42 行）；真实链路本地阻塞只有 25ms（日志 75 行），
不能再当成新可疑点。换模型与裁 prompt 两条路在 11-30 日志 45–56、77 行早有结论，
本轮重测属于重复。

## 边界 / 待办

- 延迟问题**已定论**（11-30 日志 75/77 行）：09:53 三轮复核端到端 1.47/1.32/1.62s，
  仍超标；大头在 LLM 服务商与 TTS 上游，本地代码压无可压，不再重复排查。
- 本轮真正的新增只有两项：①缓存命中可观测（真实 81–88%，成本收益明确）；
  ②时间占位符从动态段前缀移到段尾（缓存命中率提升，但对延迟无收益）。
- canary 改动在容器可写层，**未 docker commit、未 git commit**（守先别固）。
- 159 未动。
