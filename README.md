# RealLife-QQbot

> This repository aims to implement a more realistic QQ bot using the most lightweight solution, including conversation, mood, and lifestyle, as well as interactions between bots.

**轻量化的拟真 QQ 机器人框架，让 Bot 不仅能够回复消息，还拥有自己的情绪、作息和社交互动。**

`Python` · `QQ Bot SDK` · `DeepSeek API` · `Source: V2.2.4` · `Release: 1.0-hotfix` · [MIT License](LICENSE)

## 项目简介

RealLife-QQbot 尝试在尽量精简的技术架构下，为 QQ 机器人实现更加接近真实日常生活的行为。项目不只关注单次问答，而是将对话、情绪变化、生活状态和 Bot 之间的互动纳入同一套运行逻辑，让机器人具备持续的状态和相互关联的对话体验。

项目基于 Python、QQ 官方机器人 SDK（`qq-botpy`）及 DeepSeek 兼容的 Chat Completions 接口。当前实现使用两个独立的 QQ 机器人应用，分别运行于独立进程，通过本地 JSON 文件共享群聊记忆及生活状态。无需额外部署数据库、消息队列或 Web 服务；模型推理由外部 API 完成。

**关于开源版本：** 本仓库公开机器人框架及其运行机制，不公开原版人格设定、模型提示词和随机话题文案，也不包含真实账号凭据或历史聊天数据。所有预设提示词均替换为用途说明，需要使用者自行填写。代码中的 `vanilla` / `chocola` 及 `香子兰` / `巧克力` 是当前版本保留的内部角色标识，用于路由、状态和旧版数据兼容，并不代表本仓库提供了对应角色的人格设定。

## 目录

