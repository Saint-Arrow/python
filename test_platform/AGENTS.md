# AGENTS.md（test_platform 子目录指引）

面向 AI 编码助手的目录级指引。修改 `test_platform/` 下任何代码、或为其接入/重构外部插件脚本前，请先阅读本文档。

> 作用域：本文件只描述 `test_platform/` 这个 PySide6 插件化测试平台。平台通过 `platform.json` 挂载大量位于 `../net/`、`../base/` 的老脚本，改动这些外部脚本时也请对照本文档的"脚本即插件"约定。

## 项目概述

`test_platform` 是一个 PySide6 图形界面的**插件化测试平台**，把散落在 `../net/`、`../base/` 下、围绕专业音视频设备（ST2110 / NMOS IS-04 / PTP / RTSP / mDNS / 摄像机重启老化等）的老脚本以"脚本即插件"方式统一接入，支持勾选、排序、组合（上游产出 `{device_ip}` 等占位符供下游引用）、循环老化、失败策略与 JSON 报告。核心设计目标是**一份代码两用**：老脚本原地重构后既能单独 `python xxx.py` 运行，也能作为平台插件挂载。

## 技术栈

| 领域 | 技术 |
|------|------|
| 语言 | Python 3.8（Windows 10，PowerShell） |
| UI | PySide6 |
| 依赖 | `zeroconf`、`requests`（见 `requirements.txt`） |
| 插件来源 | `../net/`、`../base/` 下的独立脚本（UDP/CGI/mDNS/ST2110/PTP/iperf3/VLC/ssh 等） |

环境约定：
- `pip install -r test_platform/requirements.txt`（PySide6 / zeroconf / requests）。
- 直接用系统 `python`（3.8）运行；`../net/python_vlc_test/plugins/` 下 360+ 个 VLC dll 是运行时依赖，勿删除、勿提交改动。

## 目录结构

```
test_platform/
├── main.py              # 入口（sys.path 处理 + Windows 控制台 UTF-8 兜底）
├── core/                # 平台核心（与 UI 无关，可单独 headless 使用）
│   ├── base.py          # TestCase 基类 / Context / TestResult / ParamDef / LogFn / TestStatus
│   ├── registry.py      # @register + 自动发现（tests/ 包 + platform.json 外部脚本）
│   ├── runner.py        # 队列执行引擎（后台线程、循环、失败策略、报告）
│   └── __init__.py      # 对外导出 discover_from_config / QueueItem / QueueRunner 等
├── ui/main_window.py    # PySide6 主窗口
├── tests/               # 平台内插件包（如 delay_test.py）
├── platform.json        # 外部"脚本即插件"登记（插件路径相对本目录，如 ../net/...）
├── README.md            # 已接入测试项清单、核心机制、接入教程、headless 用法
├── requirements.txt
├── plan.json / mdns_plan.json / ptp_loop_plan.json / iperf_100m_plan.json / iperf_1000m_plan.json
│                        # 保存的测试方案
└── logs/ output/ reports/  # 运行产物（git 忽略）
```

## 常用命令

```powershell
cd test_platform
pip install -r requirements.txt
python main.py                       # 启动 GUI
```

Headless 运行队列（公开 API，见 `README.md` 末节）：

```python
from core import discover_from_config, QueueItem, QueueRunner
discover_from_config()   # 加载 platform.json 登记的外部插件
QueueRunner(
    queue=[QueueItem("udp_reboot", params={"ip": "192.168.13.169", "rounds": 3})],
    loops=10,
).start()   # 需自行 join / 等待
```

## 核心机制

