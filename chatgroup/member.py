"""群成员：LLM 角色、人类 Host、以及不花钱的 Mock 角色。"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Iterable, Sequence

from openai import AsyncOpenAI

from .config import DEFAULT_DENY_WORDS, KIND_MOCK, GroupConfig, MemberConfig
from .message import Message

# --------------------------------------------------------------------------- #
# 系统提示词模板
# --------------------------------------------------------------------------- #

SYSTEM_PROMPT_TEMPLATE = """你是「{name}」，正在参加一个多人群聊。

## 群聊成员
{peer_list}
其中「{host_name}」是人类用户，其余都是和你一样的 AI 角色。你自己是「{name}」。

## 你的角色设定
{persona}

## 输入格式
你会收到一个 JSON 对象：

{{
  "history": [
    {{"name": "发言人", "message": "发言内容"}},
    ...
  ],
  "situation": "当前局面的一句话说明"
}}

history 按时间从旧到新排列，最后一条是最新的消息。
situation 说明现在是什么情况，可能是「人类用户刚发了消息」，也可能是「群聊安静了一阵」。

## 你的任务
读完历史，自己判断要不要开口。**没有人在等你回答，你也可以主动说话**：
- 有人点名你、向你提问 → 回
- 你有想补充的观点、想纠正的错误、想抛出的新话题 → 说
- 话题与你无关、别人已经说清楚了、或你只是重复自己 → 只输出四个字：{deny_words}

不用每轮都发言。真没什么想说的就弃权，群里安静着也挺好。

## 发言规则
- 不超过 100 字，像真人在群里聊天，口语化
- 不要写「作为 AI」「根据我的分析」之类的套话
- 不要重复自己或别人已经说过的内容
- 直接输出你要说的话，不要加姓名前缀，不要加「回复：」「输出：」之类的标记
- 决定不发言时，回复必须只有「{deny_words}」四个字，不要有任何其他内容

## 示例
输入：{{"history": [{{"name": "{host_name}", "message": "{name}，你在吗？"}}], "situation": "人类用户刚发了消息"}}
输出：我在呢，有什么事？

