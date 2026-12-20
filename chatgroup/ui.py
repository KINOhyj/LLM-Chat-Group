"""终端渲染：带颜色的发言前缀、系统提示、底部状态栏。

关于颜色名的一个坑：prompt_toolkit 的 ANSI 调色板**没有** `ansibrightwhite`。
它把「亮白」叫 `ansiwhite`，把常规白叫 `ansigray`。写错名字 `Style.from_dict`
会直接抛 ValueError，把整个程序带崩。

所以这里不硬编码颜色名单，而是直接引用 prompt_toolkit 自己的常量，
再配一层校验 + 回退：认不出来的颜色退回默认色，绝不会让程序挂掉。
"""

from __future__ import annotations

from typing import Iterable, Sequence

from prompt_toolkit import print_formatted_text
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.styles import Style

try:  # pragma: no cover - 正常路径
    from prompt_toolkit.styles.style import ANSI_COLOR_NAMES as _ANSI_COLOR_NAMES
    from prompt_toolkit.styles.style import ANSI_COLOR_NAMES_ALIASES as _ANSI_ALIASES
except ImportError:  # pragma: no cover - 兜底，防止 prompt_toolkit 未来挪位置
    from prompt_toolkit.styles.base import ANSI_COLOR_NAMES as _ANSI_COLOR_NAMES
    from prompt_toolkit.styles.base import ANSI_COLOR_NAMES_ALIASES as _ANSI_ALIASES

#: prompt_toolkit 真正认识的颜色名（含别名），随版本自动同步，不靠人肉维护
VALID_ANSI_COLORS: frozenset[str] = frozenset(_ANSI_COLOR_NAMES) | frozenset(_ANSI_ALIASES)

#: prompt_toolkit 支持的样式属性
VALID_STYLE_ATTRS: frozenset[str] = frozenset(
    {
        "bold", "dim", "italic", "underline", "blink", "reverse", "hidden", "strike",
        "nobold", "nodim", "noitalic", "nounderline", "noblink", "noreverse",
        "nohidden", "nostrike",
    }
)

DEFAULT_MEMBER_COLOR = "ansicyan"

#: 配置里可以写的友好颜色名 -> prompt_toolkit 原生名
COLOR_TABLE: dict[str, str] = {
    "black": "ansiblack",
    "red": "ansired",
    "green": "ansigreen",
    "yellow": "ansiyellow",
    "blue": "ansiblue",
    "magenta": "ansimagenta",
    "cyan": "ansicyan",
    "white": "ansiwhite",
    "gray": "ansigray",
    "grey": "ansigray",
    "bright_black": "ansibrightblack",
    "bright_red": "ansibrightred",
    "bright_green": "ansibrightgreen",
    "bright_yellow": "ansibrightyellow",
    "bright_blue": "ansibrightblue",
    "bright_magenta": "ansibrightmagenta",
    "bright_cyan": "ansibrightcyan",
    # 注意：prompt_toolkit 里没有 ansibrightwhite，亮白就是 ansiwhite
    "bright_white": "ansiwhite",
    # 几个常见别名，prompt_toolkit 原生也认（ansipurple 之类），这里让配置更好写
    "purple": "ansipurple",
    "teal": "ansiteal",
    "brown": "ansibrown",
    "turquoise": "ansiturquoise",
    "fuchsia": "ansifuchsia",
    "light_gray": "ansilightgray",
    "dark_gray": "ansidarkgray",
}

#: 界面固定样式。颜色值必须是 VALID_ANSI_COLORS 里的名字，自检会逐条校验。
BASE_STYLE_RULES: dict[str, str] = {
    "host": "ansigreen bold",
    "system": "ansibrightblack",
    "error": "ansired bold",
    "title": "ansiwhite bold",
    "prompt": "ansigreen bold",
    "toolbar.key": "ansibrightblack",
    "toolbar.member": "ansibrightblack",
    "toolbar.thinking": "ansicyan bold",
    "toolbar.hint": "ansibrightblack",
}


# --------------------------------------------------------------------------- #
# 颜色解析
# --------------------------------------------------------------------------- #


def resolve_color(name: str | None, fallback: str = DEFAULT_MEMBER_COLOR) -> str:
    """把配置里的颜色名翻成 prompt_toolkit 认的名字；认不出来就退回 fallback。

    两种写法都接受：友好名（`cyan`、`bright_white`）和原生名（`ansired`）。
    """
    key = str(name or "").strip().lower()
    if key in COLOR_TABLE:
        return COLOR_TABLE[key]
    if key in VALID_ANSI_COLORS:
        return key
    return fallback


def is_known_color(name: str | None) -> bool:
    key = str(name or "").strip().lower()
    return key in COLOR_TABLE or key in VALID_ANSI_COLORS


def unknown_colors(members: Sequence[object]) -> list[tuple[str, str]]:
    """找出配置里写了但 prompt_toolkit 不认识的颜色的成员，返回 (成员名, 颜色值)。"""
    return [
        (getattr(member, "name", "?"), str(getattr(member, "color", "")))
        for member in members
        if not is_known_color(getattr(member, "color", None))
    ]


