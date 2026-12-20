"""LLM 群聊 —— 单用户 + 多 LLM,终端 CLI。

用法：
    python main.py                    # 用 config.json 启动
    python main.py --mock             # 用本地假模型跑一遍，不需要任何 API Key
    python main.py --once "大家好"     # 只发一条消息，跑完就退出（方便脚本化 / 测试）
    python main.py --config other.json

群聊里除了你(Host)之外都是 LLM 角色。每个成员各自读一遍历史，自己决定要不要开口——
你可以主动抛话题，也可以在群里安静一阵之后，让他们自己找话说。

唯一的硬规则：历史里最后一条如果是某个成员自己说的，他就不许再说话，不自己接自己。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import sys
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.patch_stdout import patch_stdout

from chatgroup.config import ConfigError, GroupConfig, ensure_config_file, load_config
from chatgroup.manager import ChatManager
from chatgroup.member import MemberError, build_members, build_mock_members
from chatgroup.ui import Printer, Toolbar, available_colors, build_style, unknown_colors

COMMANDS: dict[str, str] = {
    "/help": "显示这份帮助",
    "/quit": "退出群聊（也可以按 Ctrl-D）",
    "/members": "看看群里都有谁",
    "/history": "查看最近若干条消息，如 /history 20（默认 10）",
    "/clear": "清空聊天历史，所有人集体失忆",
    "/rounds": "查看或设置连续对话轮数上限，如 /rounds 2",
    "/auto": "查看或开关成员自发发言，如 /auto off",
    "/tick": "立刻让大家自由发言一次，不用等倒计时",
}

HISTORY_FILE = Path.home() / ".llmchatgroup_history"

# /quit 之后还允许引擎把排队消息处理完的最长时间（秒）
QUIT_DRAIN_TIMEOUT = 30.0


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:
            pass


def _supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:
        return False


class CommandCompleter(Completer):
    """只在输入以 / 开头时补全命令。"""

    def get_completions(self, document, complete_event):  # noqa: D102
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        for name, description in COMMANDS.items():
            if name.startswith(text):
                yield Completion(name, start_position=-len(text), display_meta=description)


# --------------------------------------------------------------------------- #
# 命令分发
# --------------------------------------------------------------------------- #


async def dispatch_command(text: str, manager: ChatManager, printer: Printer) -> bool:
    """处理 / 开头的命令。返回 True 表示要退出。"""
    parts = text.split(maxsplit=1)
    command = parts[0].lower()
    argument = parts[1].strip() if len(parts) > 1 else ""

    if command in ("/quit", "/exit", "/q"):
        printer.system("群聊结束，散会。")
        return True

    if command in ("/help", "/h", "/?"):
        printer.system("可用命令：")
        for name, description in COMMANDS.items():
            printer.system(f"  {name:<10} {description}")
        printer.system("其它任何输入都会当成你的发言，直接发到群里。")
        return False

    if command == "/members":
        for member in manager.members:
            model = getattr(member, "model", None) or "mock（本地假模型）"
            printer.system(f"  {member.name}　模型={model}　颜色={member.color}")
        printer.system(f"  {manager.host_name}　（人类用户，也就是你）")
        return False

    if command == "/history":
        limit = int(argument) if argument.isdigit() and int(argument) > 0 else 10
        messages = manager.recent(limit)
        if not messages:
            printer.system("还没有任何消息。")
            return False
        for message in messages:
            printer.system(f"  {message}")
        printer.system(f"  （以上 {len(messages)} 条，历史累计 {len(manager.messages)} 条）")
        return False

    if command == "/clear":
        manager.clear()
        printer.system("历史已清空，大家集体失忆。")
        return False

    if command == "/rounds":
        if argument.isdigit() and int(argument) >= 1:
            manager.max_rounds = int(argument)
            printer.system(f"连续对话轮数上限已设为 {manager.max_rounds}")
        else:
            printer.system(f"当前轮数上限是 {manager.max_rounds}，用法：/rounds 2")
        return False

    if command == "/auto":
        if argument.lower() in ("on", "off"):
            manager.auto_chat = argument.lower() == "on"
            if manager.auto_chat:
                manager.reset_idle()
            printer.system(f"成员自发发言已{'开启' if manager.auto_chat else '关闭'}")
        else:
            state = "开启" if manager.auto_chat else "关闭"
            used = f"{manager.idle_used}/{manager.idle_max_rounds}"
            printer.system(
                f"成员自发发言：{state}　安静 {manager.idle_interval:g}s 后触发，"
                f"最多 {manager.idle_max_rounds} 波（本轮已用 {used}）"
            )
            printer.system("用法：/auto on、/auto off")
        return False

    if command == "/tick":
        if manager.busy:
            printer.system("群里正说着呢，等这轮说完再试。")
            return False
        printer.system("（手动触发：让大家自由发言一次）")
        spoken = await manager.manual_tick()
        printer.system(f"这一轮有 {spoken} 人接话。" if spoken else "这一轮没人想说话。")
        return False

    printer.system(f"不认识这个命令：{command}，输入 /help 看看有哪些。")
    return False


# --------------------------------------------------------------------------- #
# 两种运行模式
# --------------------------------------------------------------------------- #


async def run_once(manager: ChatManager, printer: Printer, text: str) -> None:
    printer.banner(manager.members, subtitle="单次模式：只处理这一条消息")
    spoken = await manager.handle_user(text)
    printer.system(f"本轮结束：模型发言 {spoken} 条，历史累计 {len(manager.messages)} 条")


async def run_interactive(manager: ChatManager, printer: Printer, use_color: bool) -> None:
    style = build_style(manager.members, host_name=manager.host_name) if use_color else None
    toolbar = (
        Toolbar(manager.members, host_name=manager.host_name, manager=manager)
        if use_color
        else None
    )

    # prompt_toolkit 需要真实的终端；管道 / 重定向 / 某些 Windows 环境下会直接抛错。
    # 抛了就退化成最朴素的 input()，功能一个不少，只是没有底部状态栏和行内编辑。
    session: PromptSession | None = None
    fallback_reason = ""
    try:
        session = PromptSession(
            history=FileHistory(str(HISTORY_FILE)),
            bottom_toolbar=toolbar,
            style=style,
            completer=CommandCompleter(),
            complete_while_typing=True,
        )
    except Exception as exc:  # noqa: BLE001 - 什么错都退化成朴素模式
        fallback_reason = str(exc).strip().splitlines()[0] or exc.__class__.__name__

    if session is not None:

        def on_state_change() -> None:
            if toolbar is not None:
                toolbar.update(manager.pending)
            try:
                session.app.invalidate()
            except Exception:
                pass

        manager.on_state_change = on_state_change

    queue: asyncio.Queue[str | None] = asyncio.Queue()
    stop = asyncio.Event()
    queued_messages = 0
    prompt_text = FormattedText([("class:prompt", "你 > ")]) if use_color else "你 > "

    async def read_line() -> str:
        if session is not None:
            return await session.prompt_async(prompt_text)
        return await asyncio.to_thread(input, "你 > ")

    async def input_loop() -> None:
        nonlocal queued_messages
        while not stop.is_set():
            try:
                text = await read_line()
            except EOFError:
                printer.system("输入结束，退出。")
                break
            except KeyboardInterrupt:
                printer.system("要退出请输入 /quit")
                continue

            text = (text or "").strip()
            if not text:
                continue
            if text.startswith("/"):
                if await dispatch_command(text, manager, printer):
                    break
                continue
            queued_messages += 1
            await queue.put(text)

        stop.set()
        await queue.put(None)

    async def engine_loop() -> None:
        nonlocal queued_messages
        while True:
            # 等新消息；如果开了自发发言，等待超时就主动给成员一次机会。
            timeout = manager.next_idle_delay()
            manager.mark_idle_start()
            try:
                if timeout is None:
                    text = await queue.get()
                else:
                    text = await asyncio.wait_for(queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                try:
                    await manager.idle_tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - 兜底
                    printer.error(f"自发发言出错：{exc}")
                continue

            if text is None:
                break
            try:
                await manager.handle_user(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - 兜底
                printer.error(f"处理这条消息时出错：{exc}")
            finally:
                queued_messages = max(0, queued_messages - 1)

    async def ticker() -> None:
        """每秒刷新一次状态栏，让自发发言的倒计时真的在动。"""
        while True:
            await asyncio.sleep(1.0)
            try:
                session.app.invalidate()  # type: ignore[union-attr]
            except Exception:
                pass

    if session is not None:
        auto = "自发发言已开启" if manager.auto_chat else "自发发言已关闭"
        subtitle = f"最多连聊 {manager.max_rounds} 轮 · {auto} · 配置来自 {manager.config_source}"
    else:
        subtitle = f"朴素输入模式（{fallback_reason}）"
        printer.system(f"提示：终端不支持富交互，已降级为朴素模式（{fallback_reason}）")

    with patch_stdout() if session is not None else contextlib.nullcontext():
        printer.banner(manager.members, subtitle=subtitle)
        if manager.auto_chat:
            printer.system(
                f"安静 {manager.idle_interval:g} 秒后，成员会自己找话题聊；"
                f"一次安静期最多 {manager.idle_max_rounds} 波，用完休眠到你再开口。/auto off 可以关掉。"
            )

        input_task = asyncio.create_task(input_loop())
        engine_task = asyncio.create_task(engine_loop())
        tasks = {input_task, engine_task}
        if session is not None:
            tasks.add(asyncio.create_task(ticker()))

        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)

        # 输入侧先结束了（/quit 或 EOF）：如果还有已经排队的消息，先让引擎把它们处理完，
        # 否则用户刚发出去的话会被直接掐掉。超时兜底，避免卡死在慢响应上。
        if input_task in done and not engine_task.done() and queued_messages > 0:
            printer.system(f"先把排队的 {queued_messages} 条消息处理完…")
            try:
                await asyncio.wait_for(engine_task, timeout=QUIT_DRAIN_TIMEOUT)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception as exc:  # pragma: no cover - 兜底
                printer.error(f"收尾时出错：{exc}")

        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

        for task in done:
            if task.cancelled():
                continue
            exception = task.exception()
            if exception is not None:
                printer.error(f"运行中断：{exception}")


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="单用户 + 多 LLM 的终端群聊",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--config", default=None, help="配置文件路径，默认 ./config.json")
    parser.add_argument("--env", default=None, help=".env 文件路径，默认 ./.env")
    parser.add_argument("--mock", action="store_true", help="用本地假模型跑，不需要 API Key")
    parser.add_argument("--once", metavar="TEXT", default=None, help="只发一条消息，跑完退出")
    parser.add_argument("--max-rounds", type=int, default=None, help="覆盖连续对话轮数上限")
    parser.add_argument("--max-history", type=int, default=None, help="覆盖喂给模型的历史条数")
    parser.add_argument("--no-auto", action="store_true", help="关掉成员自发发言")
    parser.add_argument(
        "--idle-interval", type=float, default=None, metavar="SEC", help="安静多少秒后触发一次自发发言"
    )
    parser.add_argument(
        "--idle-max", type=int, default=None, metavar="N", help="一次安静期最多自发几波，0 表示关闭"
    )
    parser.add_argument("--no-color", action="store_true", help="关掉颜色输出")
    return parser


def _load_group(args, config_path: Path, example_path: Path, env_path: Path) -> GroupConfig | None:
    """加载配置。

    只有「用户没指定 --config、用的就是默认 config.json」时才会自动生成一份示例。
    用户明确给了路径却找不到，说明路径写错了，应该直接报错——而不是在人家指的地方
    凭空造一个配置文件出来。
    """
    if not config_path.exists():
        if args.mock:
            return GroupConfig()
        if args.config is None and ensure_config_file(config_path, example_path):
            print(f"[i] 没找到 {config_path.name}，已经从 {example_path.name} 复制了一份。")
            print("    填好 API Key（或者写进 .env）之后，再跑一次。")
            return None
        print(f"[x] 找不到配置文件：{config_path}")
        return None

    try:
        return load_config(config_path, env_path=env_path)
    except ConfigError as exc:
        if args.mock:
            print(f"[!] 配置文件有问题（{exc}），--mock 模式忽略它，用默认设置继续。")
            return GroupConfig()
        print(f"[x] {exc}")
        return None


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = build_parser().parse_args(argv)

    root = Path(__file__).resolve().parent
    config_path = Path(args.config).resolve() if args.config else root / "config.json"
    example_path = root / "config.example.json"
    env_path = Path(args.env).resolve() if args.env else root / ".env"

    group = _load_group(args, config_path, example_path, env_path)
    if group is None:
        return 1

    if args.max_rounds is not None:
        group.max_rounds = max(1, args.max_rounds)
    if args.max_history is not None:
        group.max_history = max(2, args.max_history)
    if args.no_auto:
        group.auto_chat = False
    if args.idle_interval is not None:
        group.idle_interval = max(1.0, args.idle_interval)
    if args.idle_max is not None:
        group.idle_max_rounds = max(0, args.idle_max)

    use_color = group.use_color and not args.no_color and _supports_color()

    try:
        if args.mock:
            members = build_mock_members(group)
        else:
            members = build_members(group)
    except (MemberError, ConfigError) as exc:
        print(f"[x] {exc}")
        return 2

    style = build_style(members, host_name=group.host_name) if use_color else None
    printer = Printer(members, host_name=group.host_name, use_color=use_color, style=style)

    # 颜色名写错了不该直接崩，退回默认色并说清楚哪儿错了
    for member_name, bad_color in unknown_colors(members):
        printer.error(
            f"成员「{member_name}」的颜色 {bad_color!r} 不认识，已退回默认色。"
            f"可用：{available_colors()}"
        )

    manager = ChatManager(
        members,
        host_name=group.host_name,
        max_rounds=group.max_rounds,
        max_history=group.max_history,
        reply_timeout=group.reply_timeout,
        printer=printer,
        auto_chat=group.auto_chat,
        idle_interval=group.idle_interval,
        idle_max_rounds=group.idle_max_rounds,
        idle_backoff=group.idle_backoff,
        idle_max_interval=group.idle_max_interval,
    )
    manager.config_source = config_path.name

    try:
        if args.once is not None:
            asyncio.run(run_once(manager, printer, args.once))
        else:
            asyncio.run(run_interactive(manager, printer, use_color))
    except KeyboardInterrupt:
        print("\n[!] 被 Ctrl-C 打断了，下次见。")
    finally:
        try:
            asyncio.run(manager.aclose())
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
