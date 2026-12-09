# RealLife-QQbot

> This repository aims to implement a more realistic QQ bot using the most lightweight solution, including conversation, mood, and lifestyle, as well as interactions between bots.

**轻量化的拟真 QQ 机器人框架，让 Bot 不仅能够回复消息，还拥有自己的情绪、作息和社交互动。**

`Python` · `QQ Bot SDK` · `DeepSeek API` · `Atomic Memory & Lifestyle Update` · `Release: 2.0` · [AGPL-3.0](LICENSE)

## 项目简介

RealLife-QQbot 尝试在尽量精简的技术架构下，为 QQ 机器人实现更加接近真实日常生活的行为。项目不只关注单次问答，而是将对话、情绪变化、生活状态和 Bot 之间的互动纳入同一套运行逻辑，让机器人具备持续的状态和相互关联的对话体验。

项目基于 Python、QQ 官方机器人 SDK（`qq-botpy`）及 DeepSeek 兼容的 Chat Completions 接口。当前实现使用两个独立的 QQ 机器人应用，分别运行于独立进程，通过本地 JSON 文件共享群聊历史及生活状态，并可启用独立的 SQLite 长期记忆库。SQLite 使用 Python 标准库，不需要部署外部数据库、向量数据库、消息队列或 Web 服务；模型推理由外部 API 完成。

**关于开源版本：** 本仓库公开机器人框架及其运行机制，不公开原版人格设定、模型提示词和随机话题文案，也不包含真实账号凭据或历史聊天数据。所有预设提示词均替换为用途说明，需要使用者自行填写。代码中的 `vanilla` / `chocola` 及 `香子兰` / `巧克力` 是当前版本保留的内部角色标识，用于路由、状态和旧版数据兼容，并不代表本仓库提供了对应角色的人格设定。

**本次更新：** 基于 2026-12-09 的新版源码，复用并适配 LivingMemory 原子记忆、生命周期及检索设计，使用 SQLite v6、FTS5/BM25 与 RRF；增加持久化历史处理位置、重启补提取、严格函数回复及摘要综合、模型自主发言选择、作息事件和自定义话题。模型接口收敛为 DeepSeek。自 2.0 起采用 AGPL-3.0，见第 9 节及 [NOTICE](NOTICE.md)。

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
| 情绪系统（Mood） | 两个 Bot 分别维护 -100 至 100 的情感数值，由模型通过严格函数输出独立整数；具备结构与范围校验及一次完整回复重试，`/stats` 同时显示两个 Bot 的数值。 |
| 生活模拟（Lifestyle） | 模拟每天 24:00 夜间睡眠、白天随机小睡、自然醒来及被明确呼唤唤醒；夜间唤醒后连续 30 分钟没有真人群消息会重新进入睡眠。 |
| 双 Bot 互动（Bot Interaction） | 两个独立角色共享群聊记忆，通过跨进程回复协调锁控制发言顺序，能够相互接话，并在满足条件时自主开启多轮对话。 |
| 图片识别与表情过滤（Image & Face Handling） | `/i` 控制两个 Bot 共用的图片识别开关，默认关闭；过滤明确标记的 QQ 表情/贴纸，避免将其误当作普通图片。 |
| 随机话题（Random Topics） | 12 个分类、120 个可自定义子话题，支持时段权重、近期去重、话题冷却及自然发言序列。 |
| 长期记忆（Long-term Memory） | 独立进程批量提取、SQLite 证据与记忆存储、事件与原子事实双层结构、FTS5/BM25 + RRF、证据关系、生命周期与事件摘要综合。 |
| 缓存与预算（Cache & Budget） | 稳定提示前缀、实际 API 缓存统计、已知模型的输入预算控制；不自行缓存模型回复。 |
| 轻量化架构（Lightweight Architecture） | 两个直接依赖、Python 多进程与异步调度、本地 JSON 与 SQLite、跨进程文件锁、回复协调锁及模块化代码。 |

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
    P --> W[独立记忆进程 可选]
    D --> W
    W <--> ML[记忆模型 API]
    W --> S[SQLite 长期记忆]
    S --> A
    S --> B
