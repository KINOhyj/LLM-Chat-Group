"""单用户 + 多 LLM 群聊核心包。

模块划分：
    message  —— 群聊消息数据结构
    config   —— config.json / .env 加载与环境变量展开
    member   —— 群成员（LLM 角色、人类 Host、Mock 角色）
    manager  —— 群聊调度引擎（谁说话、说几轮、什么时候安静下来）
    ui       —— 终端渲染（颜色、前缀、底部状态栏）
"""

from .config import ConfigError, GroupConfig, MemberConfig, load_config
from .manager import ChatManager
from .member import ChatHost, ChatMember, MockMember, build_members, build_mock_members
from .message import Message

__all__ = [
    "Message",
    "ChatMember",
    "ChatHost",
    "MockMember",
    "ChatManager",
    "GroupConfig",
    "MemberConfig",
    "ConfigError",
    "load_config",
    "build_members",
    "build_mock_members",
]

__version__ = "0.2.0"
