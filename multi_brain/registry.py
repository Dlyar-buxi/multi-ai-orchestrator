"""大脑注册表：从 data/brains.json 加载能力画像并实例化 Brain。

调度器只认这里的 brain_id。新增一个脑 = 在 brains.json 加一条 + （网页脑）确认
diedai config/adapters 里有对应站点，不用动调度代码。
"""
from __future__ import annotations

import json
import os

from .brains.base import Brain
from .brains.glm_cli import GLMBrain
from .brains.web_brain import WebBrain

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def load_capabilities() -> dict:
    with open(os.path.join(DATA, "brains.json"), encoding="utf-8") as f:
        return json.load(f)


def build_registry() -> dict[str, Brain]:
    caps = load_capabilities()
    registry: dict[str, Brain] = {}
    for brain_id, cfg in caps.items():
        if not cfg.get("enabled", True):
            continue
        kind = cfg.get("kind")
        if kind == "glm":
            registry[brain_id] = GLMBrain(brain_id, cfg)
        elif kind == "web":
            registry[brain_id] = WebBrain(brain_id, cfg["site"], cfg)
        # kind == "workbuddy" 是执行端不是脑，不进 registry 的脑集合
    return registry


def brain_ids_for_router() -> list[str]:
    """给 ChatGPT Task Router 的白名单：所有脑 + workbuddy（执行端）。"""
    caps = load_capabilities()
    ids = [bid for bid, cfg in caps.items() if cfg.get("enabled", True)]
    return ids