```

群聊回复可依据另一 Bot 的实际发言进行接话，新真人消息可淘汰旧排队请求。自主聊天区分连续同一角色发言与切换角色发言，避免将本角色上一句错误归属给另一角色。机器人群消息过滤、事件去重、多人对白检测与重试、共享文件原子写入、跨进程文件锁及回复协调锁共同支持协作流程。QQ 表情过滤只处理具有明确 QQ 表情/贴纸标记的内容，不会把普通 Unicode Emoji 或一般方括号文本误判为表情。

私聊不读取或写入共享群聊历史，但会更新当前 Bot 的情感状态。图片识别由两个 Bot 共用的 `/i` 开关控制，默认关闭；开启后，支持的 @ 群消息和 C2C 私聊图片才会提交模型，普通无 @ 公屏消息及直接点名消息仍忽略附件。程序提供 `/stats`、`/admin`、`/i`、`/r` 命令以及历史 JSON 兼容读取（不迁移旧版长期记忆数据库）。

普通群聊与自主聊天共用回复协调槽位，按发送结果提交历史；读取最新历史失败时不使用旧快照继续生成。记忆进程不占用 Bot 回复锁进行模型请求，记忆整理失败不会直接关闭两 Bot。

## 2. 项目结构

```text
RealLife-QQbot/
├── main.py                         # 启动入口
├── VERSION                         # 开源发行版本号（2.0）
├── .env.example                    # 环境变量模板
├── .gitignore                      # 防止提交凭据及本地数据
├── requirements.txt                # Python 第三方依赖
├── README.md
├── LICENSE                         # AGPL-3.0
├── NOTICE.md                       # 上游及修改声明
├── LICENSES/                       # 历史 MIT 许可声明
├── RELEASE_UPDATE.md               # 发行说明
├── config/
│   ├── random_chat_config.json      # 自主聊天权重、轮次与去重参数
│   └── random_topics.json           # 120 个子话题模板
└── modules/
    ├── __init__.py
    ├── launcher.py                 # 双进程启动和退出管理
    ├── settings.py                 # 环境变量与运行参数
    ├── runtime.py                  # 当前进程 Bot 身份、模型凭据及人格
    ├── prompts.py                  # 全部固定提示词用途占位符
    ├── deepseek.py                 # 请求组装、模型调用、回复重试
    ├── emotion.py                  # 情感整数校验与重大事件标记
    ├── memory.py                   # 共享历史和持久化
    ├── file_lock.py                # 跨进程文件锁
    ├── commands.py                 # 命令注册和分发
    ├── media.py                    # 图片提取、下载与校验
    ├── logger.py                   # 日志
    ├── api/
    │   └── client.py               # DeepSeek 请求与严格函数输出
    ├── cache/
    │   ├── prefix.py               # 稳定提示前缀统计
    │   └── statistics.py           # API 实际 Token / 缓存用量统计
    ├── context/
    │   ├── budget.py               # 输入预算估算
    │   └── builder.py              # 长期记忆读取与注入
    ├── memory_bank/
    │   ├── schema.py               # SQLite v6 表结构与版本校验
    │   ├── storage.py              # 证据、记忆、摘要与批次事务
    │   ├── extractor.py            # 独立模型提取请求
    │   ├── atoms.py                # 原子类型、TTL 与时间衰减
    │   ├── lifecycle.py            # 强化、休眠、遗忘与清理
    │   ├── retrieval.py            # 混合检索
    │   ├── temporal.py             # 事件日期与对话日期
    │   ├── scheduler.py            # 独立记忆进程
    │   └── maintenance.py          # 旧维护命令兼容入口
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
    │   ├── coordination.py         # 回复槽位、取消与发送失败协调
    │   ├── faces.py                # QQ 表情/贴纸识别与过滤
    │   └── compat.py               # SDK 兼容层及附件元数据兼容
    └── random_chat/
        ├── __init__.py
        ├── dialogue.py             # 自主对话生成与发送
        ├── lifecycle.py            # 自主聊天生活状态辅助
        ├── state.py                # 任务认领、轮次、提交及重试
        └── topic_selector.py       # 话题选择、时段权重及发言序列
