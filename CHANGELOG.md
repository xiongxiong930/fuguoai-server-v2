# 复果 AI 后端 CHANGELOG（自研 / self-evolved）

> 本项目为**独立演进**代码库，采用复果自有版本体系与发版节奏。
> 本仓为 2026-10 重建的干净历史仓（此前沿革归并为初始提交）；更早的逐 commit
> 历史随旧仓封存，里程碑以本文件为准。版本号唯一事实源：`fuguoai_config/logger.py`
> 的 `SERVER_VERSION`，与 `git tag`（`v1.2.0` 起）对应。

## v1.3.6 — OTA 租户级灰度与 2.6.2 发布（2026-12-19）

- `fuguoai_core/api/ota_handler.py`：新增 `ota.gray_tenants` 租户级灰度名单。与
  `gray_devices` 为「或」关系——设备 ID 命中设备名单、或其租户命中租户名单即放行
  OTA；两个名单都空时仍全放行（零行为变化）。租户解析复用既有 `resolve_tenant_id`
  （动态映射优先，绑定时自动写入 device→tenant），因此甲方小程序绑定的设备自动
  纳入租户灰度，无需逐台登记 device_id。
- `tests/test_ota_tenant_gray.py`：新增 7 个用例（租户命中/未命中/未映射拒绝/两名单
  或关系/双空全放行），专项 30 passed；全量回归对比基线无新增失败。
- 运维发布：生产上传 `data/bin/wha103_2.6.2.bin`（SHA256
  `6b1bf272b8ad89439add9a15995c3994487af7c058aa06550dc88045e76a4e2f`），删除
  2.4.1/2.4.3；生产 `ota.gray_tenants=[hepingli]`。c330 从 2.2.6 直升 2.6.2，
  下载/重启/握手 `fw_version=2.6.2`/对话全链路实测闭环。

## v1.3.5 — OTA 租户映射兼容修复（2026-12-18）

- `fuguoai_core/api/ota_handler.py`：归一化查租户时若 `resolve_tenant_id()` 返回
  `default`（表示归一化 key 未命中），再回落原始 device id 查一次静态映射，
  兼容历史 `device_tenant_map` 使用原始大写/带冒号 key 的配置；回归测试全绿。

## v1.3.4 — OTA 设备 ID 归一化修复（2026-12-18）

- `fuguoai_core/api/ota_handler.py`：OTA 的租户解析、灰度判定、响应缓存键统一走
  `normalize_device_id()`。修复固件以小写带冒号 MAC（`f8:5b:...`）请求 OTA 时，
  灰度名单以大写无冒号登记而不命中，设备拿到空 URL 不升级的问题；同一物理设备
  的 MAC 大小写/冒号形态现在收敛到同一 key。
- `[ota-check]` 日志同时打印原始与归一化 device id，便于定位形态差异。
- `tests/test_ota_tenant_gray.py`：新增两种带冒号 MAC 的归一化回归用例。

## v1.3.3 — OTA 请求可观测与测试设备灰度（2026-12-18）

- `fuguoai_core/api/ota_handler.py`：新增 `[ota-check]` 与 `[ota-download]` 只读日志，
  记录 device/model/version/tenant/gray/chosen/url 及下载文件与远端地址；用于定位
  旧固件是否真的请求到 OTA、是否被灰度挡住、是否开始下载。
- 生产与 canary 的 `ota.gray_devices` 仅放测试设备 `f85b1b50d960` 的大小写与
  带冒号 MAC 三种写法；其余设备返回空 URL，避免 2.4.1 被现场全量触发。

## v1.3.2 — OTA 探测地址公网化与 2.4.1 发布（2026-12-17）

- `fuguoai_core/api/ota_handler.py`：`GET /fuguoai/ota/` 的 `ota` 字段改用
  `_firmware_download_base()`，与 POST 下发的固件 URL 同源；修复对外探测返回
  容器内网 `172.17.0.x:8002` 导致工厂误用。POST 选包逻辑不变。
