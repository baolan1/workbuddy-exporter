# WorkBuddy 对话导出工具

零第三方依赖（仅需 Python 3.10+ 标准库），支持 **可视化 Web 界面** 与 **命令行 (CLI)**，一键导出 **WorkBuddy** / **CodeBuddy** 本地对话以及官方导出的 `.zip` / `.jsonl` 文件。

## 核心功能

- **自动扫描本机数据库**：只读方式读取 `~/.workbuddy/workbuddy.db` 与 `~/.workbuddy/projects/**/*.jsonl`（同时兼容 `~/.codebuddy/codebuddy.db`），安全不影响正在运行的客户端。
- **解析官方导出包**：支持直接拖拽或命令行转换 WorkBuddy / CodeBuddy 官方「导出对话」生成的 `.zip`（自动读取 `manifest.json`、`.jsonl` 与 `tool-results/*.txt`）。
- **4 种导出格式**：
  - **Markdown (`.md`)**：带 YAML Frontmatter、折叠块（`<details>`）收纳思考过程和工具调用、自动清洗 `<system-reminder>`、自动提取附件图片。
  - **独立离线 HTML (`.html`)**：零外链单文件，内置目录导航、深浅色切换、代码复制、一键展开/折叠详情、内置 base64 图片，并支持浏览器「打印 / 存为 PDF」。
  - **结构化 JSON (`.json`)**：清洗配对后的标准对话 JSON，便于二次分析或喂给其他 AI。
  - **原件归档 (`.zip`)**：100% 无损打包 `manifest.json` + `.jsonl` + `tool-results/` + `subagents/`。
- **批量导出**：支持在 Web 界面按标题、工作区、来源筛选并批量打包下载或保存到本地目录。

## 快速开始

### 方式一：可视化 Web 界面（推荐）

双击运行 `启动WorkBuddy导出工具.bat`，或在终端执行：

```bash
python main.py
```

浏览器将自动打开 `http://127.0.0.1:18765`。

### 方式二：命令行 (CLI)

```bash
# 1. 列出本机 WorkBuddy 对话（支持关键词搜索）
python main.py list
python main.py list -q "关键词" -n 20
python main.py list --source all

# 2. 按会话 ID 或标题关键词导出为 Markdown / HTML / JSON / 原件 ZIP
python main.py export "项目方案讨论" --first -f md
python main.py export 297ce17b -f html -o ./导出结果.html

# 3. 批量导出本机所有 WorkBuddy 对话为 Markdown
python main.py export --all -f md -o ./all_workbuddy_exports

# 4. 转换官方导出的 .zip 或单个 .jsonl 文件
python main.py convert exported_conversation.zip -f md
python main.py convert exported_conversation.zip -f html --expand-persisted --max-tool-result 0
```

## 常用导出选项

| 选项 | 说明 |
| --- | --- |
| `-f md\|html\|json\|raw` | 指定导出格式（默认 `md`） |
| `--no-reasoning` | 不导出思考过程 |
| `--no-tools` | 不导出工具调用及返回结果 |
| `--no-tool-results` | 保留工具调用参数，隐藏返回结果 |
| `--expand-persisted` | 自动读取并展开 `tool-results/*.txt` 超大完整输出 |
| `--max-tool-result N` | 工具输出截断字符数（默认 `6000`，`0` 表示不截断） |
| `--include-system-reminders` | 在折叠块中保留系统注入提示词 |
| `--include-system-events` | 保留上下文压缩摘要、后台任务通知等系统事件 |