| 机制 | 说明 |
|---|---|
| 插件化 | `tests/` 下建文件，继承 `TestCase` 并加 `@register` 即自动出现在 UI 左侧 |
| 脚本即插件 | `../net/`、`../base/` 老脚本**原地重构**接入：登记进 `platform.json`，单独可跑、平台可挂 |
| 勾选 | 左侧分类树勾选（或双击）→ "添加所选" 进队列 |
| 重复添加 | 同一测试项可多次入队，实例参数/状态独立，第 2 个起显示名带 `#序号` |
| 排序 | 队列内拖拽排序，或上移/下移按钮 |
| 组合 | `run()` 返回的 `TestResult.data` 自动并入 `Context`；后续参数填 `{device_ip}` 等占位符引用上游产出（运行时替换） |
| 老化测试 | 工具栏"循环轮数"让整条队列跑 N 遍；`-1`（默认）= 无限循环 |
| 失败策略 | 默认失败后中止整队；可切换为"失败后继续" |
| 可中断 | 长等待走 `sleep_interruptible`，点"停止"数秒内退出 |
| 方案 | 队列 + 参数 + 轮数保存为 JSON（`*.json`），下次一键复现 |
| 报告 | 每次运行产出 `reports/report_*.json`；日志默认只在界面显示，勾选右上角"持久化日志"后才落盘 `logs/` |

已接入测试项清单（id、来源、参数）见 `README.md`，实际挂载以 `platform.json` 的 `"plugins"` 为准。

## 代码规范

以下规范从现有代码提炼，新代码**必须遵守**：

### 文件与编码
- 文件头声明：`# -*- coding: utf-8 -*-`（新文件保留此惯例）。
- 入口文件保留 Windows 控制台中文输出兜底（`sys.stdout/stderr.reconfigure(encoding="utf-8")`，见 `main.py`）。
- 注释、docstring、日志、UI 文案**使用中文**；模块级 docstring 需写明用途与用法示例（含命令行调用方式）。

### 语言版本与风格
- 目标 Python 3.8：类型注解用 `typing` 风格（`Dict` / `List` / `Optional`），**不要**用 3.9+ 的 `dict[str, int]` 内建泛型或 3.10+ 的 `X | Y` 语法。
- 数据结构优先 `@dataclass`，状态枚举用 `Enum`。
- f-string 格式化（不用 `%` / `format`）。
- 模块级常量大写（`HERE` / `PY` / `SERVER_CMD`）。
- 相对导入不可用时，用 `sys.path.insert(0, ...)` 显式处理导入路径（仓库无统一包结构，如 `tests/delay_test.py` 把 `test_platform` 根目录加入 `sys.path` 后 `from core.base import ...`）。

### 脚本组织（重要约定）
- **顶层禁止执行代码**：可执行逻辑全部放进函数/类，文件底部保留 `if __name__ == "__main__":` 独立入口。
- **"脚本即插件"模式**（接入平台的标准做法，模板见 `../net/udp_reboot_test.py`、平台内模板见 `tests/delay_test.py`）：
  1. 顶层执行代码搬进 `run()` / `_main()`；
  2. `@register` 注册 `TestCase` 子类，声明 `id` / `name` / `category` / `description` / `params`；
  3. 参数用 `ParamDef` 声明、禁止硬编码 IP，参数值支持 `{device_ip}` 等占位符，取用走 `p_str` / `p_int` / `p_float`；
  4. 平台内插件放 `tests/`，外部老脚本在 `platform.json` 的 `"plugins"` 里登记相对本目录的路径（如 `"../net/udp_reboot_test.py"`）；
  5. 长等待必须用 `self.sleep_interruptible()`（可中断），勿用裸 `time.sleep`。

### 日志与产物
- 运行日志落 `logs/`，测试报告落 `reports/report_*.json`，采集产物落 `output/`；这些目录内容 git 忽略。
- 关键调参/踩坑结论写进 `README.md` 或同目录 `*.md`。

## 修改指引（给 Agent）

- 动 `core/` 时注意兼容 headless 用法（`core/__init__.py` 导出的 `discover_from_config` + `QueueRunner` 是公开 API），别破坏 `ui/main_window.py` 之外的调用方。
- 新增测试项只需：建文件 → `@register` → （外部脚本才需）登记 `platform.json`，无需改平台代码；同时把新项补进 `README.md` 的"已接入的测试项"表格。
- 老脚本重构优先选"原地重构"，不要搬家、不要改变独立可运行性。
- 挂接的外部脚本依赖 `../net/`、`../base/` 的运行环境，改动时注意相对路径基准是 `test_platform/` 目录本身。