- 运维发布：生产与 canary 均上传 `data/bin/wha103_2.4.1.bin`（SHA256
  `47992a20b06a5e9bab9ce78396068f4e9c281a97fb3f4553103fe13acbfd2dff`）。
  实测 `device-version=2.3.9` 返回 2.4.1 下载地址，公网下载校验一致；
  `device-version=2.4.1` 返回无更新，符合严格版本递增语义。

## v1.3.1 — OTA 租户灰度与知识库命中质量修复（2026-12-16）

> 以下为 12-16 累积，均为向后兼容改动；全量测试与 HEAD 基线同为
> 26 failed / 13 errors（本机无服务端到端用例 + 历史红项），本批改动未新增回归。

### OTA：下载端口修复 + 租户选包 + 灰度白名单
- `fuguoai_core/api/ota_handler.py`：新增 `_firmware_download_base()`，显式 `ota.download_base`
  优先，未配置时用 `server.http_port`（8002）拼下载 URL，修复借 `vision_explain`（8000）
  造成设备下载 404/超时的端口错配。
- OTA 响应新增租户/灰度上下文：设备经 `resolve_tenant_id()` 解析租户，优先选
  `data/bin/{tenant}/` 专属固件，未命中回落根目录通用包；`ota.gray_devices` 为空时全放行
  （零行为变化），非空时仅命中设备拿到固件。响应缓存键纳入 tenant/gray，灰度切换即时生效。
- `fuguoai_core/http_server.py` + `handle_download()`：下载路由支持 `{tenant}/{filename}.bin`
  子路径；租户名白名单校验 + 路径逐段校验 + realpath 前缀校验，防 `../` 穿越。
- `tests/test_ota_tenant_gray.py`：新增 19 项回归（端口/显式基址/模板占位/租户名防穿越/
  版本排序/租户优先与根目录兜底/灰度未命中/映射 default），并接入 pytest 全量集。

### BrandKB：命中质量与热更新闭环
- `config.yaml` + `tests/test_config_effectiveness_gate.py`：检索阈值从 `0.0/0.0`
  改为 `min_score=0.5`、`rel_gap=0.15`，堵住“你好啊也强塞 top3 噪声”导致答非所问。
- `fuguoai_core/utils/brand_kb.py`：单例新增 embedding 配置指纹；指纹变化即重建实例
  并关闭旧 executor，修复“首建 local、数据向量 local-st → retrieve 全跳过”的半热更事故。
- `fuguoai_core/api/brand_kb_routes.py`：新增只读
  `GET /api/v1/admin/brand-kb/runtime?query=&tenant_id=`，回当前实例 enabled/embedding/
  阈值与真实命中，堵住“HTTP 自检命中但对话没注入”的盲区。
- `fuguoai_core/connection.py`：BrandKB 初始化失败改为显式 warning；新增只读
  `[brand-inject] tid/chars/enabled/emb` 诊断日志，区分常驻 core 与长尾真命中。
- `tests/test_brand_kb_tenant.py`：新增单例 embedding 变化重建、阈值热刷不重建的回归。

### 测试工程修复
- `tests/test_agent_config_ownership.py`：缺 JWT secret 时用 `pytest.skip()` 标准跳过，
  不再在收集阶段 `sys.exit(0)` 打断整套 pytest。
- `tests/test_networked_reminder_mirror.py`：`store.list()` 按 `next_fire_at` 排序，
  rid 断言改为“本次 rid 在列表中”，消除同设备存量提醒导致的顺序相关假红。

> 以下为 12-16 累积（commit `930019c`），均为默认关/纯观测或已真机验证的向后兼容改动。

