"""群聊消息数据结构。"""

from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass
class Message:
    """一条群聊消息。

    Attributes:
        timestamp: Unix 时间戳（秒）。
        name: 发言人名字，人类用户用 host_name，LLM 用成员名。
        content: 消息正文。
    """

    timestamp: float
    name: str
    content: str

    @classmethod
    def now(cls, name: str, content: str) -> "Message":
        return cls(timestamp=time.time(), name=name, content=content)

    @property
    def clock(self) -> str:
        """HH:MM:SS 形式的本地时间，用于 /history 展示。"""
        return time.strftime("%H:%M:%S", time.localtime(self.timestamp))

    def to_payload(self) -> dict[str, str]:
        """转成喂给模型的精简结构。"""
        return {"name": self.name, "message": self.content}

    def __str__(self) -> str:
        return f"[{self.clock}] {self.name}: {self.content}"
