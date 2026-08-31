"""数据模型与会话日志"""
import json
import os
import time
from dataclasses import dataclass, field, asdict


@dataclass
class Reply:
    agent: str                      # 站点名，如 deepseek
    prompt: str
    text: str = ""
    ok: bool = False
    error: str = ""
    elapsed: float = 0.0            # 耗时（秒）
    ts: float = field(default_factory=time.time)


@dataclass
class ReplyState:
    """回复结束判定的评分结果（chatgpt 2026-08-31「判定」咨询落地）。

    旧判据只有一条"文本连续 stability_ms 没变"，长文本生成中途思考停顿 >3s
    就会被提前截断。改成多信号加权评分：
      Layer1 文本稳定（权重随配置自适应）
      Layer2 Stop 按钮消失 / Send 按钮出现
      Layer3 存在足够长度的 assistant 文本
    总分 >= done 阈值 → 进入 grace + hash 二次校验，通过才真正结束。
    """
    confidence: float = 0.0
    reason: list = field(default_factory=list)   # 命中的判据说明，便于排查误判
    finished: bool = False

    def __str__(self) -> str:
        return f"ReplyState(conf={self.confidence:.2f}, finished={self.finished}, reason={','.join(self.reason)})"


class SessionLog:
    """把每次交互追加写入 jsonl，便于回溯（文件管理交给 Trae/Git）"""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def write(self, obj: dict):
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def write_reply(self, r: Reply):
        self.write({"kind": "reply", **asdict(r)})