def available_colors() -> str:
    return "、".join(sorted(COLOR_TABLE))


# --------------------------------------------------------------------------- #
# 样式
# --------------------------------------------------------------------------- #


def build_style(members: Sequence[object], host_name: str = "Host") -> Style:
    """给每个成员分配一个样式类，名字 -> class:member.N。

    就算颜色名出了问题也只会退化成无色，不会抛异常把程序带崩。
    """
    rules = dict(BASE_STYLE_RULES)
    for index, member in enumerate(members):
        rules[f"member.{index}"] = resolve_color(getattr(member, "color", None))

    try:
        return Style.from_dict(rules)
    except ValueError:
        # 理论上到不了这里（resolve_color 已经兜过底），但颜色崩了不该让程序跟着崩
        return Style.from_dict(BASE_STYLE_RULES)


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


class Printer:
    """把消息打到终端。patch_stdout 生效时，输出会自动落在输入行上方。"""

    def __init__(
        self,
        members: Sequence[object],
        *,
        host_name: str = "Host",
        use_color: bool = True,
        style: Style | None = None,
    ) -> None:
        self.use_color = use_color
        self.style = style
        self.host_name = host_name
        self._class: dict[str, str] = {host_name: "host"}
        for index, member in enumerate(members):
            self._class[getattr(member, "name", f"member{index}")] = f"member.{index}"

    # -- 内部 -------------------------------------------------------------- #

    def _emit(self, cls: str, prefix: str, text: str) -> None:
        if not self.use_color:
            print(f"{prefix}{text}")
            return
        try:
            print_formatted_text(
                FormattedText([(f"class:{cls}", prefix), ("", text)]),
                style=self.style,
            )
        except Exception:
            # 终端不支持富输出（管道、重定向、某些 Windows 环境会抛
            # NoConsoleScreenBufferError）。退回朴素打印，并且以后不再尝试，
            # 免得每条消息都抛一次。这只是显示层，降级比崩掉合理。
            self.use_color = False
            print(f"{prefix}{text}")

    # -- 对外 -------------------------------------------------------------- #

    def member(self, name: str, text: str) -> None:
        self._emit(self._class.get(name, "system"), f"[{name}] ", text)

    def system(self, text: str) -> None:
        self._emit("system", "", f"· {text}")

    def error(self, text: str) -> None:
        self._emit("error", "", f"! {text}")

    def title(self, text: str) -> None:
        self._emit("title", "", text)

    def banner(self, members: Sequence[object], *, subtitle: str = "") -> None:
        names = " / ".join(getattr(m, "name", "?") for m in members)
        line = "─" * 52
        self.title(line)
        self.title("  LLM 群聊 · 单用户 + 多模型")
        if subtitle:
            self._emit("system", "", f"  {subtitle}")
        self._emit("system", "", f"  成员：{names}　（你是 {self.host_name}）")
        self._emit("system", "", "  输入 /help 查看命令，/quit 退出")
        self.title(line)


class Toolbar:
    """底部状态栏：谁在场、谁正在思考、自发发言还有多久触发。"""

    def __init__(
        self,
        members: Sequence[object],
        host_name: str = "Host",
        manager: object | None = None,
    ) -> None:
        self.members = list(members)
        self.host_name = host_name
        self.manager = manager
        self.pending: set[str] = set()

    def update(self, pending: Iterable[str]) -> None:
        self.pending = set(pending)

    def _auto_chat_fragment(self) -> tuple[str, str] | None:
        manager = self.manager
        if manager is None:
            return None
        if not getattr(manager, "auto_chat", False):
            return ("class:toolbar.hint", "  自发：已关闭 ")
        if getattr(manager, "busy", False):
            return ("class:toolbar.thinking", "  自发：讨论中 ")
        if not manager.can_auto_chat():
            return ("class:toolbar.hint", "  自发：已休眠，等你开口 ")

        countdown = manager.idle_countdown()
        if countdown is None:
            return ("class:toolbar.hint", "  自发：待命 ")
        return ("class:toolbar.hint", f"  自发：{countdown:4.1f}s 后自由发言 ")

    def __call__(self) -> FormattedText:
        fragments: list[tuple[str, str]] = [("class:toolbar.key", " 成员 ")]
        for member in self.members:
            name = getattr(member, "name", "?")
            cls = "class:toolbar.thinking" if name in self.pending else "class:toolbar.member"
            fragments.append((cls, f" {name} "))
        if self.pending:
            who = "、".join(sorted(self.pending))
            fragments.append(("class:toolbar.thinking", f"  思考中：{who} "))
        auto = self._auto_chat_fragment()
        if auto is not None:
            fragments.append(auto)
        fragments.append(("class:toolbar.hint", "   /help 命令  /quit 退出"))
        return FormattedText(fragments)
