"""Intent provider 工厂（复果自有实现）。

根据配置选中的 Intent provider 名称，按约定子目录路径动态加载
``fuguoai_core.providers.intent.<class_name>/<class_name>.py`` 模块，并实例化其顶层
``IntentProvider`` 类，把剩余位置 / 关键字参数透传给构造器。模块文件不存在时抛
``ValueError`` 提示配置错误。
"""

import importlib
import threading

_CREATE_LOCK = threading.Lock()  # 并发首次 import 保护
import os
import sys

from fuguoai_config.logger import setup_logging
from fuguoai_core.providers.intent.base import IntentProviderBase

logger = setup_logging()


def create_instance(class_name, *args, **kwargs) -> IntentProviderBase:
    """工厂方法创建 Intent 实例。

    :param class_name: provider 模块名（亦作子目录名），如 ``nointent`` / ``intent_llm``。
    :param args / kwargs: 透传给目标 provider 构造器的参数。
    :raises ValueError: 当 ``fuguoai_core/providers/intent/<class_name>/<class_name>.py`` 不存在时。
    """
    module_path = os.path.join(
        "fuguoai_core", "providers", "intent", class_name, f"{class_name}.py"
    )
    if os.path.exists(module_path):
        lib_name = f"fuguoai_core.providers.intent.{class_name}.{class_name}"
        with _CREATE_LOCK:
            module = importlib.import_module(lib_name)
            cls = getattr(module, "IntentProvider", None)
            if cls is None:
                raise RuntimeError(f"Intent provider 未完整初始化: {lib_name}")
            return cls(*args, **kwargs)

    raise ValueError(f"不支持的intent类型: {class_name}，请检查该配置的type是否设置正确")
