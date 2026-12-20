# LLMChatGroup

单用户 + 多 LLM 的终端群聊。群里几个不同厂商的模型各自读一遍历史，**自己决定要不要开口**。

你可以主动抛话题，也可以什么都不做——群聊安静一阵之后，成员会自己找话说。不是"轮流念稿"，也不是"你不问他们就不吭声"。

唯一的硬规则：**历史里最后一条如果是某个成员自己说的，他就不许再说话**，不自己接自己。

## 快速开始

环境已经准备好了（`.condavenv`，Python 3.12 + openai + prompt_toolkit）。如果你换了机器：

```bash
pip install -r requirements.txt
```

### 1. 先不花钱跑一遍

不需要任何 API Key，用本地假模型把整条链路跑通：

```bash
python main.py --mock
```

或者只发一条消息看看效果：

```bash
python main.py --mock --once "大家好，这个项目该怎么往下做？"
```

### 2. 接真实模型

```bash
cp config.example.json config.json   # 或者直接跑一次 main.py，它会自动帮你复制
cp .env.example .env                 # 把 Key 填进去
python main.py
```

`config.json` 里 `api_key` 写 `${DEEPSEEK_API_KEY}`，真实值放 `.env`，这样 Key 不会跟着代码跑进 git。

## 项目结构

```
main.py                     CLI 入口：参数解析、命令分发、交互循环
chatgroup/
  message.py                消息数据结构
  config.py                 config.json / .env 加载，${ENV} 展开与校验
  member.py                 群成员：ChatMember / ChatHost / MockMember + 提示词模板
  manager.py                群聊调度引擎
  ui.py                     终端渲染：颜色、前缀、底部状态栏
tools/
  fake_openai_server.py     假的 OpenAI 兼容服务，验证真实调用链路但不花钱
  config.fake.json          配合上面这个假服务用的配置
  selftest.py               不依赖网络的自检脚本（69 项）
config.example.json         配置模板
```

## 命令

| 命令 | 作用 |
| --- | --- |
| `/help` | 显示帮助 |
| `/members` | 看看群里都有谁、用的什么模型 |
| `/history 20` | 查看最近 20 条消息（默认 10） |
| `/rounds 2` | 查看或设置连续对话轮数上限 |
| `/auto` | 查看或开关成员自发发言（`/auto on` / `/auto off`） |
| `/tick` | 立刻让大家自由发言一次，不用等倒计时 |
| `/clear` | 清空历史，所有人集体失忆 |
| `/quit` | 退出（Ctrl-D 也行） |

其它任何输入都当成你的发言，直接发到群里。输入 `/` 会有命令补全。

## 调度原理

这是这个项目唯一有点意思的地方。

**普通轮次**——你开口之后：

```
你说话
  │
  ├─ 第 1 轮：所有人拿到【同一份历史快照】，并发判断要不要说话
  │            小深："我觉得……"      小豆："同意！"       小问：无需回答
  │
  ├─ 第 2 轮：把上一轮的发言当作新输入，再来一次
  │            小深："补一句……"      小豆：无需回答       小问：无需回答
  │
  └─ 第 3 轮：没人接话 → 这一波聊完了，把话头还给你
```

**自发发言**——你不说话的时候：

```
群聊安静 idle_interval 秒
  │
  ├─ 触发一波：所有人再判断一次，这次允许主动起话题
  │            小深："安静了这么久，我抛个问题……"   小豆/小问：无需回答
  │
  ├─ 有人接话 → 这一波继续连聊（最多 max_rounds 轮），下次照常检查
  │
  └─ 没人接话 → 等待时间 × idle_backoff 退避，话题自然冷却
                用完 idle_max_rounds 波 → 休眠，直到你再开口
```

四个关键设计：

**同一份历史快照。** 如果让快的模型先说完、慢的再看到，同一轮里大家读到的上下文就不一样了，输出顺序会随网络抖动而变。快照 + 到达即追加，兼顾公平和真实感。

**deny_words 哨兵。** 每个成员的提示词里写死："决定不发言时，回复必须只有『无需回答』四个字"。引擎拿到这个值就当作"弃权"，不记入历史、不显示。判定逻辑容忍 `无需回答。`、`（无需回答）` 这类变体，但不会误伤"我觉得无需回答这个问题"这种真的在发表观点的句子。

**"最后一条是自己说的就闭嘴"** 是唯一的硬规则，在本地短路执行——**连 API 都不调**。省 token，也从根上杜绝了模型自问自答刷屏。它替代了"只有新增消息全是自己说的才闭嘴"那种更松的判定：只要你刚说完，就轮不到你接自己的话。

**两道刹车。** 普通轮次由 `max_rounds` 限每波轮数；自发发言再加 `idle_max_rounds` 限总波数、`idle_backoff` 让话题冷却。两个模型互相捧哏能聊到天荒地老，这三层叠起来才能保证账单不失控。

另外每个成员自己记"我看到第几条了"，普通轮次里只处理新增消息，不会把整段历史反复重读。

## 配置字段

