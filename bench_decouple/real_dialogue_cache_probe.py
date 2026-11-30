"""验证部署后的真实 Dialogue 代码路径：跨分钟仍命中前缀缓存。

用 agent-base-prompt.txt + Dialogue.get_llm_dialogue_with_memory 构造真实
messages，再把第二轮动态段时间手动推进一分钟（模拟分钟边界），调用真实 API
看 cached_tokens。只读，不改服务端配置。
"""
import asyncio
import re
import sys
import time

sys.path.insert(0, "/opt/fuguoai-server")

from fuguoai_config.config_loader import load_config
from fuguoai_core.utils.dialogue import Dialogue, Message
from openai import OpenAI

cfg = asyncio.run(load_config())


def find_llm_cfg(obj, path=""):
    found = []
    if isinstance(obj, dict):
        if "api_key" in obj and ("model_name" in obj or "base_url" in obj):
            found.append((path, obj))
        for k, v in obj.items():
            found.extend(find_llm_cfg(v, path + "." + k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found.extend(find_llm_cfg(v, path + f"[{i}]"))
    return found


candidates = find_llm_cfg(cfg)
deepseek = [(p, c) for p, c in candidates if "deepseek" in str(c.get("base_url", "")).lower()]
_, llm_cfg = deepseek[0] if deepseek else candidates[0]
client = OpenAI(api_key=llm_cfg.get("api_key"),
                base_url=llm_cfg.get("base_url") or llm_cfg.get("url"), timeout=30.0)
model = llm_cfg.get("model_name")

with open("/opt/fuguoai-server/agent-base-prompt.txt", encoding="utf-8") as f:
    full = f.read()
for k, v in {
    "{{base_prompt}}": "你是复果造物工坊的小助手，陪孩子聊天、讲故事、记事情。",
    "{{language}}": "中文",
    "{{emojiList}}": "😀 🌟 🐱",
    "{{today_date}}": "2026-11-30",
    "{{today_weekday}}": "星期一",
    "{{lunar_date}}": "十月二十",
    "{{local_address}}": "北京",
    "{{weather_info}}": "晴，5到12度",
    "{{dynamic_context}}": "用户今天刚放学回家。",
}.items():
    full = full.replace(k, v)

memory = ("家庭记忆：用户喜欢恐龙和蓝色；妈妈叫小丽；爸爸在北京工作；"
          "家里有只叫团团的猫；每周六去公园；不爱吃胡萝卜；喜欢拼乐高。\n") * 12

d = Dialogue()
d.put(Message(role="system", content=full))
d.put(Message(role="user", content="你好"))
msgs_a = d.get_llm_dialogue_with_memory(memory, None)

# 强制重渲染，再把动态段末尾的时间推进一分钟，模拟真实分钟边界
d._dyn_cache_key = None
msgs_b = d.get_llm_dialogue_with_memory(memory, None)
m = re.search(r"- Current time: (\d{2}:\d{2})", msgs_b[1]["content"])
if not m:
    print("NO_TIME_AT_TAIL:", msgs_b[1]["content"][-200:])
    sys.exit(1)
old_minute = m.group(1)
hh, mm = old_minute.split(":")
next_minute = f"{hh}:{(int(mm) + 1) % 60:02d}"
msgs_b[1]["content"] = msgs_b[1]["content"].replace(
    f"- Current time: {old_minute}", f"- Current time: {next_minute}")

ctx_end = msgs_a[1]["content"].index("</context>")
print("roles:", [x["role"] for x in msgs_a])
print("time_in_dynamic_prefix:", old_minute in msgs_a[1]["content"][:ctx_end])
print("minute_shift:", old_minute, "->", next_minute)

for label, msgs in (("round1", msgs_a), ("round2_next_minute", msgs_b)):
    t0 = time.monotonic()
    try:
        resp = client.chat.completions.create(
            model=model, messages=msgs, max_tokens=8, stream=False)
        u = resp.usage
        details = getattr(u, "prompt_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) if details else 0
        print(f"{label}: prompt={u.prompt_tokens} cached={cached} "
              f"hit={cached / u.prompt_tokens if u.prompt_tokens else 0:.3f} "
              f"latency={time.monotonic() - t0:.3f}s")
    except Exception as e:
        print(f"{label}: ERROR {type(e).__name__}: {str(e)[:200]}")
    time.sleep(1.0)