### TTS 断句首包/段间折中（真机验证）
- `fuguoai_core/providers/tts/base.py`：新增 `first_sentence_min_chars` 首句强边界字数门槛（默认 1＝零行为变化；生产配置 10 生效）。短首句不再单独先播造成段间静默，同时保留快首包。真机 d960 连续 7 轮：稳态首包 1.124s → 0.874s（−22.2%），段间无 2.4–2.8s 静默。
- `fuguoai_core/utils/tts.py`：`_GLOBAL_TTS_TUNING` 注入该 key，确保顶层配置真正落到 provider 实例（历史坑：顶层调参只写在 config.yaml 而实例只读子段，从未生效）。
- `tests/test_tts_segment.py` 扩至 28 用例（新增 2 例锁门槛开关）、`tests/test_config_effectiveness_gate.py` 验配置落实例。

### 默认关的自进化 / 可观测模块（零行为变化）
- `fuguoai_core/utils/memory_control.py`：自然语言记忆控制意图识别（MemCtrl 对标，skip/withhold/forget 三态），默认关、纯规则零 token、后台线程、**只识别不执行**；挂 `implicit_feedback.py`。
- `fuguoai_core/utils/false_premise_guard.py`：假前提拒答防御层，默认关、system prompt 追加、幂等、零额外 LLM 调用；挂 `connection.py:change_system_prompt` 收敛点。
- `fuguoai_core/websocket_server.py`：WS 鉴权拒绝 metric `fuguoai_ws_auth_rejected_total{reason=...}`，固定枚举 label 不含 device_id，不放宽任何鉴权规则。
- `config.yaml`：`memory_control` / `false_premise_guard` 两开关均默认 `false`。
- 回归：新增 4 组测试，全套 39 passed；语法编译 OK。

## v1.3.0 — 高并发解耦分片 + 音色自然化 + 配置热切 + 自进化能力（2026-11-30）

> 进位 `1.2.0` → `1.3.0`（MINOR：新增大量运行时能力）。归并 v1.2.0 之后累积的
> 17 个 commit，均为实测验证后经用户授权进版本。以下为此前 Unreleased 段
> （随干净历史仓收口，审计/文档/测试域，无运行时行为变更）：

### 脱 MIT 证据链收口（2026-10-29 ~ 11-01）
- 122 个上游同名文件全量判据映射（C/R/F/N/X），零未定性残留；结果见
  `docs/similarity-audit.md` 与 `UPSTREAM_DECOUPLING.md`。
- 行为门扩至 **60 门全绿（aggregate PASS=1272, FAIL=0）**，新增：
  `audit/get_time_gate.py`（21 断言）、`audit/sendAudioHandle_gate.py`（23 断言，
  含 MQTT 16 字节头完整包字节级交叉认证）。
- `fuguoai_plugins/functions/get_time.py` clean-room 重写：唯一相似度 ≥0.40 的
  漏网件（LOGIC 0.417 → 0.327），schema 契约与响应文本逐字节不变。

### v3.0 线协议与方法论文档
- 新增 `docs/V3.0_DEVICE_LINE_PROTOCOL.md`（线协议契约）与 clean-room 方法论底稿
  `docs/clean-room-methodology.md`。

### 修复
- `UnifiedToolHandler`：补 `finish_init` 属性与 `current_support_functions` 方法，
  消除每次会话初始化时的 ERROR 日志（非致命，此前待查项）。

### 依赖
- 移除 `aioconsole`（GPL-3.0-or-later）：`app.py._drain_stdin` 改用标准库等价实现
  （executor 包 `sys.stdin.readline`，EOF 长眠等待），GPL 组件不再进入生产镜像；
  行为等价（消费 stdin 回车防堆积），60 行为门复跑全绿。

### 高并发解耦与分片（阶段 0/1/3）
- 阶段 0：真链路连接容量基线；阶段 1：`websockets.serve` backlog=2048 + 网关 gauge +
  固件协议逐字节回归；阶段 2（P1 池化）经回源证伪后跳过。
- 阶段 3：`device_bus` 抽象（file/redis/noop）+ 跨进程消息总线 + Redis Streams 跨机后端
  （归属 SET+EX、Lua 原子 unpublish、消费组 XREADGROUP+XACK、XAUTOCLAIM 兜底）+ 归属 TTL 续期。
