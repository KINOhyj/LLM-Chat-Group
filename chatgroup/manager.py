"""群聊调度引擎。

调度模型（成员各自判断 + 自发发言）：

  1. Host 发一条消息 → 进入第 1 轮
  2. 每一轮里，所有成员拿到同一份历史快照，并发判断要不要说话
  3. 说话的人产生的消息，成为下一轮的输入
  4. 某一轮没有任何人说话 → 这一波聊完了，把话头还给 Host
  5. 连续轮数超过 max_rounds 也会强制停下，防止两个模型互相捧哏停不下来

自发发言（auto chat）：

  群聊安静 idle_interval 秒之后，引擎会主动给成员一次机会，让它们自己找话题，
  不需要 Host 开口。因为这会烧 token，所以配了三道刹车：

  - 每一波最多连聊 max_rounds 轮
  - 一次安静期内最多触发 idle_max_rounds 波，用完就休眠，直到 Host 再说话
  - 如果某一波没人接话，下次等待时间 × idle_backoff 逐级退避（上限 idle_max_interval），
    话题自然冷却下来，而不是一直空转

  成员那边还有一条硬规则兜底：历史里最后一条如果是自己说的，就不许再说话。
"""

from __future__ import annotations

import asyncio
import time
from typing import Callable, Sequence

from .message import Message
from .member import ChatMember

# 传给成员的场景说明
SITUATION_HOST = "人类用户刚发了新消息，大家正在讨论。"
SITUATION_IDLE = (
    "群聊已经安静了一阵，没有人说话。你可以主动起个话题，"
    "也可以接着刚才的话题说；真的没什么想说的就弃权。"
)
SITUATION_MANUAL = "人类用户示意大家自由发言，你可以主动起个话题，也可以接着刚才的话题说。"


