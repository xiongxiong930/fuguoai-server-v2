"""只读诊断：量化 prompt 注入各段长度，以及 prompt 长度对首 token 的影响。"""
import asyncio
import statistics
import sys
import time

sys.path.insert(0, "/opt/fuguoai-server")

from fuguoai_core.utils import config_holder
from fuguoai_config.config_loader import load_config
from fuguoai_core.utils.dialogue import Dialogue, Message
from fuguoai_core.utils.family_rag import get_family_rag
from fuguoai_core.utils.persona import get_persona_store
from openai import OpenAI

cfg = asyncio.run(load_config())
config_holder.set_config(cfg)
did = "94a9901a8818"

with open("/opt/fuguoai-server/agent-base-prompt.txt", encoding="utf-8") as f:
    base = f.read()
for k, v in {
    "{{base_prompt}}": "你是复果造物工坊的小助手，陪孩子聊天、讲故事、记事情。",
    "{{language}}": "中文", "{{emojiList}}": "😀 🌟 🐱",
    "{{today_date}}": "2026-11-30", "{{today_weekday}}": "星期一",
    "{{lunar_date}}": "十月二十", "{{local_address}}": "北京",
    "{{weather_info}}": "晴，5到12度", "{{dynamic_context}}": "用户今天刚放学回家。",
}.items():
    base = base.replace(k, v)
print("agent-base-prompt chars:", len(base))

for name, fn in (
    ("persona", lambda: get_persona_store(cfg).render(did)),
    ("family_rag", lambda: get_family_rag(cfg).render(did, "你好")),
):
    t0 = time.monotonic()
    try:
        out = fn() or ""
        print(f"{name}: chars={len(out)} ms={(time.monotonic()-t0)*1000:.1f}")
    except Exception as e:
        print(f"{name}: ERR {type(e).__name__}: {str(e)[:120]}")

try:
    from fuguoai_core.utils.brand_kb import get_brand_kb
    t0 = time.monotonic()
    out = get_brand_kb(cfg).render_core() or ""
    print(f"brand_kb: chars={len(out)} ms={(time.monotonic()-t0)*1000:.1f}")
except Exception as e:
    print(f"brand_kb: ERR {type(e).__name__}: {str(e)[:120]}")

lc = cfg["LLM"]["OpenAILLM"]
client = OpenAI(api_key=lc["api_key"], base_url=lc["base_url"], timeout=25.0)
model = lc["model_name"]

for extra in (0, 800, 2400):
    memory = ("家庭记忆：用户喜欢恐龙和蓝色；妈妈叫小丽；爸爸在北京工作；"
              "家里有只叫团团的猫；每周六去公园。\n") * (extra // 55)
    full = base.replace("<memory>\n</memory>", f"<memory>\n{memory}</memory>")
    d = Dialogue()
    d.put(Message(role="system", content=full))
    d.put(Message(role="user", content="你好，讲个故事"))
    messages = d.get_llm_dialogue_with_memory(memory or None, None)
    sizes = []
    for _ in range(3):
        t0 = time.monotonic()
        first = None
        try:
            stream = client.chat.completions.create(
                model=model, messages=messages, max_tokens=32, stream=True)
            for chunk in stream:
                delta = getattr(chunk.choices[0], "delta", None) if chunk.choices else None
                if getattr(delta, "content", None):
                    first = time.monotonic() - t0
                    break
            stream.close()
        except Exception as e:
            print(f"  ERR {type(e).__name__}: {str(e)[:80]}")
        if first is not None:
            sizes.append(first)
        time.sleep(0.4)
    if sizes:
        print(f"memory~{extra} chars: prompt_chars="
              f"{sum(len(m['content'] or '') for m in messages)} "
              f"first_token median={statistics.median(sizes):.3f}s samples={sizes}")