- 并发加固：uvloop、工厂并发 import 锁、日志锁降噪、P0 懒初始化（hello 不建组件，首次真实活动才建）。

### 音色自然化与配置热切
- 默认音色从 1005（精品/标准音色，机械感强）改为 `402001` 云小团（超自然大模型 2.0，
  温柔甜美女声，官方支持 24k）；采样率白名单扩至 4xxxxx-6xxxxx，超自然 2.0 原生 24k。
- 兜底 TTS 继承设备数字 VoiceType，Edge 字符串音色回落全局默认，不再固定跳音色。
- 配置热切：小程序改音色/语速/音量后 API 触发在线连接 `request_config_reload()`，
  同 provider 原地更新实例属性（不重建、不打断播放），下一轮生效，免断线重连；
  provider 切换诚实返回需重连。设备配置 API 返回 `applied/saved/hot_reload/reconnect_required` 诚实语义。

### 自进化能力
- 可核查记忆层（provenance/confidence/source_query）+ 擦除审计（append-only JSONL）。
- 三方向：可信执行环（approve→execute→verify→rollback）、元进化、记忆重构与遗忘。
- 自进化 2.0 四方向：安全护栏、事后效果回验、回归门禁、能力侵蚀监控 + 受保护记忆。
- 隐式反馈 + 隐式 veto、家庭矛盾检测/自动消解 + HTTP 管理 API、全局经验聚合。

### 稳定性与运维
- 声纹额度耗尽 TTL 熔断（默认 3600s，避免每轮刷失败 API）。
- AppleDouble（`._*`）路由自动发现过滤，消除双点模块名导入噪声。
- 新增 17+ 单测/集成测试与阶段性报告文档（bench_decouple/）。

## v1.2.0 — 日程同步 id 命名空间修订 + once 清理闭环 + admin/cards（2026-10-18）

> 进位 `1.1.0` → `1.2.0`。归并 159 已部署、经用户授权进版本的改动（守"先别固"，实测验证后进位）。
> 专题设计文档：`docs/SCHEDULE_SYNC_ID_NAMESPACE_20261018.md`。
>
> **范围说明**：本版本仅含后端自有域改动（日程镜像 B 方案 + admin/cards 4 端点）。并行线
> （cosyvoice / router / helloHandle / intercom_call_store / INTERCOM_ADVICE）未纳入，保持独立演进。

### 根因：cJSON `valueint` 溢出钳位（8818 实测三次覆盖）
- 固件 `JsonToTask` 用 cJSON 读 `it->valueint`（int），>INT_MAX 的数被钳成 **2147483647**
- 旧约定云端 id 从 `0x80000000`（2147483648）起递增 ⇒ 设备侧所有云端 id 全变同一个值 ⇒ 设备表**只有一个云端任务槽位**，后到者 LWW 覆盖先到者（早餐→喝水10:30→喝水10:50 三次覆盖，屏上永远只剩 1 条云端日程；用户反馈"以前 4 条现在 2 条"即此）

### 新约定：云端 id 从 INT_MAX 递减分配
- `schedule_mirror_store`：`CLOUD_ID_MAX=0x7FFFFFFF` 起递减（下限 `CLOUD_ID_FLOOR=1e9`，耗尽抛 `ValueError`）；≤INT_MAX 不被钳位，多云端任务可共存
- 与本地 id 不碰撞：固件 `AddTask` 对无高位 bit 的 id 推进 `next_id_`，首个 INT_MAX 落位后本地 id 往上、云端 id 往下**永不相交**
- 命名空间判定改认显式 `source` 字段（"cloud"/1）；`CLOUD_ID_HIGH_BIT` 降级为仅识别迁移前 legacy 存量