```

`data/` 是运行时目录，默认存储 `group_context_memory.json`、`group_context_memory.json.recovery.bak`、`memory_bank.sqlite3`（启用记忆时）及相关锁和 SQLite WAL/SHM 文件；发行包不包含运行数据。

## 3. 快速开始

### 3.1 前置条件

- 建议 Python 3.11 或 3.12（代码使用 `asyncio.to_thread`，至少需要 Python 3.9）。Windows/Linux 均使用 `spawn` 多进程模式。
- 两个已创建并可登录的 QQ 机器人应用，拥有相应群聊/私聊事件和消息发送权限。全量公屏事件及主动消息是否可用取决于平台实际授权，代码兼容层不能替代授权。
- 两个 Bot 各自配置可用的模型 API Key，以及支持当前请求参数的模型服务。启用长期记忆提取还需配置 `MEMORY_API_KEY`；可使用独立模型或同一模型的独立 Key。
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
| `VANILLA_APP_ID` | 空 | Bot A 的 QQ App ID |
| `VANILLA_APP_SECRET` | 空 | Bot A 的 QQ App Secret |
| `CHOCOLA_APP_ID` | 空 | Bot B 的 QQ App ID，不能和 A 相同 |
| `CHOCOLA_APP_SECRET` | 空 | Bot B 的 QQ App Secret |
| `VANILLA_DEEPSEEK_API_KEY` | 空 | Bot A 的模型 API Key |
| `CHOCOLA_DEEPSEEK_API_KEY` | 空 | Bot B 的模型 API Key |
| `VANILLA_GROUP_OPENID` | 空 | Bot A 的主动群发目标 OpenID（可选） |
| `CHOCOLA_GROUP_OPENID` | 空 | Bot B 的主动群发目标 OpenID（可选） |
| `MODEL` | `deepseek-chat` | 聊天模型名，按实际 API 支持配置 |
| `CACHE_ENABLED` | `true` | 稳定前缀与缓存统计 |
| `CONTEXT_HISTORY_LIMIT` | `20` | 最近短期历史消息条数，最小 2 |
| `CONTEXT_MEMORY_FILE` | `data/group_context_memory.json` | 共享历史 JSON |
| `LIFE_TIMEZONE_OFFSET_HOURS` | `8` | 固定 UTC 偏移，-12 至 +14 |
| `MEMORY_ENABLED` | `true` | 是否启用长期记忆；占位提示词未配置时建议 false |
| `MEMORY_API_KEY` | 空 | 独立记忆模型密钥 |
| `MEMORY_MODEL` | `deepseek-flash` | same 或空使用 MODEL |
| `MEMORY_DATABASE_FILE` | `data/memory_bank.sqlite3` | 独立 SQLite v6 路径 |
| `MEMORY_EXTRACT_BATCH_SIZE` | `30` | 新历史每批记录数，最小 1 |
| `MEMORY_RETRIEVAL_LIMIT` | `5` | 召回上限 1–5 |
| `QQBOT_LOG_RETENTION_DAYS` | `30` | 日志保留天数，0 的行为见 logger.py |

聊天使用固定 `https://api.deepseek.com/beta/chat/completions` 严格函数接口；普通记忆提取使用官方普通接口，摘要综合使用严格函数接口。非思考模式由程序控制，不再读取 `API_BASE_URL`、`API_PROVIDER`、`ENABLE_THINKING` 等旧变量。支持的模型名单以 `modules/api/client.py` 为准；旧模型名是否仍可调用取决于 API 服务。

注意：两个 QQ 应用看到的同一个群的 OpenID 可能不同。此值不是普通 QQ 群号。留空时每个 Bot 在收到真人群消息后自动记录自己的群目标，也可从共享记忆恢复。后续接收其他群消息仍会更新目标，因此这并不是群聊白名单。

### 3.4 填写提示词

