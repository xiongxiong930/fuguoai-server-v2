"""只读诊断：同一份真实 prompt 对比各 LLM 通道的首 token 延迟。

不切换服务端配置，只用 canary 已有 key 调真实 API。
stream=True 下取第一个非空 content chunk 的时间作为首 token 延迟。
"""
import asyncio
import sys
import time

sys.path.insert(0, "/opt/fuguoai-server")

from fuguoai_config.config_loader import load_config
from fuguoai_core.utils.dialogue import Dialogue, Message
from openai import OpenAI

cfg = asyncio.run(load_config())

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
full = full.replace("<memory>\n</memory>", f"<memory>\n{memory}</memory>")

d = Dialogue()
d.put(Message(role="system", content=full))
d.put(Message(role="user", content="你好，今天讲个故事吧"))
messages = d.get_llm_dialogue_with_memory(memory, None)

llm_cfg = cfg.get("LLM") or {}
targets = []
for name, c in llm_cfg.items():
    if not isinstance(c, dict):
        continue
    base = c.get("base_url") or c.get("url")
    if not base or not c.get("api_key") or not c.get("model_name"):
        continue
    targets.append((name, c, base))

print("targets:", [t[0] for t in targets])
for name, c, base in targets:
    client = OpenAI(api_key=c["api_key"], base_url=base, timeout=25.0)
    row = []
    for rnd in (1, 2):
        t0 = time.monotonic()
        first = None
        err = None
        try:
            stream = client.chat.completions.create(
                model=c["model_name"], messages=messages,
                max_tokens=64, stream=True,
            )
            for chunk in stream:
                delta = getattr(chunk.choices[0], "delta", None) if chunk.choices else None
                text = getattr(delta, "content", None) if delta else None
                if text:
                    first = time.monotonic() - t0
                    break
            stream.close()
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:90]}"
        row.append(f"r{rnd}={first:.3f}s" if first is not None else f"r{rnd}=ERR({err})")
        time.sleep(0.5)
    print(f"{name:22s} {c['model_name']:32s} " + "  ".join(row))