### once 清理闭环（用户实测"过时间了也没清除"）
- create 工具把 rid 写入镜像条目；`fire_one` 播报成功后 once 类型按 rid 删镜像 + 经 `schedule_push` deletes 下行（daily/weekly 不清理；best-effort 异常不影响主流程）
- cancel 路径 rid 精确删除优先，内容匹配仅作 legacy 无 rid 存量兜底（同内容多条提醒不误删）

### pull 回灌带 stale deletes（新机制）
- `schedule_device_tables.json` 原样存设备 M1 全表；pull 时「设备表 cloud ids − mirror cloud ids」= 应删 id，补删 fired/cancel/迁移残留（旧 pull 永远 `deletes=[]`）

### 存量迁移（tools/migrate_schedule_mirror_ids_20261018.py）
- 备份 → cloud 条目按 `modified_utc` 降序重映射到 `INT_MAX-100` 起递减区间 + bump `modified_utc` + 删已过期 once + 补 `source` 字段；干跑/apply 两段式

### 测试
- `test_schedule_mirror_store.py`（25 例）：递减分配/下限耗尽/source 判定/id 区间兜底/by_rid 删除/设备表/stale deletes/legacy 兜底
- `test_schedule_downlink.py`（21 例）：pull stale deletes 差集 / M1 设备表缓存 / **source 透传防回归**（屏显剥离尝试的回退护栏）
- `test_networked_reminder_mirror.py`（19 例）：rid 闭环（create 写 rid / cancel rid 精确删 / 同内容不误删 / legacy 兜底）
- `test_networked_reminder_fired_cleanup.py`（新增 5 例）：once 触发清镜像 + deletes 下行 / daily 不清理 / 无 rid 不 push / 异常不阻断 / 缺失条目 no-op

### 屏显 [云·通]：后端不可修，待固件决策（回退记录）
- 用户两次反馈语音设的提醒屏显 `[云·通]`。曾尝试下行剥离 source 让设备显示 [本·通]，**实测不可行且有害已回退**：① 固件对 schedule_push 到达任务统一标 kCloud（8818 实证无线 source 仍存 source=1）；② `HandleSchedulePush` deletes 只删 kCloud/高位 id 任务（device_control.cc:1626），新 id 无高位 bit，设备存 kLocal 后 fired once 删除被静默跳过 ⇒ 清理闭环失效。
- 结论：屏显由固件 `ScheduleRowPrefix` 单方决定，source 字段被屏显与 deletes 共用、语义冲突，后端无法两全。选项（去掉云/本前缀 / 统一 [本·通] / 维持现状）待用户拍板，涉固件烧录 + 跨团队协同，后端不擅动。详见设计文档 §8。

### admin/cards 管理后台 4 端点（2026-10-18，第 12–13 轮）
- 新增 `fuguoai_core/api/admin_cards_routes.py`，由 `registry.apply_routes` 自动挂载（扫 `core/api/*_routes.py`）。
- 端点：`GET /api/v1/admin/cards`（列表，MOCK 沉底、屏蔽 `card_uid` 仅用 serial 寻址）、`POST /api/v1/admin/cards/release`（admin 强制释放，跳过 `must_wipe` 闸门）、`GET /api/v1/admin/cards/{serial}`（详情）、`POST /api/v1/admin/cards/{serial}/transfer`（转让）。
- `card_registry.py` 配套：`list_all()`（MOCK 沉底、不下发 `card_uid`）、`admin_release(card_uid)`（admin 强制释放）。
- **前端契约**：时间字段统一 `YYYY-MM-DD`（`strftime("%Y-%m-%d")`，北京时间），修复 43 管理后台 `iso.split is not a function` 崩溃与 `NaN-aN-aN` 显示。
- 防克隆：列表/详情响应体不暴露 `card_uid`，仅以 serial 寻址。

## v1.1.0 — 角色契约 / 音色 / 记忆分层 / 文旅 KB（2026-10-18）

