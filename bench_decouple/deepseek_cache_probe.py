"""只读诊断：验证 DeepSeek 前缀缓存字段与分钟级时间变化对命中的影响。

不修改服务端任何代码/配置，只调用真实 API 并打印 usage.cached_tokens。
"""
import asyncio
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
path, llm_cfg = (deepseek[0] if deepseek else (candidates[0] if candidates else (None, None)))
if not llm_cfg:
    print("NO_LLM_CFG")
    sys.exit(1)

model = llm_cfg.get("model_name")
base_url = llm_cfg.get("base_url") or llm_cfg.get("url")
print("cfg_path:", path)
print("model:", model, "base_url:", base_url, "key_present:", bool(llm_cfg.get("api_key")))

client = OpenAI(api_key=llm_cfg.get("api_key"), base_url=base_url, timeout=30.0)

# 用足够长且与线上量级相近的稳定前缀（约 3k token）
stable = (
    "你是一个儿童陪伴硬件的对话助手，回答简短自然、口语化，不超过三句话。"
    "你会记得用户说过的事实，并在合适的时候提起。\n"
    + ("用户偏好与家庭记忆：喜欢恐龙、喜欢蓝色、妈妈叫小丽、爸爸在北京工作、"
       "家里有一只叫团团的猫、每周六去公园、不爱吃胡萝卜、喜欢拼乐高、"
       "最近在学骑自行车。\n") * 40
)

cases = [
    ("stable", stable, stable),
    # 模拟 dialogue.py: {{current_time}} 被替换成 HH:MM，位于 system prompt 内
    ("minute_changed",
     "当前时间：09:30。\n" + stable,
     "当前时间：09:31。\n" + stable),
    # 时间放在稳定前缀之后（尾部）
    ("minute_at_tail",
     stable + "\n当前时间：09:30。",
     stable + "\n当前时间：09:31。"),
]

for label, sys_a, sys_b in cases:
    for i, content in enumerate((sys_a, sys_b), 1):
        t0 = time.monotonic()
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": content},
                    {"role": "user", "content": "你好"},
                ],
                max_tokens=8,
                stream=False,
            )
            u = resp.usage
            details = getattr(u, "prompt_tokens_details", None)
            cached = getattr(details, "cached_tokens", 0) if details else 0
            print(f"{label} round{i}: prompt={u.prompt_tokens} cached={cached} "
                  f"hit={cached / u.prompt_tokens if u.prompt_tokens else 0:.3f} "
                  f"latency={time.monotonic() - t0:.3f}s")
        except Exception as e:
            print(f"{label} round{i}: ERROR {type(e).__name__}: {str(e)[:200]}")
        time.sleep(1.0)