输入：{{"history": [{{"name": "路人甲", "message": "今晚吃什么好呢"}}], "situation": "人类用户刚发了消息"}}（话题与你无关）
输出：{deny_words}
"""

DEFAULT_PERSONA = "（没有特别设定，保持自然、有自己的说话风格）"

# 去掉回复里模型爱加的前缀 / 包裹的引号
_LEADING_PREFIX = re.compile(r"^\s*(?:output|answer|reply|输出|回复|回答)\s*[:：]\s*", re.IGNORECASE)
_STRIP_CHARS = re.compile(r"[\s\u3000。，、！？!?.,:：;；\"'“”‘’（）()\[\]【】*#>`~\-—…]+")


class MemberError(RuntimeError):
    """成员调用失败。"""


def _clean_reply(text: str) -> str:
    text = _LEADING_PREFIX.sub("", (text or "").strip()).strip()
    if len(text) >= 2 and text[0] in "\"'“”「『" and text[-1] in "\"'“”」』":
        text = text[1:-1].strip()
    return text


def _normalize(text: str) -> str:
    return _STRIP_CHARS.sub("", text or "")


class ChatMember:
    """一个由 LLM 扮演的群成员。

    发言的唯一硬规则：**历史里最后一条如果是自己说的，就闭嘴**，不自己接自己。
    其余情况完全交给模型自己判断——有人提问可以答，没人提问也可以主动开话题。

    每个成员自己记「我看到第几条了」，所以正常轮次里只处理新增消息，
    不会把整段历史反复重读。
    """

    def __init__(
        self,
        name: str,
        base_url: str,
        model: str,
        api_key: str,
        *,
        deny_words: str = DEFAULT_DENY_WORDS,
        role: str = "member",
        color: str = "cyan",
        max_tokens: int = 200,
        temperature: float | None = None,
        timeout: float = 90.0,
        enabled: bool = True,
        persona: str = "",
        system_prompt: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.role = role
        self.color = color
        self.enabled = enabled
        self.persona = persona or DEFAULT_PERSONA
        self.deny_words = deny_words or DEFAULT_DENY_WORDS
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout = timeout
        self.params = dict(params or {})

        self._system_prompt_override = system_prompt
        self.peer_names: list[str] = []
        self.host_name: str = "Host"
        self.system_prompt: str = system_prompt or ""

        # 已经处理过的历史长度，用来只挑新增消息
        self._seen = 0

        self._create_client()

    # -- 生命周期 ---------------------------------------------------------- #

    def _create_client(self) -> None:
        if not self.base_url:
            raise MemberError(f"成员「{self.name}」缺少 base_url")
        if not self.model:
            raise MemberError(f"成员「{self.name}」缺少 model")
        if not self.api_key:
            raise MemberError(
                f"成员「{self.name}」的 api_key 是空的。"
                f"检查一下 config.json 里的 ${{...}} 占位符和 .env 有没有对上"
            )
        self.client = AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout,
            max_retries=1,
        )

    def bind_group(self, names: Sequence[str], host_name: str = "Host") -> None:
        """群成员都建好之后调用，补全提示词里的成员名单。"""
        self.peer_names = [n for n in names if n != self.name]
        self.host_name = host_name
        if self._system_prompt_override:
            self.system_prompt = self._system_prompt_override
            return
        if self.peer_names:
            peer_list = "、".join(f"「{n}」" for n in self.peer_names)
        else:
            peer_list = "（目前群里只有你和人类用户）"
        self.system_prompt = SYSTEM_PROMPT_TEMPLATE.format(
            name=self.name,
            host_name=host_name,
            peer_list=peer_list,
            persona=self.persona,
            deny_words=self.deny_words,
        )

    def reset(self) -> None:
        """清空「已读」游标，/clear 之后调用。"""
        self._seen = 0

    async def aclose(self) -> None:
        client = getattr(self, "client", None)
        if client is not None:
            try:
                await client.close()
            except Exception:  # pragma: no cover - 关闭失败不该影响退出
                pass

    # -- 发言 -------------------------------------------------------------- #

    @property
    def deny_words_clean(self) -> str:
        return _normalize(self.deny_words)

    def is_denial(self, text: str) -> bool:
        """判断模型的回复是不是「我不说话」。

        模型很爱加戏，所以要容忍这些变体：
            「无需回答」「无需回答。」「（无需回答）」「无需回答，与我无关」
        但不能把「我觉得无需回答这个问题」这种真的在发表观点的句子误判掉，
        所以对「包含但不在开头」的情况限制得很死。
        """
        cleaned = _normalize(text)
        if not cleaned:
            return True
        target = self.deny_words_clean
        if not target:
            return False
        if cleaned == target or cleaned.startswith(target):
            return True
        return target in cleaned and len(cleaned) <= len(target) + 4

    def _build_user_content(self, history: Sequence[Message], situation: str) -> str:
        payload = {
            "history": [m.to_payload() for m in history],
            "situation": situation,
        }
        return json.dumps(payload, ensure_ascii=False)

    async def _chat(self, user_content: str) -> str:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_content},
            ],
            "stream": False,
            "max_tokens": self.max_tokens,
        }
        if self.temperature is not None:
            kwargs["temperature"] = self.temperature
        kwargs.update(self.params)

        response = await self.client.chat.completions.create(**kwargs)
        if not response.choices:
            return ""
        return response.choices[0].message.content or ""

    async def respond(
        self,
        history: Sequence[Message],
        host_name: str = "Host",
        situation: str | None = None,
        proactive: bool = False,
    ) -> str | None:
        """看一遍历史，决定说点什么。返回 None 表示这一轮不发言。

        Args:
            history: 群聊历史快照。
            host_name: 人类用户的名字。
            situation: 当前局面说明，会原样写进 payload 交给模型看。
            proactive: 是否是「自发轮」。自发轮里即使没有任何新消息，
                也允许成员主动开口找话题。
        """
        new_messages = list(history[self._seen :])

        # 没有新消息、又不是自发轮，就没什么可说的
        if not proactive and not new_messages:
            return None

        # 唯一的硬规则：最后一条是自己说的，闭嘴。不自己接自己。
        if history and history[-1].name == self.name:
            self._seen = len(history)
            return None

        try:
            raw = await self._chat(self._build_user_content(history, situation or ""))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 调用失败不推进游标，下一轮还会重试
            raise MemberError(f"{self.name} 调用失败：{exc}") from exc

        self._seen = len(history)

        reply = _clean_reply(raw)
        if self.is_denial(reply):
            return None
        return reply


class ChatHost(ChatMember):
    """人类用户。不持有 API client，只是占一个发言人的位置。"""

    def __init__(self, name: str = "Host", color: str = "green") -> None:
        self.name = name
        self.role = "host"
        self.color = color
        self.enabled = True
        self.client = None

    def bind_group(self, names: Sequence[str], host_name: str = "Host") -> None:  # noqa: D102
        self.peer_names = [n for n in names if n != self.name]

    def reset(self) -> None:  # noqa: D102
        pass

    async def aclose(self) -> None:  # noqa: D102
        pass

    async def respond(
        self,
        history: Sequence[Message],
        host_name: str = "Host",
        situation: str | None = None,
        proactive: bool = False,
    ) -> str | None:
        raise NotImplementedError("Host 的消息来自键盘，不通过模型生成")


class MockMember(ChatMember):
    """本地假模型：不联网、不花钱，用来跑通整条链路和演示调度逻辑。

    行为规则：
      - 最后一条是自己说的 → 闭嘴（和真实成员一致）
      - 被点名 → 必回
      - 普通轮次：前 speak_rounds 次调用会接话，之后闭嘴
      - 自发轮：前 proactive_speak_rounds 次会主动起话题，之后闭嘴
    """

    def __init__(
        self,
        name: str,
        lines: Iterable[str],
        *,
        color: str = "cyan",
        deny_words: str = DEFAULT_DENY_WORDS,
        speak_rounds: int = 1,
        proactive_lines: Iterable[str] | None = None,
        proactive_speak_rounds: int = 1,
        delay: float = 0.35,
    ) -> None:
        self.name = name
        self.role = "member"
        self.color = color
        self.enabled = True
        self.deny_words = deny_words
        self.lines = list(lines) or ["……"]
        self.speak_rounds = max(0, speak_rounds)
        self.proactive_lines = list(proactive_lines or [])
        self.proactive_speak_rounds = max(0, proactive_speak_rounds)
        self.delay = delay
        self.client = None
        self.system_prompt = ""
        self.peer_names = []
        self.host_name = "Host"
        self._calls = 0
        self._proactive_calls = 0
        self._seen = 0

    def bind_group(self, names: Sequence[str], host_name: str = "Host") -> None:
        self.peer_names = [n for n in names if n != self.name]
        self.host_name = host_name

    def reset(self) -> None:
        self._calls = 0
        self._proactive_calls = 0
        self._seen = 0

    async def respond(
        self,
        history: Sequence[Message],
        host_name: str = "Host",
        situation: str | None = None,
        proactive: bool = False,
    ) -> str | None:
        new_messages = list(history[self._seen :])

        if not proactive and not new_messages:
            return None
        if history and history[-1].name == self.name:
            self._seen = len(history)
            return None

        self._seen = len(history)

        if proactive:
            if self._proactive_calls >= self.proactive_speak_rounds or not self.proactive_lines:
                return None
            index = self._proactive_calls
            self._proactive_calls += 1
            await asyncio.sleep(self.delay * (1 + index * 0.6))
            return self.proactive_lines[index % len(self.proactive_lines)]

        call_index = self._calls
        self._calls += 1
        await asyncio.sleep(self.delay * (1 + call_index * 0.6))

        mentioned = any(self.name in m.content for m in new_messages if m.name != self.name)
        if call_index >= self.speak_rounds and not mentioned:
            return None
        return self.lines[call_index % len(self.lines)]


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #


def _member_from_config(cfg: MemberConfig, group: GroupConfig) -> ChatMember:
    deny_words = cfg.deny_words or group.deny_words

    if cfg.kind == KIND_MOCK:
        return MockMember(
            name=cfg.name,
            lines=cfg.lines,
            color=cfg.color,
            deny_words=deny_words,
            speak_rounds=cfg.speak_rounds,
            proactive_lines=cfg.proactive_lines,
            proactive_speak_rounds=cfg.proactive_speak_rounds,
        )

    return ChatMember(
        name=cfg.name,
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        deny_words=deny_words,
        color=cfg.color,
        max_tokens=cfg.max_tokens,
        temperature=cfg.temperature,
        timeout=cfg.timeout if cfg.timeout is not None else group.reply_timeout,
        enabled=cfg.enabled,
        persona=cfg.persona,
        system_prompt=cfg.system_prompt,
        params=cfg.params,
    )


def build_members(group: GroupConfig) -> list[ChatMember]:
    """按配置造出所有成员，并把成员名单回填进各自的系统提示词。"""
    members = [_member_from_config(cfg, group) for cfg in group.members]
    names = [m.name for m in members]
    for member in members:
        member.bind_group(names, host_name=group.host_name)
    return members


MOCK_TRIO: list[dict[str, Any]] = [
    {
        "name": "小深",
        "color": "cyan",
        "speak_rounds": 2,
        "lines": [
            "这个我熟。先把问题拆成「输入是什么」和「输出要什么」两半，剩下的就好办了。",
            "补一句：别忘了边界情况，昨天就是栽在空输入上。",
        ],
        "proactive_lines": ["安静了这么久，我抛个问题：这个功能到底谁在用？"],
        "proactive_speak_rounds": 1,
    },
    {
        "name": "小豆",
        "color": "yellow",
        "speak_rounds": 1,
        "lines": [
            "同意楼上的！不过我觉得可以先跑个最小版本试试水，别一上来就上大工程。",
            "我先去倒杯水，你们继续。",
        ],
        "proactive_lines": ["诶，刚才那个话题还没聊完呢，谁接着说说？"],
        "proactive_speak_rounds": 1,
    },
    {
        "name": "小问",
        "color": "magenta",
        "speak_rounds": 1,
        "lines": [
            "等一下，我有个疑问：为什么要这么做？换个方案会不会更简单？",
            "行吧，我没意见了。",
        ],
        "proactive_lines": ["没人说话啊？那我问一个：现在这个方案有什么已知的坑？"],
        "proactive_speak_rounds": 1,
    },
]


def build_mock_members(group: GroupConfig | None = None) -> list[ChatMember]:
    """造一组假成员，用于 --mock 演示。"""
    deny_words = group.deny_words if group else DEFAULT_DENY_WORDS
    host_name = group.host_name if group else "Host"
    members: list[ChatMember] = [
        MockMember(
            name=spec["name"],
            lines=spec["lines"],
            color=spec["color"],
            deny_words=deny_words,
            speak_rounds=spec["speak_rounds"],
            proactive_lines=spec.get("proactive_lines"),
            proactive_speak_rounds=spec.get("proactive_speak_rounds", 1),
        )
        for spec in MOCK_TRIO
    ]
    names = [m.name for m in members]
    for member in members:
        member.bind_group(names, host_name=host_name)
    return members