class ChatManager:
    """群聊调度引擎。"""

    def __init__(
        self,
        members: Sequence[ChatMember],
        *,
        host_name: str = "Host",
        max_rounds: int = 3,
        max_history: int = 60,
        reply_timeout: float = 90.0,
        printer: object | None = None,
        on_state_change: Callable[[], None] | None = None,
        auto_chat: bool = True,
        idle_interval: float = 20.0,
        idle_max_rounds: int = 2,
        idle_backoff: float = 2.0,
        idle_max_interval: float = 300.0,
    ) -> None:
        self.members = list(members)
        self.host_name = host_name
        self.max_rounds = max(1, max_rounds)
        self.max_history = max(2, max_history)
        self.reply_timeout = reply_timeout
        self.printer = printer
        self.on_state_change = on_state_change or (lambda: None)

        # 自发发言
        self.auto_chat = auto_chat
        self.idle_interval = max(1.0, idle_interval)
        self.idle_max_rounds = max(0, idle_max_rounds)
        self.idle_backoff = max(1.0, idle_backoff)
        self.idle_max_interval = max(self.idle_interval, idle_max_interval)
        self.idle_used = 0
        self.idle_delay = self.idle_interval
        self._idle_deadline: float | None = None

        self.messages: list[Message] = []
        self.pending: set[str] = set()
        self.busy = False
        self.round_count = 0
        self.config_source: str = ""

        self._append_lock = asyncio.Lock()
        self._round_lock = asyncio.Lock()

    # -- 历史 -------------------------------------------------------------- #

    def recent(self, limit: int = 10) -> list[Message]:
        return self.messages[-limit:] if limit > 0 else []

    def history_for_prompt(self) -> list[Message]:
        """喂给模型的历史快照，超出上限时只取最近的。"""
        if self.max_history and len(self.messages) > self.max_history:
            return list(self.messages[-self.max_history :])
        return list(self.messages)

    def clear(self) -> None:
        """清空历史，同时重置所有人的游标。"""
        self.messages.clear()
        for member in self.members:
            member.reset()
        self.reset_idle()

    # -- 自发发言的状态机 -------------------------------------------------- #

    def can_auto_chat(self) -> bool:
        return self.auto_chat and self.idle_max_rounds > 0 and self.idle_used < self.idle_max_rounds

    def next_idle_delay(self) -> float | None:
        """还要等多久触发一次自发轮。None 表示不自动发言。"""
        return self.idle_delay if self.can_auto_chat() else None

    def mark_idle_start(self) -> None:
        """引擎开始等新消息时调用，用于状态栏倒计时。"""
        delay = self.next_idle_delay()
        self._idle_deadline = (time.monotonic() + delay) if delay is not None else None

    def idle_countdown(self) -> float | None:
        if self._idle_deadline is None:
            return None
        return max(0.0, self._idle_deadline - time.monotonic())

    def reset_idle(self) -> None:
        """Host 说话了，或者被手动重置：把自发发言的额度还回去。"""
        self.idle_used = 0
        self.idle_delay = self.idle_interval
        self._idle_deadline = None
        self.on_state_change()

    # -- 主流程 ------------------------------------------------------------ #

    async def handle_user(self, text: str) -> int:
        """Host 发言，然后跑一波讨论。返回模型总共说了几条。"""
        text = (text or "").strip()
        if not text:
            return 0
        async with self._append_lock:
            self.messages.append(Message.now(self.host_name, text))
        self._print(self.host_name, text)
        self.reset_idle()
        return await self.run_rounds(situation=SITUATION_HOST, max_rounds=self.max_rounds)

    async def idle_tick(self) -> int:
        """群聊安静太久时，主动给成员一次自由发言的机会。"""
        if not self.can_auto_chat():
            return 0
        self.idle_used += 1
        spoken = await self.run_rounds(
            situation=SITUATION_IDLE, max_rounds=self.max_rounds, proactive=True
        )

        if spoken:
            # 话题还活着，下次照常检查
            self.idle_delay = self.idle_interval
        else:
            # 没人接话，慢慢退避，别一直空转烧 token
            self.idle_delay = min(self.idle_delay * self.idle_backoff, self.idle_max_interval)

        self._idle_deadline = None
        self.on_state_change()
        return spoken

    async def manual_tick(self) -> int:
        """用户手动敲 /tick，立刻让大家自由发言一次，不消耗额度。"""
        return await self.run_rounds(
            situation=SITUATION_MANUAL, max_rounds=self.max_rounds, proactive=True
        )

    async def run_rounds(
        self,
        *,
        situation: str,
        max_rounds: int | None = None,
        proactive: bool = False,
    ) -> int:
        """连聊若干轮，直到没人接话或撞上轮数上限。返回模型发言总条数。"""
        limit = max(1, max_rounds or self.max_rounds)
        async with self._round_lock:
            self.busy = True
            self.on_state_change()
            total = 0
            try:
                for _ in range(limit):
                    self.round_count += 1
                    snapshot = self.history_for_prompt()
                    spoken = await self._run_one_round(snapshot, situation, proactive)
                    total += spoken
                    if spoken == 0:
                        break
            finally:
                self.busy = False
                self.on_state_change()
        return total

    async def _run_one_round(
        self, snapshot: list[Message], situation: str, proactive: bool
    ) -> int:
        """一轮：所有人拿同一份快照并发判断，说了话的进入历史。"""
        spoken: list[int] = []

        async def worker(member: ChatMember) -> None:
            self.pending.add(member.name)
            self.on_state_change()
            reply: str | None = None
            try:
                reply = await asyncio.wait_for(
                    member.respond(
                        snapshot,
                        host_name=self.host_name,
                        situation=situation,
                        proactive=proactive,
                    ),
                    timeout=self.reply_timeout,
                )
            except asyncio.TimeoutError:
                self._error(f"{member.name} 超时未响应（>{self.reply_timeout:.0f}s）")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._error(f"{member.name} 调用失败：{exc}")
            finally:
                self.pending.discard(member.name)
                self.on_state_change()

            if reply:
                async with self._append_lock:
                    self.messages.append(Message.now(member.name, reply))
                self._print(member.name, reply)
                spoken.append(1)

        await asyncio.gather(*(worker(m) for m in self.members))
        return len(spoken)

    # -- 收尾 -------------------------------------------------------------- #

    async def aclose(self) -> None:
        for member in self.members:
            await member.aclose()

    def _print(self, name: str, text: str) -> None:
        if self.printer is not None:
            self.printer.member(name, text)  # type: ignore[attr-defined]

    def _error(self, text: str) -> None:
        if self.printer is not None:
            self.printer.error(text)  # type: ignore[attr-defined]
