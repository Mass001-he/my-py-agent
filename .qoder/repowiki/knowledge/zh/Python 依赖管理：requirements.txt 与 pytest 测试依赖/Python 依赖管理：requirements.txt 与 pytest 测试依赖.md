---
kind: dependency_management
name: Python 依赖管理：requirements.txt 与 pytest 测试依赖
category: dependency_management
scope:
    - '**'
source_files:
    - requirements.txt
    - pytest.ini
---

## 1. 使用的系统/方法

本项目使用 Python 生态中经典的 `pip` + `requirements.txt` 声明式依赖管理方式，未使用 `pyproject.toml`、`setup.py`、`poetry`、`conda` 或任何 vendoring（vendor/）目录。所有第三方库通过 `requirements.txt` 集中声明，由 `pip install -r requirements.txt` 安装。

## 2. 关键文件

- `requirements.txt`：项目运行时与测试依赖的唯一清单。
- `pytest.ini`：pytest 配置入口，用于组织测试运行（非依赖声明，但与依赖使用方式相关）。
- `.env` / `.env.example`：运行时环境变量配置，不引入额外包。

## 3. 架构与约定

### 3.1 依赖清单结构

`requirements.txt` 仅包含 4 个顶层依赖，全部使用 `>=` 宽松版本约束：

| 行 | 依赖 | 用途 |
|---|---|---|
| 1 | `openai>=1.40` | LLM 客户端 SDK（DeepSeek 适配层调用 OpenAI 兼容 API） |
| 2 | `pydantic>=2.9` | 数据模型校验（tool_runtime/models.py、LLM 响应结构等） |
| 3 | `python-dotenv>=1.0` | 从 `.env` 加载环境变量（app/config.py） |
| 4 | `pytest>=8` | 单元测试框架（tests/ 下全部用例） |

### 3.2 版本策略

- 全部使用 `>=X.Y` 形式的**最小版本下限**，没有固定到具体补丁版本，也没有使用 `==` 锁定。
- 没有 `requirements.in` / `requirements-dev.txt` 的拆分，也没有 `Pipfile` / `poetry.lock` / `Pipfile.lock` / `uv.lock` 等 lockfile。
- 没有私有 PyPI 源、镜像或 `--index-url` 配置；默认使用官方 PyPI。

### 3.3 依赖与代码的对应关系

- `openai` → `llm/deepseek.py` 中的 DeepSeek 客户端实现。
- `pydantic` → `tool_runtime/models.py`、`llm/base.py`、`llm/adapter.py` 中的数据模型与校验。
- `python-dotenv` → `app/config.py` 读取 `.env`。
- `pytest` → `tests/` 下的全部测试模块，配合根目录 `pytest.ini` 运行。

### 3.4 测试依赖

测试依赖（`pytest`）与运行时依赖混在同一份 `requirements.txt` 中，没有按环境拆分。这意味着 `pip install -r requirements.txt` 会同时安装测试工具，适合演示项目的轻量场景。

## 4. 约定与约束

- **单一清单**：所有依赖集中在 `requirements.txt`，未在其它位置（如 `setup.py`、`pyproject.toml`）重复声明。
- **宽松版本约束**：统一使用 `>=` 形式，未锁定精确版本，也未提供 lockfile 保证可复现构建。
- **无 vendoring**：仓库中没有 `vendor/`、`third_party/` 或内嵌的包源码目录。
- **无私有源**：未发现 `~/.pip/pip.conf`、`setup.cfg` 中的 index URL 或 `requirements.txt` 中的 `-i/--extra-index-url` 指向私有仓库。
- **无 CI 自动更新**：仓库中未发现 Dependabot、Renovate、Greenkeeper 等自动化依赖升级配置文件。
- **测试与运行时依赖合并**：`pytest` 与运行时依赖同列，未区分 `dev` 与 `prod` 环境。

这些是仓库中实际存在的依赖管理现状；由于项目规模较小且为演示性质，尚未引入更严格的版本锁定、环境隔离或私有源配置。