编辑 `modules/prompts.py` 及 `config/random_topics.json`。`【待填写：……】` 是用途说明，不是原始提示词。详细说明见第 4 节。长期记忆还需填写提取与注入提示词，输出协议见 4.3；尚未配置时建议先设 `MEMORY_ENABLED=false`，待准备好后再启用。然后启动：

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
| `VANILLA_SYSTEM_PROMPT` | Bot A 基础人格和语言风格 |
| `CHOCOLA_SYSTEM_PROMPT` | Bot B 基础人格和语言风格 |
| `EMOTION_AXIS_RULES` | 情感数轴含义与判定规则 |
| `ADMIN_MODE_PROMPT` | 共享管理模式行为 |
| `FOLLOWUP_GUIDANCE_PROMPT` | 同轮第二位 Bot 接话说明 |
| `IMAGE_ONLY_USER_MESSAGE` | 仅图片消息的默认模型输入 |
| `GROUP_HISTORY_CONTEXT_PROMPT` | 群聊历史引用和身份边界 |
| `EMOTION_OUTPUT_PROTOCOL_PROMPT` | 严格回复函数及情感输出说明 |
| `PARTICIPATION_OUTPUT_PROMPT` | 可选参与 should_reply 字段含义 |
| `AUTONOMOUS_OUTPUT_PROMPT` | 自主聊天 continue_dialogue 和 next_speaker 字段含义 |
| `GROUP_CHAT_CONTEXT_PROMPT` | 普通群聊角色及回复边界 |
| `AUTONOMOUS_CHAT_CONTEXT_PROMPT` | 自主聊天角色及回复边界 |
| `PARTICIPATION_PROMPT` | 可选参与判断说明 |
| `SINGLE_SPEAKER_RETRY_PROMPT` | 结构或单人台词校验失败时的纠错 |
| `EMOTION_OUTPUT_REMINDER_PROMPT` | 本轮严格输出及情感字段提醒 |
| `AUTONOMOUS_OUTPUT_REMINDER_PROMPT` | 自主聊天字段输出提醒 |
| `PARTICIPATION_OUTPUT_REMINDER_PROMPT` | 可选参与字段输出提醒 |
| `MEMORY_SEMANTICS_PROMPT` | 记忆保真、主客体、来源与语义一致性规则 |
| `MEMORY_COMPRESSION_PROMPT` | 事件摘要综合和原子覆盖检查规则 |
| `MEMORY_EXTRACTION_PROMPT` | 事件和原子提取、更新、纠正、证据、日期及 JSON 输出协议 |
| `MEMORY_RETRY_PROMPT` | 记忆输出校验失败后的重新提取说明 |
| `MEMORY_INJECTION_PROMPT` | 事件摘要和原子事实引用、证据边界 |
| `LIFE_STATUS_PROMPT` | 实时生活状态数据的使用说明 |
| `WAKE_UP_PROMPT` | 真人明确唤醒后的状态和回复 |
| `BANTER_FALLBACK_TOPIC_TITLE` | 缺少话题时的备用标题 |
| `BANTER_FALLBACK_TOPIC_PROMPT` | 缺少话题时的备用引导 |
| `NAP_START_TASK_PROMPT` | 小睡前交流任务 |
| `NAP_WAKE_TASK_PROMPT` | 自然睡醒任务 |
| `AUTONOMOUS_MANUAL_TASK_PROMPT` | 手动触发交流任务 |
| `BEDTIME_TASK_PROMPT` | 夜间睡前交流任务 |
| `MORNING_TASK_PROMPT` | 早晨起床交流任务 |
| `AUTONOMOUS_AUTO_TASK_PROMPT` | 自动自主聊天任务 |
| `AUTONOMOUS_TASK_PROMPT` | 自主聊天话题与回复边界 |
| `AUTONOMOUS_LIFE_PROMPT` | 自主生活交流行为边界 |
| `AUTONOMOUS_HISTORY_PROMPT` | 需要历史的自主话题资料使用 |
| `AUTONOMOUS_END_PROMPT` | 自主结束意愿与双方参与约束 |
| `AUTONOMOUS_HANDOFF_PROMPT` | 自主发言交接与连续发言约束 |
| `NAP_LIFE_PROMPT` | 小睡生活事件的回复边界 |
| `NAP_WAKE_PROMPT` | 自然小睡醒来时的回复 |
| `NAP_PREPARE_PROMPT` | 小睡者第一句准备入睡 |
| `NAP_CLOSE_PROMPT` | 小睡者收尾准备入睡 |
| `NAP_PARTNER_PROMPT` | 同伴准备小睡时的回应 |
| `NAP_TURN_PROMPT` | 小睡交流轮次与输出要求 |
| `NAP_CALL_PARTNER_PROMPT` | 自主聊天开始时叫醒同伴 |
| `NAP_CALLED_PROMPT` | 被同伴叫醒时的回应 |
| `AUTONOMOUS_CONTINUATION_PROMPT` | 同一 Bot 连续发言时的衔接 |
| `MEMORY_TOPIC_TITLE` | 长期记忆来源话题标题 |
| `MEMORY_TOPIC_PROMPT` | 长期记忆来源的话题引导 |
| `CONTINUATION_TOPIC_TITLE` | 近期对话延续来源话题标题 |
| `CONTINUATION_TOPIC_PROMPT` | 近期对话延续来源的话题引导 |
| `FREE_TOPIC_TITLE` | 自由交流来源话题标题 |
| `FREE_TOPIC_PROMPT` | 自由交流来源的话题引导 |
| `NAP_START_TOPIC_TITLE` | 小睡前话题标题 |
| `NAP_WAKE_TOPIC_TITLE` | 小睡醒来话题标题 |
| `REPLY_FIELD_DESCRIPTION` | 严格函数 reply 字段说明 |
| `EMOTION_FIELD_DESCRIPTION` | 严格函数 emotion_score 字段说明 |
| `PARTICIPATION_FIELD_DESCRIPTION` | 严格函数 should_reply 字段说明 |
| `NEXT_SPEAKER_FIELD_DESCRIPTION` | 严格函数 next_speaker 字段说明 |
| `CONTINUE_FIELD_DESCRIPTION` | 严格函数 continue_dialogue 字段说明 |
| `REPLY_TOOL_DESCRIPTION` | 严格回复函数用途说明 |
| `SUMMARY_TOOL_DESCRIPTION` | 摘要综合函数用途说明 |

