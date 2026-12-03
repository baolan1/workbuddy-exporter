# AI 对话导出工具 (`wb-export` / `chat-export`)

支持一键扫描、预览与导出 **WorkBuddy**、**CodeBuddy**、**Antigravity**、**DeepSeek Harness** 与 **DSH-Tavern** 本地历史对话，以及手动导入的 `.zip` / `.jsonl` / `.jsonl.zstd` 文件。核心基于 Python 3.10+ 标准库，同时提供 **可视化 Web 界面** 与 **全局命令行工具**。

## 支持的对话来源

| 来源 | 自动扫描路径 | 支持内容 |
| --- | --- | --- |
| **WorkBuddy** | `~/.workbuddy/workbuddy.db` + `projects/**/*.jsonl` | 标题、思考过程、工具调用/返回、`tool-results`、图片附件 |
| **CodeBuddy** | `~/.codebuddy/codebuddy.db` + `projects/**/*.jsonl` | 同上 |
| **Antigravity** | `~/.gemini/antigravity/conversation_summaries.db` + `brain/*/transcript_full.jsonl` | 用户提问、思考过程、工具调用与输出自动配对、子 Agent 筛选 |
| **DeepSeek Harness** | 自动识别 `DSH_HOME` / `runtime-home` / `~/.dsh` 下的 `session.v4.jsonl.zstd` | 自动解压 `.zstd`、精准还原标题与排序、区分主会话与委派子 Agent |
| **DSH-Tavern** | `~/.dsh-tavern/profile-data/*/sessions/**/session.v4.jsonl.zstd` | 剥离酒馆世界书/规则注入上下文、关联角色卡标题、内嵌图片附件 |
| **外部导入文件** | 拖拽或 `convert` 命令 | 自动识别 `.zip`、`.jsonl`、`.jsonl.zstd` |

## 四种导出格式

- **Markdown (`.md`)**：带 YAML Frontmatter、`<details>` 折叠思考过程和工具调用、自动剥离系统注入上下文、自动提取图片附件。
- **独立离线 HTML (`.html`)**：零外链单文件，内置目录跳转、深浅色切换、代码复制、一键展开/折叠详情、内嵌 base64 图片，支持浏览器「打印 / 存为 PDF」。
- **结构化 JSON (`.json`)**：标准化清洗后的对话结构，便于二次分析或喂给其他 AI。
- **原件归档 (`.zip`)**：无损打包原始会话文件与 `manifest.json`。

## 安装与启动方式

### 方式一：安装全局命令（推荐，任意目录直接运行）

在项目目录下执行一次安装：

```bash
pip install --no-deps --no-build-isolation -e .
```

安装完成后，在**任意目录**的终端直接运行专属命令（不再需要 `python main.py`）：

```bash
# 启动可视化 Web 界面并自动打开浏览器
wb-export
# 或使用别名
chat-export
```

### 方式二：双击启动（Windows）

直接双击项目根目录下的 `启动WorkBuddy导出工具.bat`。

### 方式三：免安装运行

```bash
python -m wb_export
# 或
python wb_export_app.py
```

## 命令行 (CLI) 示例

```bash
# 1. 列出本机全部 / 指定来源的对话
wb-export list
wb-export list -s antigravity
wb-export list -s dsh
wb-export list -s dsh-tavern
wb-export list -s workbuddy -q "关键词" -n 20

# 2. 按会话 ID 前缀或标题关键词导出
wb-export export "对话标题关键词" --first -f md
wb-export export 11f512c5 -s antigravity -f html -o ./antigravity_chat.html
wb-export export session-27c8 -s dsh -f md

# 3. 按来源批量导出全部对话
wb-export export --all -s antigravity -f html -o ./antigravity_exports
wb-export export --all -s dsh -f md -o ./dsh_exports

# 4. 转换单个导出包或原始会话文件（自动识别格式）
wb-export convert exported_conversation.zip -f md
wb-export convert session.v4.jsonl.zstd -f html
wb-export convert transcript_full.jsonl -f md
```

## 常用导出选项

| 选项 | 说明 |
| --- | --- |
| `-s all\|workbuddy\|codebuddy\|antigravity\|dsh\|dsh-tavern` | 指定对话来源（默认 `all`） |
| `-f md\|html\|json\|raw` | 指定导出格式（默认 `md`） |
| `--include-subagents` | 包含 Antigravity 子 Agent / DSH 后台会话 |
| `--no-reasoning` | 不导出思考过程 |
| `--no-tools` | 不导出工具调用及返回结果 |
| `--no-tool-results` | 保留工具调用参数，隐藏返回结果 |
| `--expand-persisted` | 展开 `tool-results/*.txt` 超大完整输出 |
| `--max-tool-result N` | 工具输出截断字符数（默认 `6000`，`0` 表示不截断） |
| `--include-system-reminders` | 在折叠块中保留系统注入提示词 |
| `--include-system-events` | 保留上下文压缩摘要、系统消息等事件 |

> 注：解压 DeepSeek Harness 的 `.jsonl.zstd` 文件优先使用 Python `zstandard` 库（`pip install zstandard`），未安装时会自动回退到系统 `zstd` 命令或 Node.js 22+ 内置 Zstd 解压。