> 版本进位 `1.0.1` → `1.1.0`。归并 `v1.0.1`（`c04dc18`）之后 phase5 上的 **39 个 commit**（38 个非 merge）。
> 全部为向后兼容的新功能与修复，无 WS 协议 / DB schema breaking ⇒ 按语义化版本规则进 **MINOR**。
>
> ⚠️ **未含**以下「已部署 159 但尚未 commit」的改动（不计入本版本，待各自 commit 后再进位）：
> `family_rag.py` 相关度闸门（min_score/rel_gap）、`networked_reminder_routes.py` 8818 提醒加固。

### 角色 / NFC 契约域（最大块）
- **角色分层与卡注册表**（P1~P3）：`tier` 字段 + `card_registry`（card_uid 白名单）+ 领卡/碰卡守位；无卡短期记忆 / 持卡长期记忆真正生效；拥有感四件套（我的卡/履历/一键清空/转让/收藏）
- **owned 角色可见性改造**：未持卡从「直接隐藏」改为「可见但锁定」（`locked:True` + 脱敏 system_prompt），`/characters` 目录、activate、messages 三处闸门一致
- **card_uid 归一化**：修同一张物理卡因大小写/分隔符被判成 `unknown_card`
- **NFC 双交互面**：app 面 HTTP `/nfc/tap`、`/nfc/claim` + 设备面 WS `nfc_tap`/`nfc_claim` 文本帧（模型 b，同源复用 `_process_nfc_tap/_process_nfc_claim`），device 面注入角色 system_prompt
- **契约落地**：2.2（activate 附 `transition_line` + tts 参数、返回 `ritual_type` first/wake）、2.4（`/character-binding` 建/换绑）、字段映射线 0（voice_type/background 别名 + 附录 A 三字段）
- **character-binding 权限收紧**：封三洞（owned-tier 闸门 / 会话劫持 / 伪造 serial）
- **locked 角色目录白名单构造**：堵死人格/调校字段泄露
- **角色对话流式链路修复**：多轮历史进 dialogue + 同步 LLM 流下沉，不卡事件循环
- **后端 product 隔离**：活字匣 / 天使心角色按 `product` 分轨，互不串

### TTS 音色与参数域
- 小程序 `/tts` 网关按角色声线透传，修复 5 角色全同声
- 设备面 TTS 按角色音色合成（per-voice 腾讯实例闭环）；`voice_type` 进白名单 + activate/message 出口生效
- `speed` 链路打通：腾讯 Speed 小数归一化 + 端点 per-call 透传
- 腾讯流式 TTS 补 16k→`conn.sample_rate` 重采样，修复设备端 1.5× 快放
- 提醒 TTS 主后端失败自动兜底腾讯，修复 Edge 403 时定时器静音

### 记忆 / 人格域
- 对话历史按 `(uid, character_id)` 分桶 + 落盘持久化（P0）
- 记忆闭环删除端点 + 性格偏移层（persona-offset）
- `preferences` 的 `character_overrides` 改为按 character_id 合并 + 字段白名单
- CharacterProfile 展示字段扩展（backstory/awaken_quote/led_config/awaken_sound）+ to_dict 序列化
- 修复灯效/音效覆盖回读 405 根因

### 认证域
- 微信密钥改由 config（`miniprogram.secret`）优先于 env
- 新增 dev 模式免微信演示登录端点

### 文旅 KB
- 补仙桃（14 条）/ 天门（10 条）两座零覆盖城市，湖北 KB 302 → 326 条

### 测试
- 补 NFC 卡登记、记忆分层、NFC WS 路由、JWT 鉴权、activate/messages/session、卡片生命周期与角色可见性闸门等自进化测试（累计 158 例全绿基线）