替换占位说明时使用 Python 字符串，可用三引号。严格工具的 description 也需要填写；函数名、字段名、类型、枚举和解析器不应随意修改。历史 JSON、角色名、分数、话题、时间、轮次、当前状态与上一句发言是动态数据。`<past_dialogue_json>`、`【相关事件与原子事实】`、`【本轮选定话题】`、`【话题引导】`、`【当前时间】`、`你自己刚刚说：`、`另一只猫娘刚刚说：` 与 `【用户命令】` 是数据边界或程序匹配标签，保留。

### 4.1 情感输出接口（不是预设提示词）

聊天接口强制调用 `submit_character_reply`，读取唯一的 `tool_calls` 函数 JSON 参数。普通回复示例：

```json
{"reply":"示例台词","emotion_score":0}
```

可选参与时额外必填 `should_reply`（布尔值；false 时 reply 为空）。自主聊天额外必填 `continue_dialogue`（布尔值）、`next_speaker`（`self` 或 `partner`）。不允许额外字段、重复 JSON 键或越界分数。`emotion_score` 为 -100 至 100 的整数，QQ 只收到有效台词。无效结构或多人串场整条重试一次，失败不发送原始 JSON，不再额外调用模型补取情感。

重大情感变化仍以正向差值 ≥25、负向差值 ≤-30、向上跨越 +60 或向下跨越 -80 为条件；群聊/自主记录标记 `important: true`，不保存差值。

### 4.2 说话者判断

普通双 Bot 回复使用最近的 `user -> assistant` 成对记录、标准化后相同的提问以及 30 秒匹配窗口来判定是否接话。自主聊天依据 `speaker_sequence`、`last_sent_index` 与当前轮次判断上一条是否为同一 Bot：

- 同一 Bot：追加 `AUTONOMOUS_CONTINUATION_PROMPT` 和本角色上一条实际发言数据，不调用另一角色接话分支。
- 不同 Bot：使用 `FOLLOWUP_GUIDANCE_PROMPT` 接话分支，并传入另一角色的身份与实际发言。
- 首条：不追加上一条发言相关提示词。

程序检测常见多人对白标签，遇到串场或结构无效会完整重试一次；不再截取台词后复用已失去对应关系的分数。普通公屏仅提及一个完整角色名称但非明确呼唤时，可由模型决定是否参与。

### 4.3 长期记忆提取接口（不是预设提示词）

提取请求包含 `related_memories`、`records`（附 `index` 和 `local_date`）。`MEMORY_EXTRACTION_PROMPT`、`MEMORY_SEMANTICS_PROMPT`、`MEMORY_COMPRESSION_PROMPT`、`MEMORY_INJECTION_PROMPT` 及重试说明均需自行填写。解析与事务校验分别在 `extractor.py`、`storage.py`。无操作 JSON：

```json
{"events":[]}
```

| 字段 | 类型及约束 |
| --- | --- |
| `events` | 数组，最多 6 个事件，总计最多 24 个原子 |
| `action` | 事件 `add` / `update` / `forget`；原子 `add` / `reinforce` / `supersede` |
| `related_memory_id` | update/forget 指向候选事件 ID |
| `category` | preference / habit / fact / promise / experience / relationship / event / unfinished / roleplay |
| `scope` | reported / roleplay / dialogue |
| `summary`、`participants`、`keywords` | 非空事件摘要、参与者数组、关键词数组（最多 12 项） |
| `event_status` | pending / ongoing / completed / cancelled / unspecified |
| `importance` | 1–5 整数；重大情感证据可提高事件权重 |
| `source_indices` | 非空整数数组，来自本批原始记录 |
| `evidence_type` | direct_statement / roleplay_action / dialogue / speculation |
| `date_expression`、`date_source_index` | 可空；日期及所属证据索引 |
| `review_required`、`recall_queries` | 审核布尔标记与回忆别名数组 |
| `atoms` | 每个 add/update 事件 1–5 条原子事实；forget 可空 |
| `target_atom_id` | 强化/替换的候选原子 ID |
| `atom_type` | episodic / factual / relational / preference / planned / unknown |
| `content`、`entities` | 原子事实非空文本、实体数组 |
| `confidence` | 原子置信度 0–1 |
| `evidence_relation` | observation / confirmation / correction / retelling |