群级（顶层）：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `host_name` | `"Host"` | 你显示成什么名字 |
| `deny_words` | `"无需回答"` | 成员弃权时的哨兵值 |
| `max_rounds` | `3` | 一波讨论最多连聊几轮 |
| `max_history` | `60` | 喂给模型的历史条数（防止上下文无限膨胀） |
| `reply_timeout` | `90` | 单个成员单轮响应超时（秒） |
| `use_color` | `true` | 是否彩色输出 |
| `auto_chat` | `true` | 是否允许成员自发发言 |
| `idle_interval` | `20` | 安静多少秒后触发一波自发发言 |
| `idle_max_rounds` | `2` | 一次安静期最多自发几波，用完休眠到你开口 |
| `idle_backoff` | `2` | 没人接话时等待时间的递增倍率 |
| `idle_max_interval` | `300` | 退避后的等待时间上限（秒） |

成员级（`members[]`）：

| 字段 | 说明 |
| --- | --- |
| `name` | 成员名（唯一，会和 `host_name` 冲突检查） |
| `kind` | `openai`（任何 OpenAI 兼容接口）或 `mock`（本地假模型） |
| `base_url` | 接口地址，如 `https://api.deepseek.com` |
| `model` | 模型名，如 `deepseek-chat` |
| `api_key` | 支持 `${ENV_VAR}` / `env:ENV_VAR` |
| `color` | `cyan` / `yellow` / `magenta` / `bright_blue` … |
| `persona` | 角色设定，会写进系统提示词，决定说话风格和主动程度 |
| `enabled` | `false` 就不进群 |
| `deny_words` | 覆盖群级配置 |
| `system_prompt` | 直接覆盖整个系统提示词（高级用法） |
| `max_tokens` | 单次回复上限，默认 200 |
| `temperature` | 采样温度 |
| `params` | 透传给 API 的额外参数，如 `{"top_p": 0.9}` |

接任何 OpenAI 兼容服务只要改 `base_url` + `model`：通义千问（DashScope 兼容模式）、Kimi、智谱、本地 Ollama 都可以。

## 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--config PATH` | 配置文件路径，默认 `./config.json` |
| `--mock` | 用本地假模型跑，不需要 API Key |
| `--once "文本"` | 只发一条消息，跑完退出 |
| `--max-rounds N` | 覆盖每波连聊轮数 |
| `--no-auto` | 关掉成员自发发言 |
| `--idle-interval SEC` | 覆盖安静触发时间 |
| `--idle-max N` | 一次安静期最多自发几波，`0` 等于关闭 |
| `--no-color` | 关掉颜色输出 |

## 验证

```bash
# 逻辑自检，不联网（69 项）
python tools/selftest.py

# 真实调用链路验证（用假服务，不花钱）
python tools/fake_openai_server.py --port 8321
python main.py --config tools/config.fake.json
```

`tools/config.fake.json` 把 `idle_interval` 压到 5 秒，方便你十几秒内就看到自发发言真的发生了。

## 常见问题

**`No Windows console found. Are you running cmd.exe?`**
`prompt_toolkit` 需要真实终端，管道 / 重定向 / 部分 Git Bash 环境下会报这个。程序会自动降级成朴素输入模式，功能不受影响，只是没有底部状态栏。想要完整体验就用 cmd.exe、PowerShell 或 Windows Terminal。

**自发发言太吵 / 太烧钱**
三道刹车都能调：`idle_max_rounds: 1` 就只自发一波；`idle_interval: 120` 让它两分钟才检查一次；`auto_chat: false` 或者 `--no-auto` 直接关掉。运行中敲 `/auto off` 也行。留意一下真实开销：每波最多 `max_rounds × 成员数` 次调用，`idle_max_rounds` 是波数上限——默认配置最坏情况约 18 次调用，大多数会返回"无需回答"，但也是要计费的。

**模型一直说"无需回答"或者一直抢话**
调 `persona`。提示词里给的性格越具体（"只关心性能问题，别的话题一律不插嘴"），行为越可控。自发发言的频率主要看 `idle_interval` 和 `idle_max_rounds`。

**模型开始自己跟自己说话**
不该发生——"最后一条是自己说的就闭嘴"是本地强制的，连 API 都不会调。真出现了请提 issue 并附上 `tools/selftest.py` 的输出。

**颜色写错了会怎样**
不会崩。成员写了不认识的颜色，程序会打一行警告并退回默认色，同时在警告里列出所有可用颜色名：

```
! 成员「甲」的颜色 'rainbow' 不认识，已退回默认色。可用：black、blue、bright_black、…
```

可用值：`black` `red` `green` `yellow` `blue` `magenta` `cyan` `white` `gray` `grey` `purple` `teal` `brown` `turquoise` `fuchsia` `light_gray` `dark_gray`，以及 `bright_` 前缀的那一批。也可以直接写 prompt_toolkit 原生名（`ansired`、`ansibrightblue`…）。

⚠️ **有个反直觉的地方**：prompt_toolkit 的调色板里**没有 `ansibrightwhite`**——它的"亮白"叫 `ansiwhite`，`ansigray` 才是常规白。所以配置里请写 `bright_white` 或 `white`，别写 `ansibrightwhite`。`tools/selftest.py` 里有一条专门盯这个的回归测试。

**`deepseek-flash` 是什么模型？**
不存在。DeepSeek 官方只有 `deepseek-chat` 和 `deepseek-reasoner`。

**想加人**
往 `config.json` 的 `members` 里再塞一段就行，记得 `name` 别重复，`color` 挑个没被占用的。
