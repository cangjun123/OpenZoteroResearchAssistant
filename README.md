# OpenZoteroResearchAssistant

一个本地运行的 Zotero 论文处理助手：扫描 Zotero 条目，调用 MinerU 解析 PDF，再调用 OpenAI-compatible LLM 生成分析，并写入 Obsidian 笔记。

## 功能概览

- 扫描 Zotero 顶层条目，可按标签筛选。
- 自动定位条目对应的本地 PDF。
- 调用 MinerU 将 PDF 转成 Markdown。
- 调用 LLM 生成结构化论文分析。
- 输出到 Obsidian Markdown 文件。
- 使用本地状态文件避免重复处理，并支持失败重试。
- 可选本地状态页与 ServerChan 通知。

## 项目结构

```text
.
|-- assistant.cmd
|-- assistant.ps1
|-- config.example.py
|-- main.py
|-- modules/
|-- ref-code/
`-- requirements.txt
```

## 环境要求

- Python 3.10+
- Zotero 桌面端，且本地 API 可访问，默认 `http://localhost:23119/api`
- 一个你自己配置的 MinerU 服务
- 一个 OpenAI-compatible LLM 服务

安装依赖：

```bash
pip install -r requirements.txt
```

## 快速开始

1. 复制配置模板

2. 编辑 `config.py`

至少需要填写这些字段：

- `ZOTERO_STORAGE_ROOT`
- `MINERU_API_URL`
- `LLM_API_KEY`
- `OBSIDIAN_OUTPUT_DIR`

常见说明：

- `MINERU_API_URL` 没有默认内网地址，请填你自己的服务地址。
- `ZOTERO_API_KEY` 仅在你需要 Zotero Web API 写操作时才必填。
- `SERVERCHAN_KEY` 留空即可关闭通知。

3. 启动程序

前台运行，适合首次排错：

```cmd
assistant.cmd run
```

后台运行：

```cmd
assistant.cmd start
```

查看状态：

```cmd
assistant.cmd status
```

停止后台进程：

```cmd
assistant.cmd stop
```

查看日志：

```cmd
assistant.cmd tail-log
```

也可以直接运行：

```bash
python main.py
```

## 处理流程

1. 从 Zotero 扫描待处理条目。
2. 解析出本地 PDF 路径。
3. 将 PDF 提交给 MinerU。
4. 将 MinerU 返回的 Markdown 交给 LLM 分析。
5. 把结果写入 Obsidian 目录。
6. 更新本地状态，并按需发送通知。

## 关键配置项

### Zotero

- `LIBRARY_ID` / `LIBRARY_TYPE`：Zotero 库信息。
- `ZOTERO_USE_LOCAL_API`：是否优先使用本地 API。
- `ZOTERO_LOCAL_API_URL`：本地 API 地址。
- `ZOTERO_STORAGE_ROOT`：本地 `storage` 目录绝对路径。

### 扫描策略

- `SCAN_USE_TAG`：是否只扫描指定标签。
- `SCAN_TAG`：待处理标签，例如 `#mineru_pending`。
- `SCAN_LIMIT`：每轮最多扫描多少条。
- `RUN_ONCE`：是否只跑一轮。
- `IGNORE_LOCAL_STATE`：是否忽略本地状态直接重跑。

### MinerU

- `MINERU_API_URL`：你自己的 MinerU 服务地址。
- `MINERU_UPLOAD_ENDPOINT`
- `MINERU_STATUS_ENDPOINT`
- `MINERU_RESULT_ENDPOINT`

### LLM

- `LLM_API_KEY`
- `LLM_BASE_URL`
- `MODEL_NAME`
- `ANALYST_SYSTEM_PROMPT_TEMPLATE`
- `ANALYST_USER_PROMPT_TEMPLATE`
- `RESEARCH_PROFILE`

### 输出与运行时

- `OBSIDIAN_OUTPUT_DIR`：笔记输出目录。
- `STATE_DB_PATH`：本地状态文件路径。
- `LOG_FILE`：日志文件路径。
- `STATUS_SERVER_ENABLED`：是否启用本地状态页。

## 运行产物

程序运行后会自动生成：

- `logs/`
- `state/`

## 本地状态页

启用后默认监听：

```text
http://127.0.0.1:8765/
```

仅绑定到本机回环地址，不对局域网暴露。