原子也需要 `importance`、`evidence_type`、`source_indices`、`review_required`、`recall_queries`。原子证据须属于父事件；强化和替换受真人证据、候选、主体/范围/类型等检查约束。forget 需要明确删除证据。

摘要综合使用 `submit_memory_summary` 严格函数，要求 `summary`、`covered_atom_ids`、`omitted_atom_ids`、`information_complete`；结构校验要求完整覆盖、无遗漏，且快照未变化才提交。500 字是综合触发参考，不是截断上限。模型自检并不保证语义正确。

## 5. 群聊、私聊及命令

| 场景 | 原有处理方式 |
| --- | --- |
| 群聊 @ 当前 Bot | 被动回复；明确 @ 可唤醒当前 Bot，图片仅在 `/i` 开启且模型支持时处理 |
| 开头直接点名 | 仅目标 Bot 处理，主动发送，走公屏文字路径并忽略附件 |
| 无 @、无点名 | 两个醒着的 Bot 可回复；仅提及一个角色时可选参与；公屏只处理文字并忽略附件 |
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
| `/r <话题>` | 指定自主交流话题，最多 200 字 |

命令大小写不敏感；`/i` 支持 on/off/status，`/r` 可带自定义话题；其余指令不接受额外参数。所有已注册指令只由香子兰执行，巧克力不会重复执行，也不会将这些指令交给模型；未知 `/xxx` 仍进入模型聊天。新增命令在 `modules/commands.py` 使用 `@command_router.register` 注册异步处理函数。

**安全注意：** `/admin`、`/i` 和 `/r` 均没有内置用户身份鉴权或群白名单；能够向 Bot 发送相应指令的用户可能切换共享模式或图片识别状态；在群聊中还可能启动自主聊天。公开群部署前，应自行增加授权检查、群隔离及限流；提示词不能代替代码级权限控制。指令虽然统一由香子兰执行并有事件去重，但这不等于权限控制。

## 6. 随机对话与作息配置

`config/random_topics.json` 保留 12 类、120 个子话题的结构、唯一 ID、时段标签及启用状态；所有 `title` 和 `prompt_hint` 均为用途占位。可填写或新增条目，分类 ID 与 `topic_weights` 对应。

| 字段 | 用途 |
| --- | --- |
| `category_id` / `name` | 分类 ID / 展示名称 |
| `subtopic_id` | 全局唯一的子话题 ID，用于去重 |
| `title` | 子话题标题，非空 |
| `prompt_hint` | 自定义话题引导，非空 |
| `time_tags` | 适配时段，`any` 表示通用 |
| `requires_history` | 是否需要参考历史（提示词与数据标记） |
| `enabled` | 是否参与候选 |

`config/random_chat_config.json` 保存原版调度配置：

- `message_count`：3–10 条台词及对应权重。
- `dedup`：按 `subtopic_id` 去重，最近 8 轮或 24 小时内使用过的话题不再选择；无候选时跳过。
- `topic_weights`、`subtopic_weights`：分类及细分话题权重。
- `time_adjustment`：按当地时段与匹配标签调整权重。
- `dialogue`：最多连续同一说话者 3 条，模型通过 `next_speaker` 决定自然交接；程序检查双方参与及发言上限。
- `topic_source_weights`：长期记忆 40、近期对话延续 35、随机池 15、自由交流 10；无可用来源时按剩余候选重抽。

`requires_history` 控制历史相关提示词，记忆来源使用事件 ID 而非将整段调度指令作为查询。新增睡前、起床话题类别及生命周期触发。

