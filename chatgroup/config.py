"""配置加载：config.json + .env + ${ENV_VAR} 展开。

优先级：命令行参数 > 环境变量（含 .env） > config.json > 内置默认值。

config.json 里任何字符串都支持两种环境变量占位符，方便把 API Key 放进 .env
而不是硬编码进 JSON：

    "api_key": "${DEEPSEEK_API_KEY}"
    "api_key": "env:DEEPSEEK_API_KEY"
"""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_DENY_WORDS = "无需回答"
DEFAULT_HOST_NAME = "Host"

_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

# 已知的成员后端类型
KIND_OPENAI = "openai"  # 任何 OpenAI 兼容接口
KIND_MOCK = "mock"  # 本地假模型，用来不花钱地跑通流程


class ConfigError(Exception):
    """配置有问题时抛出，带人能看懂的中文提示。"""


# --------------------------------------------------------------------------- #
# .env 解析（不引入 python-dotenv，十来行就够了）
# --------------------------------------------------------------------------- #


def load_dotenv(path: str | Path) -> dict[str, str]:
    """把 .env 读进 os.environ（不覆盖已存在的变量），并返回读到的键值对。"""
    values: dict[str, str] = {}
    env_path = Path(path)
    if not env_path.is_file():
        return values

    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key:
            continue
        values[key] = value
        os.environ.setdefault(key, value)
    return values


def _expand(node: Any) -> Any:
    """递归展开配置里的 ${VAR} / env:VAR 占位符。"""
    if isinstance(node, str):
        if node.startswith("env:"):
            return os.environ.get(node[4:].strip(), "")
        return _ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), node)
    if isinstance(node, list):
        return [_expand(item) for item in node]
    if isinstance(node, dict):
        return {key: _expand(value) for key, value in node.items()}
    return node


# --------------------------------------------------------------------------- #
# 配置结构
# --------------------------------------------------------------------------- #


@dataclass
class MemberConfig:
    """单个群成员的配置。"""

    name: str
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    kind: str = KIND_OPENAI
    color: str = "cyan"
    enabled: bool = True
    persona: str = ""
    deny_words: str | None = None  # None 表示继承群级配置
    system_prompt: str | None = None  # 直接覆盖整个系统提示词
    max_tokens: int = 200
    temperature: float | None = None
    timeout: float | None = None  # None 表示继承群级 reply_timeout
    params: dict[str, Any] = field(default_factory=dict)  # 透传给 API 的额外参数
    lines: list[str] = field(default_factory=list)  # 仅 mock 用：台词表
    speak_rounds: int = 1  # 仅 mock 用：主动接话的轮数上限
    proactive_lines: list[str] = field(default_factory=list)  # 仅 mock 用：自发发言台词
    proactive_speak_rounds: int = 1  # 仅 mock 用：自发发言的次数上限


@dataclass
class GroupConfig:
    """整个群聊的配置。"""

    host_name: str = DEFAULT_HOST_NAME
    deny_words: str = DEFAULT_DENY_WORDS
    max_rounds: int = 3
    max_history: int = 60
    reply_timeout: float = 90.0
    use_color: bool = True

    # 自发发言
    auto_chat: bool = True
    idle_interval: float = 20.0
    idle_max_rounds: int = 2
    idle_backoff: float = 2.0
    idle_max_interval: float = 300.0

    members: list[MemberConfig] = field(default_factory=list)
    source: Path | None = None

    @property
    def enabled_members(self) -> list[MemberConfig]:
        return [m for m in self.members if m.enabled]


# --------------------------------------------------------------------------- #
# 加载
# --------------------------------------------------------------------------- #


