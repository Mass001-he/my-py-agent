---
kind: build_system
name: 构建系统：纯 Python 脚本 + requirements.txt + pytest，无 Makefile/Docker/CI
category: build_system
scope:
    - '**'
source_files:
    - requirements.txt
    - pytest.ini
    - main.py
    - .env.example
    - .gitignore
    - tests/conftest.py
---

## 1. 使用的构建方式

本项目是一个**纯 Python 演示应用**，没有 Makefile、Dockerfile、shell 构建脚本或 CI 流水线。唯一的“构建”相关工件是：

- `requirements.txt`：声明运行时与测试依赖。
- `pytest.ini`：配置 pytest 的 testpaths、pythonpath 与默认选项。
- `main.py`：通过 `if __name__ == "__main__"` 直接作为可执行脚本运行（`python main.py ...`）。

因此本仓库的构建体系可以概括为：**Python 标准库 + pip 安装依赖 + pytest 运行测试 + 直接以脚本形式运行入口**。不存在跨平台编译、打包发布（wheel/sdist）、容器化或持续集成流程。

## 2. 关键文件

| 文件 | 作用 |
| --- | --- |
| `requirements.txt` | 依赖清单：`openai>=1.40`、`pydantic>=2.9`、`python-dotenv>=1.0`、`pytest>=8` |
| `pytest.ini` | `[pytest]` 段：`testpaths = tests`、`pythonpath = .`、`addopts = -ra` |
| `main.py` | CLI 入口，`argparse` 解析参数，`asyncio.run(main())` 驱动 AgentLoop |
| `.env.example` | 环境变量模板（供用户复制为 `.env`） |
| `.gitignore` | 忽略 `*.pyc`、`.pytest_cache`、`logs/`、`data/demo.db` 等生成物 |
| `tests/conftest.py` | pytest fixture 集中定义（如离线 LLM、ToolRegistry 等） |

## 3. 约定与约束

### 3.1 依赖管理
- 所有依赖集中在 `requirements.txt`，使用 `pip install -r requirements.txt` 安装。
- 版本约束采用宽松下限（`>=`），未锁定精确版本，也未使用 `poetry.lock` / `Pipfile.lock` / `pyproject.toml` 做可复现构建。

### 3.2 运行方式
- 单进程 CLI 模式：`python main.py "问题"`。
- REPL 模式：`python main.py --repl`。
- 离线演示模式：`python main.py --offline`（使用 `llm/fake.py` 中的 Fake LLM，无需 API Key）。
- 配置来源：`.env` 文件 + 命令行参数覆盖（`--model`、`--max-turns`、`--permissions`、`--disable-tool`、`--allow-high-risk`、`--log-file`、`--trace`、`--show-messages`）。
- 退出码约定：`main()` 返回 `int`，由 `raise SystemExit(main())` 传播；缺少 API Key 等可预期错误返回 `2`，正常流程返回 `0`。

### 3.3 测试运行
- 使用 pytest，通过 `pytest` 命令即可运行（`pytest.ini` 已设置 `testpaths=tests` 和 `pythonpath=.`）。
- 测试套件位于 `tests/`，包含 `conftest.py` 以及针对 `tool_runtime`、`agent.loop`、`tools`、策略与契约漂移的多个用例。
- `addopts = -ra` 表示失败时打印简要摘要。

### 3.4 日志与数据产物
- 结构化日志默认写入 `logs/agent.log`（可通过 `--log-file` 覆盖）。
- SQLite 数据库文件 `data/demo.db` 在启动时由 `tools.seed.ensure_database(...)` 初始化。
- 这些产物被 `.gitignore` 忽略，不纳入版本控制。

### 3.5 缺失项（明确说明）
- **无 Makefile / build.sh / Dockerfile / docker-compose.yml**：仓库根目录不存在任何构建脚本或容器定义。
- **无 CI 配置**：不存在 `.github/workflows/`、`.gitlab-ci.yml`、`Jenkinsfile` 等文件。
- **无打包发布**：不存在 `setup.py`、`pyproject.toml`、`MANIFEST.in`，未定义包名/版本号，也不生成 wheel/sdist。
- **无交叉编译**：项目为纯 Python，不涉及 C/C++ 扩展或平台特定二进制。
- **无版本编号策略**：`app/config.py` 中读取 `APP_VERSION` 环境变量，但 `requirements.txt` 与源码中均未体现统一的版本发布流程。

## 4. 结论

该仓库的“构建系统”本质上是**最小化的 Python 工程实践**：一个 `requirements.txt` 描述依赖、`pytest.ini` 描述测试、`main.py` 作为可直接运行的脚本入口。它刻意保持简单，适合本地演示与教学，但不提供自动化构建、容器化或发布能力。若需要引入 Makefile、Dockerfile 或 CI，应在当前结构上扩展，而不是修改现有模块代码。