其他作息与运行参数位于 `modules/settings.py`：固定 24:00（次日 00:00）进入夜间睡眠，夜间休息 7–9 小时；白天清醒 45–120 分钟后可能随机小睡 15–45 分钟，每个 Bot 每日最多一次；真人最近 30 分钟仍有有效群聊活动时推迟。入睡前生成 1–3 句交流，发送确认后才入睡；自然醒来可生成一句，同伴也可在自主聊天中自然唤醒。只有明确 @ 或直接点名才会唤醒睡眠中的 Bot；夜间被明确唤醒后先临时清醒 30 分钟，期间真人群消息会顺延清醒窗口，最后一条真人群消息后连续 30 分钟无人发言便重新进入夜间睡眠。自动自主聊天只允许在本地时间 08:00–24:00 启动，需主人至少 30 分钟没有群聊发言，且两个 Bot 均在线、已同步群发送目标并且不处于固定夜间睡眠；自动抽取使用每分钟 5% 的配置参数（按调度周期换算，各进程独立检查，并非整体实测概率），受冷却和话题去重限制。台词间隔 3–6 秒，轮次结束冷却 30–60 分钟。活跃任务优先于白天小睡，真人有效新消息可取消尚未发送的任务；单纯表情/符号及明确发给其他群成员的消息不作为有效文字打断条件。手动 `/r` 绕过通常的空闲时间、随机概率及普通冷却，但仍受固定夜间睡眠、Bot 在线状态、群发送目标和话题可用性等条件限制。

## 7. 数据、隐私与部署边界

共享文件 `data/group_context_memory.json` 保存已提交的完整群聊文本、两角色分数、管理模式开关、图片识别开关、生活状态、各 Bot 的群 OpenID 和自主话题历史等。发送给模型的短期历史取最近 `CONTEXT_HISTORY_LIMIT` 条，已知模型还受估算输入预算限制。长期记忆另从 SQLite 检索，不等于每次发送完整历史。图片内容仅在当次请求中保留，历史只保存图片文字标记。当前 QQ SDK 及 HTTP 错误和程序日志可能含原始聊天文本、消息 ID 或响应数据，发布前请清理日志。

- 原架构是单群共享记忆：所有收到的群消息可能写入同一历史，最近接收的群会更新主动发送目标。不要直接用于多租户/多群隐私隔离场景。
- 聊天内容及当轮图片可能发送至模型 API 服务，请取得必要授权并告知参与者。
- 默认每次最多 3 张图，每张 8 MiB，支持 JPEG/PNG/GIF/WebP；下载限制 HTTP(S)、公网解析、标准端口、重定向及大小，非完整网络安全沙箱。生产部署宜加受控出口、域名允许列表等保护。
- 程序不内置服务端密钥托管、访问鉴权、日志脱敏或数据加密。不要上传 `.env`、`data/`、日志或备份；自定义记忆路径若在默认 `data/` 之外，须另外加入 `.gitignore`。
- 旧版共享文件支持自动迁移，但可能含旧聊天与未完成任务中的原版话题内容。开源发布必须用全新数据目录，不分发旧数据。实际升级前停机备份。

### 7.1 长期记忆与历史可靠性

- **原始历史：** JSON 追加保存，包含时间戳、UTC 偏移与档案标识。保护恢复副本，拒绝档案回退或替换；双 Bot 共享历史去重保留分别发出的回复。
- **独立提取：** SQLite 中的 `history_cursor` 保存已处理位置、档案标识及末条证据摘要哈希。启动后补处理历史中未提交的记录，包含不足 30 条的旧尾批；运行期积满 `MEMORY_EXTRACT_BATCH_SIZE` 再处理。批次数据和游标同一事务提交，失败不跳过。记忆模型请求不占用 SQLite 写锁。
- **事件与原子：** 父事件保留摘要，原子记录独立事实、来源、实体、重要性、置信度、有效状态和时间。支持新增、证据强化、明确纠正替换、审核与遗忘；事件摘要不得直接复活已废弃事实。摘要综合失败保留已提交原子和安全摘要。
- **生命周期：** 复用 LivingMemory 风格的类型化 TTL、时间衰减、证据强化与状态维护。区分 active、dormant、expired、forgotten 等状态；高价值/受保护记忆使用不同生命周期。召回不等于真人重新确认。
- **混合检索：** SQLite FTS5/BM25 与 RRF 双路融合，中文字符及二元组、事件文档与原子索引；不需要 FAISS 或外置向量数据库。结合实际查询、时间、有效原子与状态筛选；最多 5 条事件，预算不足时先去可选召回和较早历史。
- **日期：** 区分证据日期和事件日期，只有有证据时才确定事件日期。避免不同日期事件误合并。
- **数据文件：** SQLite schema v6 包含 `memories`、`memory_atoms`、`memory_sources`、`memory_atom_sources`、`memory_temporal`、`memory_aliases`、`memory_relations`、`extraction_batches`、`metadata`、FTS5 索引等。新库可初始化，旧版长期记忆库不在运行时自动迁移；不要直接覆盖已有数据库。新建空库会从现有档案尚未处理的位置开始（初始为 0）。升级前同时停机备份历史 JSON、恢复副本及 SQLite（确保 WAL 安全处理）。删除记忆不等于删除原始档案或外部 API 日志。

