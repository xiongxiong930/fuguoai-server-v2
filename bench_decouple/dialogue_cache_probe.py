"""只读诊断：用真实 agent-base-prompt 结构量化「时间位置」对缓存命中的影响。

变体 A = 现状：{{current_time}} 在动态 system 段开头（跨分钟变化破坏整段动态前缀）
变体 B = 候选：时间行移到动态 system 段末尾（静态+动态主体前缀均稳定）
只调用真实 DeepSeek API，不改服务端代码。
"""
import asyncio
import re
import sys
import time

sys.path.insert(0, "/opt/fuguoai-server")

from fuguoai_config.config_loader import load_config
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
    tpl = f.read()

replacements = {
    "{{base_prompt}}": "你是复果造物工坊的小助手，陪孩子聊天、讲故事、记事情。",
    "{{language}}": "中文",
    "{{emojiList}}": "😀 🌟 🐱",
    "{{today_date}}": "2026-11-30",
    "{{today_weekday}}": "星期一",
    "{{lunar_date}}": "十月二十",
    "{{local_address}}": "北京",
    "{{weather_info}}": "晴，5到12度",
    "{{dynamic_context}}": "用户今天刚放学回家。",
}
for k, v in replacements.items():
    tpl = tpl.replace(k, v)

memory = ("家庭记忆：用户喜欢恐龙和蓝色；妈妈叫小丽；爸爸在北京工作；"
          "家里有只叫团团的猫；每周六去公园；不爱吃胡萝卜；喜欢拼乐高。\n") * 12
tpl = tpl.replace("<memory>\n</memory>", f"<memory>\n{memory}</memory>")

idx = tpl.index("<context>")
static, dynamic = tpl[:idx], tpl[idx:]


def head_variant(minute):
    return dynamic.replace("{{current_time}}", minute)


def tail_variant(minute):
    d = re.sub(r"^\s*-\s*Current time:\s*\{\{current_time\}\}\s*$",
               "", dynamic, flags=re.M)
    return d.rstrip() + f"\n- Current time: {minute}\n"


for label, fn in (("A_head(current)", head_variant), ("B_tail(candidate)", tail_variant)):
    for i, minute in enumerate(("09:30", "09:31"), 1):
        messages = [
            {"role": "system", "content": static},
            {"role": "system", "content": fn(minute)},
            {"role": "user", "content": "你好"},
        ]
        t0 = time.monotonic()
        try:
            resp = client.chat.completions.create(
                model=model, messages=messages, max_tokens=8, stream=False)
            u = resp.usage
            details = getattr(u, "prompt_tokens_details", None)
            cached = getattr(details, "cached_tokens", 0) if details else 0
            print(f"{label} round{i} ({minute}): prompt={u.prompt_tokens} "
                  f"cached={cached} hit={cached / u.prompt_tokens if u.prompt_tokens else 0:.3f} "
                  f"latency={time.monotonic() - t0:.3f}s")
        except Exception as e:
            print(f"{label} round{i}: ERROR {type(e).__name__}: {str(e)[:200]}")
        time.sleep(1.0)