- [1. 核心功能](#1-核心功能)
- [2. 项目结构](#2-项目结构)
- [3. 快速开始](#3-快速开始)
- [4. 自定义提示词与模型协议](#4-自定义提示词与模型协议)
- [5. 群聊、私聊及命令](#5-群聊私聊及命令)
- [6. 随机对话与作息配置](#6-随机对话与作息配置)
- [7. 数据、隐私与部署边界](#7-数据隐私与部署边界)
- [8. 故障排查](#8-故障排查)
- [9. 许可与贡献](#9-许可与贡献)

## 1. 核心功能

| 功能 | 实现方式 |
| --- | --- |
| 自然对话（Conversation） | 支持群聊 @、公屏文字、开头点名和 C2C 私聊；可引用共享群聊上下文，图片输入受共享 `/i` 开关、消息类型及模型视觉能力限制。 |
| 情绪系统（Mood） | 两个 Bot 分别维护 -100 至 100 的情感数值，由模型输出情感标签；具备数值校验、缺失分数补取机制，`/stats` 同时显示两个 Bot 的数值。 |
| 生活模拟（Lifestyle） | 模拟每天 24:00 夜间睡眠、白天随机小睡、自然醒来及被明确呼唤唤醒；夜间唤醒后连续 30 分钟没有真人群消息会重新进入睡眠。 |
| 双 Bot 互动（Bot Interaction） | 两个独立角色共享群聊记忆，通过跨进程回复协调锁控制发言顺序，能够相互接话，并在满足条件时自主开启多轮对话。 |
| 图片识别与表情过滤（Image & Face Handling） | `/i` 控制两个 Bot 共用的图片识别开关，默认关闭；过滤明确标记的 QQ 表情/贴纸，避免将其误当作普通图片。 |
| 随机话题（Random Topics） | 10 个分类、100 个可自定义子话题，支持时段权重、近期去重、话题冷却及自然发言序列。 |
| 轻量化架构（Lightweight Architecture） | 两个直接依赖、Python 多进程与异步调度、本地 JSON 持久化、跨进程文件锁、回复协调锁及模块化代码。 |

### 1.1 双 Bot 协作机制

两个 QQ 应用分别使用独立的 App ID、App Secret 和模型 API Key，由父进程统一管理；任一子进程异常退出时会停止另一进程。两个 Bot 拥有独立的情感状态，并共享群聊历史、生活状态及自主聊天任务；群聊生成和发送通过跨进程回复协调锁串行化。所有已注册文本指令均由香子兰进程统一执行，避免两个 Bot 对同一条指令重复响应。

```mermaid
flowchart TD
    M[QQ 群聊 / 私聊] <--> A[Bot A 子进程]
    M <--> B[Bot B 子进程]
    P[main.py / 父进程] --> A
    P --> B
    A <--> D[共享 JSON 状态与记忆]
    B <--> D
    A <--> L[模型 API]
    B <--> L
```

群聊回复可依据另一 Bot 的实际发言进行接话，新真人消息可淘汰旧排队请求。自主聊天区分连续同一角色发言与切换角色发言，避免将本角色上一句错误归属给另一角色。机器人群消息过滤、事件去重、多人对白检测与重试、共享文件原子写入、跨进程文件锁及回复协调锁共同支持协作流程。QQ 表情过滤只处理具有明确 QQ 表情/贴纸标记的内容，不会把普通 Unicode Emoji 或一般方括号文本误判为表情。

私聊不读取或写入共享群聊历史，但会更新当前 Bot 的情感状态。图片识别由两个 Bot 共用的 `/i` 开关控制，默认关闭；开启后，支持的 @ 群消息和 C2C 私聊图片才会提交模型，普通无 @ 公屏消息及直接点名消息仍忽略附件。程序提供 `/stats`、`/admin`、`/i`、`/r` 命令以及旧版记忆迁移功能。

## 2. 项目结构

```text
RealLife-QQbot/
├── main.py                         # 启动入口
├── VERSION                         # 开源发行版本号（1.0-hotfix）
├── .env.example                    # 环境变量模板
├── .gitignore                      # 防止提交凭据及本地数据
├── requirements.txt                # Python 第三方依赖
├── README.md
├── LICENSE                         # MIT
├── config/
│   ├── random_chat_config.json      # 自主聊天权重、轮次与去重参数
│   └── random_topics.json           # 100 个子话题模板
└── modules/
    ├── __init__.py
    ├── launcher.py                 # 双进程启动和退出管理
    ├── settings.py                 # 环境变量与运行参数
    ├── runtime.py                  # 当前进程 Bot 身份、模型凭据及人格
    ├── prompts.py                  # 全部固定提示词用途占位符
    ├── deepseek.py                 # 请求组装、模型调用、回复重试
    ├── emotion.py                  # 情感标签解析及数值校验
    ├── memory.py                   # 共享历史和持久化
    ├── file_lock.py                # 跨进程文件锁
    ├── commands.py                 # 命令注册和分发
    ├── media.py                    # 图片提取、下载与校验
    ├── logger.py                   # 日志
    ├── life/
    │   ├── __init__.py
    │   ├── scheduler.py            # 生活调度循环
    │   ├── sleep.py                # 睡眠及唤醒
    │   └── state.py                # 生活状态模型
    ├── qq/
    │   ├── __init__.py
    │   ├── client.py               # QQ 客户端及事件入口
    │   ├── routing.py              # 路由、去重、唤醒
    │   ├── chat.py                 # 消息处理与记忆提交
    │   ├── sender.py               # QQ 消息发送
    │   ├── text.py                 # 文本清理和分段
    │   ├── faces.py                # QQ 表情/贴纸识别与过滤
    │   └── compat.py               # SDK 兼容层及附件元数据兼容
    └── random_chat/
        ├── __init__.py
        ├── dialogue.py             # 自主对话生成与发送
        ├── lifecycle.py            # 自主聊天生活状态辅助
        ├── state.py                # 任务认领、轮次、提交及重试
        └── topic_selector.py       # 话题选择、时段权重及发言序列
```

`data/` 是运行时目录，默认存储 `group_context_memory.json` 及其锁文件；发行包不包含该目录的数据。

## 3. 快速开始

### 3.1 前置条件

- 建议 Python 3.11 或 3.12（代码使用 `asyncio.to_thread`，至少需要 Python 3.9）。Windows/Linux 均使用 `spawn` 多进程模式。
- 两个已创建并可登录的 QQ 机器人应用，拥有相应群聊/私聊事件和消息发送权限。全量公屏事件及主动消息是否可用取决于平台实际授权，代码兼容层不能替代授权。
- 两个 Bot 各自配置可用的模型 API Key，以及支持当前请求参数的模型服务。
- 可访问 QQ API、模型服务及图片附件地址的网络；本地项目/数据目录可写。

平台入口：[QQ 机器人开放平台](https://q.qq.com/)；[DeepSeek 开放平台](https://platform.deepseek.com/)。实际服务权限和可用模型以账号控制台为准。

### 3.2 安装依赖

从 GitHub 克隆仓库（若仓库尚未公开，需拥有访问权限），或下载并解压发行包：

```bash
git clone https://github.com/snowi259/RealLife-QQbot.git
cd RealLife-QQbot
```

以下命令均在包含 `main.py` 的项目根目录中执行。

Linux/macOS：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Windows PowerShell：

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

依赖仅为 `qq-botpy`（导入名 `botpy`）和 `requests`，其传递依赖由 pip 安装；其余模块来自 Python 标准库。项目暂未锁定依赖版本，部署成功后可用 `python -m pip freeze` 记录自己的版本。

### 3.3 配置环境变量

编辑 `.env`，填写两套独立 QQ 凭据和各自的模型 API Key。不要提交真实 `.env`。环境变量加载器内置于 `modules/settings.py`，不需要 `python-dotenv`；系统环境变量优先，支持 `KEY=value`、整行 `#` 注释、值两侧引号及 `export` 前缀。不支持多行值、变量展开或行尾注释解析。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `VANILLA_APP_ID` | 空，必填 | Bot A 的 QQ App ID |
| `VANILLA_APP_SECRET` | 空，必填 | Bot A 的 QQ App Secret |
| `CHOCOLA_APP_ID` | 空，必填 | Bot B 的 QQ App ID，不能和 A 相同 |
| `CHOCOLA_APP_SECRET` | 空，必填 | Bot B 的 QQ App Secret |
| `VANILLA_DEEPSEEK_API_KEY` | 空，必填 | Bot A 的模型 API Key |
| `CHOCOLA_DEEPSEEK_API_KEY` | 空，必填 | Bot B 的模型 API Key |
| `VANILLA_GROUP_OPENID` | 空，可选 | Bot A 的主动群发目标 OpenID |
| `CHOCOLA_GROUP_OPENID` | 空，可选 | Bot B 的主动群发目标 OpenID |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | API 基址；自动追加 `/chat/completions`，已包含则不重复追加 |
| `MODEL` | `deepseek-flash` | 当前代码默认模型名，按服务实际支持修改 |
| `ENABLE_THINKING` | `false` | `1/true/yes/on` 表示启用思考模式，其他值关闭 |
| `CONTEXT_HISTORY_LIMIT` | `20` | 发给模型的最近历史消息条数，最小 2 |
| `CONTEXT_MEMORY_FILE` | `data/group_context_memory.json` | 共享记忆路径，相对路径以项目根目录解析 |
| `LIFE_TIMEZONE_OFFSET_HOURS` | `8` | 固定 UTC 偏移，支持小数，范围 -12 至 +14 |

注意：两个 QQ 应用看到的同一个群的 OpenID 可能不同。此值不是普通 QQ 群号。留空时每个 Bot 在收到真人群消息后自动记录自己的群目标，也可从共享记忆恢复。后续接收其他群消息仍会更新目标，因此这并不是群聊白名单。

### 3.4 填写提示词

编辑 `modules/prompts.py` 及 `config/random_topics.json`。`【待填写：……】` 是用途说明，不是原始提示词。详细说明见第 4 节。然后启动：

```bash
python main.py
```

Windows 如果没有激活虚拟环境，使用：

```powershell
.\.venv\Scripts\python.exe main.py
```

两个机器人登录成功后，在已授权测试群中分别 @ 两个 Bot 验证消息收发。终端按 Ctrl+C 停止父进程及两个子进程。Linux 部署可由外部服务管理器托管，但同一份共享记忆只应有一组本程序实例运行。

## 4. 自定义提示词与模型协议

固定场景提示词集中在 `modules/prompts.py`，随机话题标题和引导内容位于 `config/random_topics.json`；运行时按原有分支追加，无需修改业务逻辑。以下只说明每个字符串的用途，不提供原版文案。

| 字符串 | 生效位置/用途 |
| --- | --- |
| `VANILLA_SYSTEM_PROMPT` | Bot A 的基础人格、语言和风格 |
| `CHOCOLA_SYSTEM_PROMPT` | Bot B 的基础人格、语言和风格 |
| `EMOTION_AXIS_RULES` | 情感数值的语义、变化与判定规则 |
| `EMOTION_RECOVERY_SYSTEM_PROMPT` | 正常回复缺少有效情感标签时的补取系统提示词 |
| `EMOTION_RECOVERY_CONTEXT_PROMPT` | 情感补取请求中角色设定、历史上下文及已生成回复的组织说明 |
| `EMOTION_RECOVERY_OUTPUT_PROMPT` | 情感补取阶段的输出格式约定 |
| `FOLLOWUP_GUIDANCE_PROMPT` | 同一轮双 Bot 回复中，第二位发言者承接第一位回复的提示词 |
| `GROUP_HISTORY_CONTEXT_PROMPT` | 群聊历史作为参考资料时的身份标注、引用边界及当前消息定位说明 |
| `GROUP_CHAT_CONTEXT_PROMPT` | 普通群聊场景的角色区分、历史上下文及单角色回复边界 |
| `AUTONOMOUS_CHAT_CONTEXT_PROMPT` | 自主聊天场景的任务定位、角色身份及单角色回复边界 |
| `SINGLE_SPEAKER_RETRY_PROMPT` | 模型输出多人对白或角色串场时，纠正为单角色回复的提示词 |
| `EMOTION_OUTPUT_PROTOCOL_PROMPT` | 正常回复时的情感数值处理及隐藏标签输出约定 |
| `ADMIN_MODE_PROMPT` | `/admin` 开启后追加的行为模式提示词 |
| `AUTONOMOUS_TASK_PROMPT` | 双 Bot 自主闲聊任务的说明及话题使用方式 |
| `AUTONOMOUS_LIFE_PROMPT` | 没有真人发言时的自主生活互动场景及行为边界 |
| `AUTONOMOUS_CONTINUATION_PROMPT` | 同一 Bot 连续发言时，承接自己上一条台词的提示词 |
| `WAKE_UP_PROMPT` | Bot 被主人从睡眠状态明确唤醒后的状态提示词 |
| `IMAGE_ONLY_USER_MESSAGE` | 仅图片消息没有正文时，传递给模型的用户消息文本 |

此外，`modules/random_chat/dialogue.py` 中缺少话题字段时使用的备用标题和引导也只是用途说明占位符，不包含原版文案。替换占位说明时使用 Python 字符串，长文本可使用三引号。当前提示词常量不使用 `{bot_name}` 这类格式化占位符。程序会自动注入角色、前一轮情感值、群聊历史 JSON、前一位 Bot 的实际回复、当前时间、话题及上一条自主对话台词等动态数据；这些数据不属于被移除的固定提示词。`<past_dialogue_json>`、`<previous_bot_reply>`、`<autonomous_task_data>`、`<previous_turn_data>`、`<previous_self_reply>`、`<role_context>`、`<turn_context>`、`<generated_reply>` 是程序生成的数据边界标记；`【用户命令】` 是 `/admin` 模式下的用户消息标记，均不是待填写的原版提示词。若修改这些数据结构，请同步检查 `modules/deepseek.py` 和 `modules/random_chat/dialogue.py`。

### 4.1 情感输出接口（不是预设提示词）

正常回复的解析器接受正文及一个整数标签，数值范围 `-100` 至 `100`。例如接口响应形状：

```text
<正文>
<emotion_score>0</emotion_score>
```

解析器从返回值提取标签，QQ 只收到正文。如果标签缺失或格式错误，程序单独请求补取分数，补取接口接受单独整数（也兼容完整数字标签）；仍失败则不更新该次分数。数值意义和变化规则需要自行写入提示词；Python 仅校验整数及范围，不内置情绪判定或正负变化限幅。

### 4.2 说话者判断

普通双 Bot 回复使用最近的 `user -> assistant` 成对记录、标准化后相同的提问以及 30 秒匹配窗口来判定是否接话。自主聊天依据 `speaker_sequence`、`last_sent_index` 与当前轮次判断上一条是否为同一 Bot：

- 同一 Bot：追加 `AUTONOMOUS_CONTINUATION_PROMPT` 和本角色上一条实际发言数据，不调用另一角色接话分支。
- 不同 Bot：使用 `FOLLOWUP_GUIDANCE_PROMPT` 接话分支，并传入另一角色的身份与实际发言。
- 首条：不追加上一条发言相关提示词。

程序会检测常见多人对白标签，截断当前角色台词之后的串场内容；若整条回复从其他说话者标签开始，则尝试重新生成，连续失败时使用安全兜底。模型最终表现仍受自定义提示词及模型能力影响。

## 5. 群聊、私聊及命令

| 场景 | 原有处理方式 |
| --- | --- |
| 群聊 @ 当前 Bot | 被动回复；明确 @ 可唤醒当前 Bot，图片仅在 `/i` 开启且模型支持时处理 |
| 开头直接点名 | 仅目标 Bot 处理，主动发送，走公屏文字路径并忽略附件 |
| 无 @、无点名 | 两个醒着的 Bot 都可回复，主动发送，只处理文字并忽略附件 |
| 睡眠中的普通群消息 | 忽略，不主动唤醒 |
| C2C 私聊 | 处理本轮文字；图片需 `/i` 开启，不读取共享群聊历史 |
| QQ 表情/贴纸 | 过滤明确标记的 QQ 表情/贴纸，不当作普通图片输入 |
| 机器人群消息 | 过滤，避免互相触发 |

| 指令 | 功能 |
| --- | --- |
| `/stats` | 一次显示香子兰和巧克力各自的情感数值 |
| `/admin` | 翻转两个 Bot 的共享无条件执行模式开关；实际行为取决于自定义提示词 |
| `/i` | 翻转两个 Bot 共用的图片识别开关；默认关闭 |
| `/i on` | 明确开启图片识别 |
| `/i off` | 明确关闭图片识别 |
| `/i status` | 查询当前图片识别状态 |
| `/r` | 群聊立即请求启动当前时间对应的随机对话；可能排队等待同步或当前轮次结束，固定夜间睡眠仍受保护 |

命令大小写不敏感；除 `/i on`、`/i off`、`/i status` 外，其余指令不接受额外参数。所有已注册指令只由香子兰执行，巧克力不会重复执行，也不会将这些指令交给模型；未知 `/xxx` 仍进入模型聊天。新增命令在 `modules/commands.py` 使用 `@command_router.register` 注册异步处理函数。

**安全注意：** `/admin`、`/i` 和 `/r` 均没有内置用户身份鉴权或群白名单；能够向 Bot 发送相应指令的用户可能切换共享模式或图片识别状态；在群聊中还可能启动自主聊天。公开群部署前，应自行增加授权检查、群隔离及限流；提示词不能代替代码级权限控制。指令虽然统一由香子兰执行并有事件去重，但这不等于权限控制。

## 6. 随机对话与作息配置

`config/random_topics.json` 保留 10 类、100 个子话题的结构、唯一 ID、时段标签及启用状态；所有 `title` 和 `prompt_hint` 均为用途占位。可填写或新增条目，分类 ID 与 `topic_weights` 对应。

| 字段 | 用途 |
| --- | --- |
| `category_id` / `name` | 分类 ID / 展示名称 |
| `subtopic_id` | 全局唯一的子话题 ID，用于去重 |
| `title` | 子话题标题，非空 |
| `prompt_hint` | 自定义话题引导，非空 |
| `time_tags` | 适配时段，`any` 表示通用 |
| `requires_history` | 是否追加历史相关提示词 |
| `enabled` | 是否参与候选 |

`config/random_chat_config.json` 保存原版调度配置：

- `message_count`：3–10 条台词及对应权重。
- `dedup`：按 `subtopic_id` 去重，最近 8 轮或 24 小时内使用过的话题不再选择；无候选时跳过。
- `topic_weights`、`subtopic_weights`：分类及细分话题权重。
- `time_adjustment`：按当地时段与匹配标签调整权重。
- `dialogue`：`natural` 发言顺序，最多连续同一说话者 2 条；当前代码直接使用 `max_consecutive_same_speaker` 生成序列，设为 1 可严格交替，`turn_mode` 字段保留但未参与分支选择。

`requires_history` 只控制提示词附加，不会按历史是否存在过滤选题。

其他作息与运行参数位于 `modules/settings.py`：固定 24:00（次日 00:00）进入夜间睡眠，夜间休息 7–9 小时；白天清醒 45–120 分钟后可能随机小睡 15–45 分钟。只有明确 @ 或直接点名才会唤醒睡眠中的 Bot；夜间被明确唤醒后先临时清醒 30 分钟，期间真人群消息会顺延清醒窗口，最后一条真人群消息后连续 30 分钟无人发言便重新进入夜间睡眠。自动自主聊天只允许在本地时间 08:00–24:00 启动，需主人至少 30 分钟没有群聊发言，且两个 Bot 均在线、已同步群发送目标并且不处于固定夜间睡眠；自动抽取概率约每分钟 5%，受冷却和话题去重限制。台词间隔 3–6 秒，轮次结束冷却 30–60 分钟。活跃任务优先于白天小睡，真人新消息可取消尚未发送的任务。手动 `/r` 绕过通常的空闲时间、随机概率及普通冷却，但仍受固定夜间睡眠、Bot 在线状态、群发送目标和话题可用性等条件限制。

## 7. 数据、隐私与部署边界

共享文件 `data/group_context_memory.json` 保存完整群聊文本、两角色分数、管理模式开关、图片识别开关、生活状态、各 Bot 的群 OpenID 和自主话题历史等。发送给模型的历史仅取最近 `CONTEXT_HISTORY_LIMIT` 条。图片内容仅在当次请求中保留，历史只保存图片文字标记。当前 QQ SDK 及 HTTP 错误和程序日志可能含原始聊天文本、消息 ID 或响应数据，发布前请清理日志。

- 原架构是单群共享记忆：所有收到的群消息可能写入同一历史，最近接收的群会更新主动发送目标。不要直接用于多租户/多群隐私隔离场景。
- 聊天内容及当轮图片可能发送至模型 API 服务，请取得必要授权并告知参与者。
- 默认每次最多 3 张图，每张 8 MiB，支持 JPEG/PNG/GIF/WebP；下载限制 HTTP(S)、公网解析、标准端口、重定向及大小，非完整网络安全沙箱。生产部署宜加受控出口、域名允许列表等保护。
- 程序不内置服务端密钥托管、访问鉴权、日志脱敏或数据加密。不要上传 `.env`、`data/`、日志或备份；自定义记忆路径若在默认 `data/` 之外，须另外加入 `.gitignore`。
- 旧版共享文件支持自动迁移，但可能含旧聊天与未完成任务中的原版话题内容。开源发布必须用全新数据目录，不分发旧数据。实际升级前停机备份。

## 8. 故障排查

| 现象 | 检查项 |
| --- | --- |
| `No module named 'botpy'` | 使用运行程序的同一 Python 安装 `qq-botpy` |
| 启动提示缺少配置 | `.env` 位于 `main.py` 同目录；六个必填值非空，两个 App ID 不同 |
| 模型 HTTP 401/403 | API Key、服务权限、基址 |
| 模型 HTTP 400/404 | 模型名称、`/chat/completions` 路径、`thinking`、`max_tokens` 等参数兼容性 |
| 回复不符合人格/情感分数不更新 | 自定义提示词是否已填写，标签和整数格式是否符合第 4 节 |
| 能 @ 回复但不能公屏回复 | QQ 全量群事件和主动消息权限是否开启 |
| 图片不能识别 | 先用 `/i status` 检查开关，默认关闭，可用 `/i on` 开启；确认使用 @ 当前 Bot 或 C2C 私聊路径（普通无 @ 公屏及直接点名消息忽略附件），并检查图片格式、大小及模型视觉输入支持 |
| `/r` 不启动 | 两 Bot 均在线、各自群 OpenID、固定夜间休息、话题启用状态及去重冷却 |
| 共享记忆异常 | 检查路径写权限、锁及 JSON 格式；先停止两个子进程并备份，不要直接覆盖异常文件 |

可先运行 `python -m compileall -q main.py modules` 检查语法；修改话题 JSON 后使用 `python -m json.tool config/random_topics.json` 和 `python -m json.tool config/random_chat_config.json` 校验格式。实际登录及主动发言需要在授权环境中联调。

## 9. 许可与贡献

### License

RealLife-QQbot 源代码采用 [MIT License](LICENSE)，允许使用、修改、分发和商业使用，保留版权声明与许可文本即可。第三方 SDK、服务条款、角色名称及相关知识产权不因本项目的 MIT 许可而获得授权。完整许可条款及版权声明见仓库根目录的 `LICENSE` 文件。

### Contributing

欢迎通过 Issue 和 Pull Request 提交缺陷修复、模块改进及文档完善。请勿提交真实密钥、私人提示词、用户对话或运行数据。报告问题时请提供已脱敏的错误信息、Python/依赖版本和最小复现步骤。

---

RealLife-QQbot — Conversation, Mood, Lifestyle & Bot Interaction.