### 7.2 缓存与模型兼容

`CACHE_ENABLED=true` 使用稳定前缀布局并记录真实 API Token / 缓存统计；不缓存聊天答案，不保证服务端命中。聊天使用 DeepSeek 严格函数输出，普通记忆提取使用非思考普通接口，摘要综合使用严格函数；模型能力以实际接口为准。代码不再支持 DashScope/Qwen 或自定义 OpenAI 兼容基址。图片只在 `image_supported()` 允许的模型上提交。输入预算为保守估计，不是精确 Tokenizer。

## 8. 故障排查

| 现象 | 检查项 |
| --- | --- |
| `No module named 'botpy'` | 使用运行程序的同一 Python 安装 `qq-botpy` |
| 启动提示缺少配置 | `.env` 位于 `main.py` 同目录；六个必填值非空，两个 App ID 不同 |
| 模型 HTTP 401/403 | API Key、服务权限、基址 |
| 模型 HTTP 400/404 | 模型名称、官方普通/严格接口权限及模型是否支持指定函数调用 |
| 回复不符合人格/情感分数不更新 | 自定义提示词是否已填写，严格函数参数和整数格式是否符合第 4 节 |
| 能 @ 回复但不能公屏回复 | QQ 全量群事件和主动消息权限是否开启 |
| 图片不能识别 | 先用 `/i status` 检查开关，默认关闭，可用 `/i on` 开启；确认使用 @ 当前 Bot 或 C2C 私聊路径（普通无 @ 公屏及直接点名消息忽略附件），并检查图片格式、大小及模型视觉输入支持 |
| `/r` 不启动 | 两 Bot 均在线、各自群 OpenID、固定夜间休息、话题启用状态及去重冷却 |
| 共享记忆异常 | 检查路径写权限、锁、JSON 及 `.recovery.bak` 一致性；停机并备份，不直接覆盖异常文件 |
| 长期记忆不更新 | 检查 `MEMORY_ENABLED`、记忆 Key、提示词、JSON 协议、SQLite v6 及档案游标；运行时满一批，重启补旧尾批，查看失败/重试日志 |
| 回忆不准确或缺少事件 | 检查证据日期、事件日期、active/review 状态、检索/注入日志；不要把摘要当成完整历史 |
| 缓存统计缺失 | 检查 `CACHE_ENABLED` 和实际服务商 usage 字段；未知不等于零 |

可先运行 `python -m compileall -q main.py modules` 检查语法；修改话题 JSON 后使用 `python -m json.tool config/random_topics.json` 和 `python -m json.tool config/random_chat_config.json` 校验格式。实际登录及主动发言需要在授权环境中联调。

## 9. 许可与贡献

### License

RealLife-QQbot 2.0 采用 [GNU Affero General Public License v3.0（AGPL-3.0）](LICENSE)，不再将整套 2.0 发行版标为 MIT。修改、再分发或提供远程网络交互服务时，须遵守相应许可义务，包括 AGPL 第 13 条对修改版本的对应源码获取要求。此前以 MIT 许可发布的项目部分保留原版权及许可声明，见 [LICENSES/RealLife-QQbot-previous-MIT.txt](LICENSES/RealLife-QQbot-previous-MIT.txt)。这不改变过去版本已经授予的许可。

**上游致谢及复用声明：** 本项目复用并针对 QQbot 适配了 [LivingMemory（astrbot_plugin_livingmemory）](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory) 的原子类型、TTL/时间衰减、生命周期维护及 BM25/RRF 检索设计和相关实现，主要涉及 `modules/memory_bank/atoms.py`、`lifecycle.py`、`retrieval.py`。感谢 lxfight 与 LivingMemory 贡献者。其原始许可为 [AGPL-3.0](https://github.com/lxfight-s-Astrbot-Plugins/astrbot_plugin_livingmemory/blob/master/LICENSE)。本项目并非上游官方发行版；具体复用提交未随原源码提供，参见 [NOTICE.md](NOTICE.md)。第三方 SDK、服务条款、角色名称与知识产权不因本许可而获得额外授权。

### Contributing

欢迎通过 Issue 和 Pull Request 提交缺陷修复、模块改进及文档完善。请勿提交真实密钥、私人提示词、用户对话或运行数据。报告问题时请提供已脱敏的错误信息、Python/依赖版本和最小复现步骤。

---

RealLife-QQbot — Conversation, Mood, Lifestyle & Bot Interaction.
