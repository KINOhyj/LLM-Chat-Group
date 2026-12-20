"""不依赖网络和 API Key 的自检脚本。

    python tools/selftest.py

覆盖：deny_words 判定、自我重复守卫、轮次调度与刹车、自发发言与退避、配置加载与校验。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chatgroup.config import ConfigError, GroupConfig, load_config  # noqa: E402
from chatgroup.manager import ChatManager  # noqa: E402
from chatgroup.member import (  # noqa: E402
    ChatMember,
    MemberError,
    MockMember,
    build_members,
    build_mock_members,
)
from chatgroup.message import Message  # noqa: E402

PASSED = 0
FAILED = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if condition:
        PASSED += 1
        print(f"  [OK]   {label}")
    else:
        FAILED += 1
        print(f"  [FAIL] {label}  {detail}")


def section(title: str) -> None:
    print(f"\n== {title} ==")


# --------------------------------------------------------------------------- #


def test_denial() -> None:
    section("deny_words 判定")
    member = ChatMember.__new__(ChatMember)  # 绕过 __init__，不建 client
    member.deny_words = "无需回答"

    cases = [
        ("无需回答", True),
        ("无需回答。", True),
        ("（无需回答）", True),
        ("无需回答，与我无关", True),
        ("无需回答此消息与我无关", True),
        ("", True),
        ("   ", True),
        ("我在呢，有什么事？", False),
        ("我觉得无需回答这个问题才怪", False),
        ("这个方案无需回答就能看出问题", False),
    ]
    for text, expected in cases:
        check(f"is_denial({text!r}) -> {expected}", member.is_denial(text) == expected)


def test_reply_cleanup() -> None:
    section("回复清洗")
    from chatgroup.member import _clean_reply

    check("去掉 output: 前缀", _clean_reply("output: 我在") == "我在")
    check("去掉「回复：」前缀", _clean_reply("回复：我在") == "我在")
    check("去掉包裹引号", _clean_reply('"我在"') == "我在")
    check("保留正常内容", _clean_reply("  我在呢，有什么事？  ") == "我在呢，有什么事？")


def _mock_trio() -> list[MockMember]:
    """和 --mock 同一批角色，但把延迟拉开，保证发言顺序可复现。"""
    members = build_mock_members(GroupConfig())
    for index, member in enumerate(members):
        member.delay = index * 0.02  # type: ignore[attr-defined]
    return members  # type: ignore[return-value]


async def test_scheduling() -> None:
    section("轮次调度")

    members = _mock_trio()
    manager = ChatManager(members, max_rounds=5)
    spoken = await manager.handle_user("大家好")
    names = [m.name for m in manager.messages]

    check("Host 的话进了历史", names[0] == "Host")
    check("第一轮三人都接了话", spoken == 4, f"实际 {spoken} 条")
    check(
        "第二轮只有小深继续（小豆/小问已弃权）",
        names.count("小深") == 2 and names.count("小豆") == 1 and names.count("小问") == 1,
        f"实际 {names}",
    )
    check("没人接话时自动停下（没跑满 max_rounds=5）", manager.round_count == 3, f"实际 {manager.round_count} 轮")


async def test_mention() -> None:
    section("点名机制")

    members = [MockMember(name="沉默", lines=["被点名了，我在"], speak_rounds=0, delay=0.0)]
    manager = ChatManager(members, max_rounds=1)

    await manager.handle_user("大家好啊")
    check("没被点名、自己也不想说 -> 全程闭嘴", len(manager.messages) == 1, f"实际 {manager.messages}")

    await manager.handle_user("沉默，你怎么看？")
    check("被点名 -> 一定会发言", any(m.name == "沉默" for m in manager.messages))


async def test_brake() -> None:
    section("max_rounds 刹车")

    class ChattyMember(MockMember):
        """永远接话的话痨，用来验证刹车真的有效。"""

        async def respond(self, history, host_name="Host", situation=None, proactive=False):  # noqa: D102
            new_messages = list(history[self._seen :])
            if not proactive and not new_messages:
                return None
            if history and history[-1].name == self.name:
                self._seen = len(history)
                return None
            self._seen = len(history)
            return f"我第 {len(history)} 次接话"

    members = [
        ChattyMember(name="话痨A", lines=["a"], delay=0.0),
        ChattyMember(name="话痨B", lines=["b"], delay=0.05),
    ]
    manager = ChatManager(members, max_rounds=2)
    await manager.handle_user("开始")

    check("两个话痨连聊 2 轮后强制停止", manager.round_count == 2, f"实际 {manager.round_count} 轮")
    check("没有无限聊下去", len(manager.messages) >= 4, f"实际 {len(manager.messages)} 条")


async def test_self_guard() -> None:
    section("自我重复守卫（唯一的硬规则）")

    member = MockMember(name="独白", lines=["自言自语"], speak_rounds=5, delay=0.0)
    member.bind_group(["独白"], host_name="Host")

    history = [Message.now("Host", "你好"), Message.now("独白", "我先说一句")]
    result = await member.respond(history)
    check("最后一条是自己说的 -> 闭嘴", result is None, f"实际 {result!r}")

    history.append(Message.now("Host", "我插一句"))
    result = await member.respond(history)
    check("别人插话后恢复发言", result is not None, f"实际 {result!r}")


async def test_auto_chat() -> None:
    section("自发发言")

    members = [
        MockMember(
            name="甲",
            lines=["甲接话"],
            speak_rounds=1,
            proactive_lines=["甲起个头：大家最近在忙什么？"],
            proactive_speak_rounds=1,
            delay=0.0,
        ),
        MockMember(
            name="乙",
            lines=["乙接话"],
            speak_rounds=1,
            proactive_speak_rounds=0,  # 从不主动开口，只负责当"最后一个发言的人"
            delay=0.05,
        ),
    ]
    manager = ChatManager(
        members,
        max_rounds=1,
        auto_chat=True,
        idle_interval=1.0,
        idle_max_rounds=2,
        idle_backoff=2.0,
        idle_max_interval=10.0,
    )

    await manager.handle_user("大家好")
    check("Host 发言后两人都接话", len(manager.messages) == 3, f"实际 {manager.messages}")
    check("最后一条是乙说的", manager.messages[-1].name == "乙")

    spoken = await manager.idle_tick()
    check("自发轮里甲主动开了话题", spoken == 1, f"实际 {spoken} 条")
    check("最后发言的乙被守卫挡住，没自问自答", all(m.name != "乙" for m in manager.messages[3:]))
    check("有人接话时不退避", manager.idle_delay == 1.0, f"实际 {manager.idle_delay}")

    spoken = await manager.idle_tick()
    check("自发额度用完后不再开口", spoken == 0, f"实际 {spoken} 条")
    check("没人接话时等待时间退避", manager.idle_delay == 2.0, f"实际 {manager.idle_delay}")
    check("idle_max_rounds 用完后休眠", manager.can_auto_chat() is False)
    check("休眠后不再自动发言", manager.next_idle_delay() is None)

    await manager.handle_user("那我再说一句")
    check("Host 一开口，自发额度就还回来了", manager.can_auto_chat() and manager.idle_used == 0)

    manager.auto_chat = False
    check("auto_chat 关掉后彻底不自动发言", manager.next_idle_delay() is None)


async def test_clear() -> None:
    section("清空历史")
    members = _mock_trio()
    manager = ChatManager(members, max_rounds=1)
    await manager.handle_user("第一句")
    manager.clear()
    check("历史被清空", manager.messages == [])
    check("成员游标被重置", all(m._seen == 0 for m in members))  # noqa: SLF001

    await manager.handle_user("第二句")
    check("清空后还能正常继续聊", len(manager.messages) > 1)


def test_config() -> None:
    section("配置加载")

    os.environ["SELFTEST_KEY_A"] = "key-from-dollar"
    os.environ["SELFTEST_KEY_B"] = "key-from-env"

    tmp = Path(tempfile.mkdtemp())
    good = tmp / "good.json"
    good.write_text(
        json.dumps(
            {
                "host_name": "老板",
                "max_rounds": 2,
                "deny_words": "我不说",
                "auto_chat": False,
                "idle_interval": 7,
                "members": [
                    {
                        "name": "甲",
                        "base_url": "http://x/v1",
                        "model": "m",
                        "api_key": "${SELFTEST_KEY_A}",
                    },
                    {
                        "name": "乙",
                        "base_url": "http://x/v1",
                        "model": "m",
                        "api_key": "env:SELFTEST_KEY_B",
                        "enabled": False,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    group = load_config(good)
    check("${VAR} 占位符展开", group.members[0].api_key == "key-from-dollar", group.members[0].api_key)
    check("env:VAR 占位符展开", group.members[1].api_key == "key-from-env", group.members[1].api_key)
    check("群级配置读取正确", group.max_rounds == 2 and group.deny_words == "我不说")
    check("自发发言配置读取正确", group.auto_chat is False and group.idle_interval == 7.0)
    check("enabled=False 的成员被排除", [m.name for m in group.enabled_members] == ["甲"])

    bad = tmp / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "members": [
                    {"name": "重名", "base_url": "http://x/v1", "model": "m", "api_key": "k"},
                    {"name": "重名", "base_url": "http://x/v1", "model": "m", "api_key": "k"},
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    try:
        load_config(bad)
        check("成员重名时报错", False, "居然没报错")
    except ConfigError:
        check("成员重名时报错", True)

    broken = tmp / "broken.json"
    broken.write_text("{ 这不是 json ", encoding="utf-8")
    try:
        load_config(broken)
        check("非法 JSON 报错", False, "居然没报错")
    except ConfigError:
        check("非法 JSON 报错", True)

    nokey = tmp / "nokey.json"
    nokey.write_text(
        json.dumps(
            {"members": [{"name": "无钥匙", "base_url": "http://x/v1", "model": "m", "api_key": ""}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    try:
        build_members(load_config(nokey))
        check("api_key 为空时报错", False, "居然没报错")
    except MemberError:
        check("api_key 为空时报错", True)


def test_prompt_contract() -> None:
    section("提示词与 payload 契约")
    from chatgroup.member import SYSTEM_PROMPT_TEMPLATE

    member = MockMember(name="甲", lines=["x"])
    member.bind_group(["甲", "乙"], host_name="Host")

    prompt = SYSTEM_PROMPT_TEMPLATE.format(
        name="甲",
        host_name="Host",
        peer_list="「乙」",
        persona="测试",
        deny_words="无需回答",
    )
    check("提示词里声明了 history 字段", '"history"' in prompt)
    check("提示词里声明了 situation 字段", '"situation"' in prompt)
    check("提示词里说明可以主动发言", "主动说话" in prompt)

    real = ChatMember.__new__(ChatMember)
    real.host_name = "Host"
    content = real._build_user_content([Message.now("Host", "你好")], "人类用户刚发了消息")  # noqa: SLF001
    parsed = json.loads(content)
    check("payload 是带 history 的对象", parsed["history"] == [{"name": "Host", "message": "你好"}])
    check("payload 带 situation", parsed["situation"] == "人类用户刚发了消息")


def _style_token_ok(token: str) -> bool:
    """校验样式串里的单个 token：要么是颜色，要么是样式属性。"""
    from chatgroup.ui import VALID_ANSI_COLORS, VALID_STYLE_ATTRS

    if token.startswith("bg:"):
        token = token[3:]
    if token in VALID_ANSI_COLORS or token in VALID_STYLE_ATTRS:
        return True
    return token.startswith("#") and len(token) == 7


def test_style_colors() -> None:
    """回归测试：ansibrightwhite 这个坑。

    prompt_toolkit 的 ANSI 调色板里没有 ansibrightwhite，写错会让
    Style.from_dict 抛 ValueError 把程序带崩。这里逐条校验所有颜色名。
    """
    section("颜色名合法性")

    from chatgroup.ui import (
        BASE_STYLE_RULES,
        COLOR_TABLE,
        DEFAULT_MEMBER_COLOR,
        VALID_ANSI_COLORS,
        build_style,
        is_known_color,
        resolve_color,
        unknown_colors,
    )

    check(
        "prompt_toolkit 确实没有 ansibrightwhite",
        "ansibrightwhite" not in VALID_ANSI_COLORS,
        "这条挂了说明 prompt_toolkit 改了调色板，可以回头简化 COLOR_TABLE",
    )
    check("亮白在 prompt_toolkit 里叫 ansiwhite", "ansiwhite" in VALID_ANSI_COLORS)
    check("常规白在 prompt_toolkit 里叫 ansigray", "ansigray" in VALID_ANSI_COLORS)

    bad_colors = {k: v for k, v in COLOR_TABLE.items() if v not in VALID_ANSI_COLORS}
    check("COLOR_TABLE 里没有非法颜色名", not bad_colors, f"非法项：{bad_colors}")

    bad_rules = {
        name: token
        for name, style_str in BASE_STYLE_RULES.items()
        for token in style_str.split()
        if not _style_token_ok(token)
    }
    check("BASE_STYLE_RULES 里没有非法颜色名", not bad_rules, f"非法项：{bad_rules}")

    check(
        "COLOR_TABLE 每一项都能解析成合法颜色",
        all(resolve_color(key) in VALID_ANSI_COLORS for key in COLOR_TABLE),
    )

    failed: list[str] = []
    for key in COLOR_TABLE:
        try:
            build_style([MockMember(name=f"成员{key}", lines=["x"], color=key)])
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{key}: {exc!r}")
    check("每种颜色都能真的建出样式", not failed, f"失败项：{failed}")

    check("非法颜色名会被识别出来", is_known_color("ansibrightwhite") is False)
    check("非法颜色退回默认色", resolve_color("ansibrightwhite") == DEFAULT_MEMBER_COLOR)
    check("原生颜色名可以直接用", resolve_color("ansired") == "ansired")

    weird = MockMember(name="乱写颜色", lines=["x"], color="ansibrightwhite")
    try:
        build_style([weird])
        check("成员写了非法颜色也不会崩", True)
    except Exception as exc:  # noqa: BLE001
        check("成员写了非法颜色也不会崩", False, f"抛了 {exc!r}")
    check(
        "unknown_colors 能报出有问题的成员",
        unknown_colors([weird]) == [("乱写颜色", "ansibrightwhite")],
    )


def test_shipped_configs() -> None:
    """把仓库里实际带的几份配置也过一遍，别让坏颜色藏在配置里。"""
    section("随项目发布的配置")

    from chatgroup.ui import is_known_color

    root = Path(__file__).resolve().parent.parent
    candidates = [
        root / "config.example.json",
        root / "tools" / "config.fake.json",
        root / "config.json",
    ]
    for path in candidates:
        if not path.is_file():
            check(f"{path.name} 存在", True, "（跳过，本地没有）")
            continue
        try:
            group = load_config(path)
        except ConfigError as exc:
            check(f"{path.name} 能正常加载", False, str(exc))
            continue
        bad = [(m.name, m.color) for m in group.members if not is_known_color(m.color)]
        check(f"{path.name} 里的颜色都合法", not bad, f"非法：{bad}")


def test_ensure_config_file() -> None:
    """配置自动生成只该在"用户没指定路径"时发生，而且不能抛异常。"""
    section("配置自动生成")

    from chatgroup.config import ensure_config_file

    tmp = Path(tempfile.mkdtemp())
    example = tmp / "example.json"
    example.write_text('{"members": []}', encoding="utf-8")

    nested = tmp / "sub" / "deep" / "config.json"
    check("父目录不存在时会自动建目录并复制", ensure_config_file(nested, example) and nested.is_file())
    check("目标已存在时不覆盖", ensure_config_file(nested, example) is False)

    missing_source = tmp / "nope.json"
    try:
        result = ensure_config_file(tmp / "x.json", missing_source)
        check("示例文件缺失时返回 False 而不是抛异常", result is False)
    except Exception as exc:  # noqa: BLE001
        check("示例文件缺失时返回 False 而不是抛异常", False, f"抛了 {exc!r}")


async def main() -> int:
    test_denial()
    test_reply_cleanup()
    await test_scheduling()
    await test_mention()
    await test_brake()
    await test_self_guard()
    await test_auto_chat()
    await test_clear()
    test_config()
    test_prompt_contract()
    test_style_colors()
    test_shipped_configs()
    test_ensure_config_file()

    print(f"\n{'=' * 40}")
    print(f"通过 {PASSED} 项，失败 {FAILED} 项")
    return 1 if FAILED else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