def _as_member(raw: Any, index: int) -> MemberConfig:
    if not isinstance(raw, dict):
        raise ConfigError(f"members[{index}] 应该是一个 JSON 对象，实际是 {type(raw).__name__}")

    name = str(raw.get("name") or "").strip()
    if not name:
        raise ConfigError(f"members[{index}] 缺少 name 字段，每个成员都得有个名字")

    kind = str(raw.get("kind") or KIND_OPENAI).strip().lower()
    if kind not in (KIND_OPENAI, KIND_MOCK):
        raise ConfigError(f"成员「{name}」的 kind 只能是 'openai' 或 'mock'，收到的是 {kind!r}")

    params = raw.get("params") or {}
    if not isinstance(params, dict):
        raise ConfigError(f"成员「{name}」的 params 必须是 JSON 对象")

    lines = raw.get("lines") or []
    if not isinstance(lines, list):
        raise ConfigError(f"成员「{name}」的 lines 必须是字符串数组")

    proactive_lines = raw.get("proactive_lines") or []
    if not isinstance(proactive_lines, list):
        raise ConfigError(f"成员「{name}」的 proactive_lines 必须是字符串数组")

    return MemberConfig(
        name=name,
        base_url=str(raw.get("base_url") or "").strip(),
        model=str(raw.get("model") or "").strip(),
        api_key=str(raw.get("api_key") or "").strip(),
        kind=kind,
        color=str(raw.get("color") or "cyan").strip().lower(),
        enabled=bool(raw.get("enabled", True)),
        persona=str(raw.get("persona") or "").strip(),
        deny_words=(str(raw["deny_words"]).strip() if raw.get("deny_words") else None),
        system_prompt=(str(raw["system_prompt"]) if raw.get("system_prompt") else None),
        max_tokens=int(raw.get("max_tokens") or 200),
        temperature=(float(raw["temperature"]) if raw.get("temperature") is not None else None),
        timeout=(float(raw["timeout"]) if raw.get("timeout") is not None else None),
        params=dict(params),
        lines=[str(x) for x in lines],
        speak_rounds=int(raw.get("speak_rounds") or 1),
        proactive_lines=[str(x) for x in proactive_lines],
        proactive_speak_rounds=int(raw.get("proactive_speak_rounds") or 1),
    )


def load_config(path: str | Path, *, env_path: str | Path | None = None) -> GroupConfig:
    """读取并校验配置文件。"""
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"找不到配置文件：{config_path}")

    if env_path is not None:
        load_dotenv(env_path)

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{config_path.name} 不是合法 JSON：{exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("配置文件最外层必须是一个 JSON 对象")

    raw = _expand(raw)

    members_raw = raw.get("members") or []
    if not isinstance(members_raw, list):
        raise ConfigError("members 必须是一个数组")

    config = GroupConfig(
        host_name=str(raw.get("host_name") or DEFAULT_HOST_NAME).strip(),
        deny_words=str(raw.get("deny_words") or DEFAULT_DENY_WORDS).strip(),
        max_rounds=max(1, int(raw.get("max_rounds") or 3)),
        max_history=max(2, int(raw.get("max_history") or 60)),
        reply_timeout=float(raw.get("reply_timeout") or 90.0),
        use_color=bool(raw.get("use_color", True)),
        auto_chat=bool(raw.get("auto_chat", True)),
        idle_interval=float(raw.get("idle_interval") or 20.0),
        idle_max_rounds=int(raw["idle_max_rounds"]) if raw.get("idle_max_rounds") is not None else 2,
        idle_backoff=float(raw.get("idle_backoff") or 2.0),
        idle_max_interval=float(raw.get("idle_max_interval") or 300.0),
        members=[_as_member(item, i) for i, item in enumerate(members_raw)],
        source=config_path,
    )

    names = [m.name for m in config.members]
    duplicated = {n for n in names if names.count(n) > 1}
    if duplicated:
        raise ConfigError(f"成员名字重复了：{'、'.join(sorted(duplicated))}。群聊里重名会认不出谁是谁")
    if config.host_name in names:
        raise ConfigError(f"成员名「{config.host_name}」和 host_name 冲突了，换个名字")

    return config


def ensure_config_file(config_path: str | Path, example_path: str | Path) -> bool:
    """config.json 不存在时，从 example 复制一份。返回是否新建了文件。

    只用于「用户没指定路径、用的就是默认 config.json」的场景。父目录不存在会
    自动建出来；任何复制失败都返回 False，交给调用方给出正常报错，而不是抛异常。
    """
    target = Path(config_path)
    source = Path(example_path)
    if target.exists():
        return False
    if not source.exists():
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    except OSError:
        return False
    return True


def default_mock_config() -> GroupConfig:
    """--mock 且没有任何配置文件时用的兜底配置。"""
    return GroupConfig(members=[])