## v1.0.1 — PyJWT 安全升级（2026-10-04）
- 依赖安全 PATCH：PyJWT `2.13.0` → `2.15.1`，消除 13 个已知漏洞（1 CRITICAL + 5 HIGH + 7 MODERATE；2026 年新发，OSV.dev 直查）
- 触发：月度依赖审计（RELEASE.md §2 CVE 24h PATCH 机制）；2.13.0 自身漏洞为 2026-10-01 审计新发现，前次 8-31 审计时尚未存在
- 向后兼容：仅 JWT 签发/校验内部修复，无 API 破坏；升级目标 `2.15.1` = PyPI latest 且 0 漏洞
- 同步：`SERVER_VERSION` `1.0.0` → `1.0.1`
- 范围护栏：本次仅动 PyJWT，未混入 `openai 3.x` / `mcp 2.x` 等破坏性主版本升级（留作独立迁移任务）

## v1.0.0 — 首个正式 release（2026-08-11）
- 版本进位：`SERVER_VERSION` `0.9.5` → `1.0.0`，复果自有语义化版本正式启用（tag `v1.0.0`）
- 项目身份独立化：新增 `README.md` 树立复果AI 后端独立项目身份；`UPSTREAM_DECOUPLING.md` 中性化上游残留清理清单
- 相似度度量基线退休上游：锚定本仓 fork 起点（`8f051a8`）自进化度，缺失时自动从 git 重建快照（`tools/similarity_report.py`）
- 上游 provenance 注释软化（`llm/base.py`、`mcp_executor.py`，仅注释改动，行为零变化）
- 仅保留 `THIRD_PARTY_LICENSES.md` 的 Apache-2.0 合规归属声明

## 基础设施与演进策略
- 清理早期基线命名残留（Dockerfile 基础镜像换基 `fuguoai-server-base`、删除外部 config 注释）
- **2026-07-27 确立独立演进与自有 release/依赖审计机制**

## 实时全双工对话（realtime 系列）
- barge-in 门限/残差/AEC 系列优化（P0 ~ P0.6：残差平滑、绝对门限 650→400、播放尾音守卫）
- 全双工识别修复、abort 卡死根治（AEC 残差驱动真打断，忽略设备 legacy abort）
- AEC 回退至服务端时钟对齐（固件同源 ts 导致时基不匹配）
- TTS 兜底音色锁定、主后端失败兜底 TencentTTS、EdgeTTS 连接保活与瞬态重试
- 首包延迟三段埋点（LLM 首 token / TTS 首段合成）

## 对讲 Intercom
- M1：1:1 opus 透传中继（会话映射、忙线、断连 grace、loopback 自环）
- B 系列：呼叫编排层 + pending 补偿 + events 事件（契约 v1.6.0 / v1.8r1）
- B-5：小程序真人语音对讲（模式 B，契约 v1.9）
- relay 对 `role=phone` 做 opus<->PCM 双向转码，并支持 AAC(ADTS) 实时转码（PyAV 持久 codec）
- phone 边界音频编码双模可协商（默认 PCM，兼容旧小程序）

## 设备 / 用户 / 微信生态
- 手机号一键登录 `phone_code`（getPhoneNumber → 绑手机），users 表加 phone 列
- 设备管理 admin API、设备绑定库、预设人格模板（M15）、agent-config 落库
- 设备日程镜像上行、提醒 store（device_reminders 表）、离线 409 守卫
- 记忆文件损坏自愈、设备 ID 大小写归一化、闭嘴/停止说话意图识别

## 质量与可观测
- 对讲 relay 双向字节计数、到达帧/注册态/帧头诊断、重连生命周期日志
- 生产 WARNING 级吞 INFO 诊断日志修复（独立 INFO handler）
- PCM 落盘抓波形工具（flag 触发，联调判定削波/噪声）

## 运维自转机制（2026-07-27 新增）
- `tools/dep_audit.py`：依赖审计脚本（查 PyPI latest + 可选 pip-audit CVE），保障依赖安全
- `RELEASE.md`：复果自有版本体系（语义化 `vX.Y.Z`，从 1.0.0 起）+ release checklist + 月度审计节奏
- 月度 recurring 自动化提醒执行依赖审计（独立演进自转保障）
