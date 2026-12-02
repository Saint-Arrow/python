# AGENTS.md

面向 AI 编码助手的项目指引。修改本仓库任何代码前，请先阅读本文档。

## 项目概述

个人 Python 工具与实验集合仓库，运行于 **Windows**，核心业务围绕**专业音视频设备的测试与调试**（ST2110 / NMOS IS-04 / PTP / RTSP / mDNS / 摄像机重启老化等），同时包含图像处理与深度学习的学习代码。

六大模块中，`test_platform/` 是核心资产：一个 PySide6 图形界面的**插件化测试平台**，把散落在 `net/`、`base/` 下的老脚本以"脚本即插件"方式统一接入，支持勾选、排序、组合（上游产出 `{device_ip}` 等占位符供下游引用）、循环老化、失败策略与 JSON 报告。其余目录均为独立可运行的小工具或学习实验。

## 技术栈

| 领域 | 技术 |
|------|------|
| 语言 | Python 3.8（Windows 10，PowerShell） |
| 测试平台 UI | PySide6、zeroconf、requests |
| 深度学习 | PyTorch 2.4.1+cpu、torchvision 0.19.1（conda 环境 `yolov5_env`，Python 3.8.20）；早期代码用 Keras |
| 目标检测 | YOLOv5（`pytorch/yolov5/`，完整框架克隆） |
| 图像处理 | OpenCV、tesseract-ocr、numpy |
| 网络/协议 | socket(UDP)、requests、http.server（静态托管）、zeroconf(mDNS)、python-vlc、scapy、ffmpeg |
| Web | Flask、nginx（`gui/nginx_web/`） |
| 打包 | PyInstaller（`base/pdf_merge/`、`base/pulse_filter/`） |

环境约定：
- 通用脚本直接用系统 `python`（3.8）；`pytorch/yolov5` 必须先 `conda activate yolov5_env`。
- `test_platform` 依赖：`pip install -r test_platform/requirements.txt`。
- `net/python_vlc_test/plugins/` 下 360+ 个 VLC dll 是运行时依赖，勿删除、勿提交新改动。

## 目录结构

```
python/
├── AGENTS.md                # 本文件
├── base/                    # 基础/杂项工具（多为独立小脚本或 PyInstaller 打包产物）
│   ├── random_gen/          #   随机数生成（已接入测试平台）
│   ├── relay/               #   继电器控制 + UI + ping 测试
│   ├── pdf_merge/           #   PDF 合并/抽取（PyInstaller 打包）
│   ├── pulse_filter/        #   脉冲滤波
│   ├── calltree_to_dot/     #   cflow→dot→drawio 调用树转换
│   └── keras-0/ keras-1/ matrix/ class_test/ eom_watch/ harris_test/ 1702US/ ...
├── gui/                     # GUI / Web 实验：flask_hello、nginx_web、upgrade_click、XT501_meeting
├── net/                     # 网络与专业音视频协议（本仓库主战场）
│   ├── nmos_demo/           #   NMOS IS-04 虚拟节点三件套（详见下）
│   ├── mdns_discovery/      #   mDNS 服务发现/解析 → 产出设备 IP
│   ├── st2110_synced_test/  #   ST2110 逐流 sync 检测
│   ├── ptp_domain_test/     #   PTP domain 查询/设置/回读
│   ├── python_vlc_test/     #   VLC 拉流采集（JPG+PCM，含 VLC dll）
│   ├── reboot_test_hdmi/    #   ffmpeg 桌面截图采集
│   ├── ai_models_detect/ nginx-demo/ scapy/ telnet_get_cmd_output/ www_speed_test/
│   └── udp_reboot_test.py / cgi_reboot_test.py / rtsp_set_parameter.py / fpga_reboot_test.py ...
├── opencv/                  # 图像处理实验：bmp2yuv、png2yuv、color_detector、img_correct、
│                            #   color_tranfer、image_uyvy_scale、tesseract-ocr、yinghanka ...
├── pytorch/                 # PyTorch 学习路径（demo_0_loss → demo_3 → MNIST → cifar10 → yolov5）
│   └── yolov5/              #   YOLOv5 完整框架（conda yolov5_env）
├── test_platform/           # ★ 核心测试平台（PySide6）
│   ├── main.py              #   入口
│   ├── core/                #   base.py(TestCase基类/Context/TestResult/ParamDef)、
│   │                        #   registry.py(@register+自动发现)、runner.py(队列执行引擎)
│   ├── ui/main_window.py    #   PySide6 主窗口
│   ├── tests/               #   平台内插件（如 delay_test.py）
│   ├── platform.json        #   外部"脚本即插件"登记（老脚本原地接入）
│   ├── plan.json / mdns_plan.json / ptp_loop_plan.json   # 保存的测试方案
│   └── logs/ output/ reports/   # 运行产物（git 忽略）
└── reports/                 # （空）
```

### 重点子系统：net/nmos_demo（NMOS 虚拟节点）

一键启动入口 `nmos_all.py`，托管三件套：
1. `nmos_server.py` — Node API 静态服务器（托管 `html/` 下 JSON 资源树，TCP 8090）；
2. `nmos_mdns.py` — mDNS 广播 `_nmos-node._tcp`；
3. `nmos_register.py` — 向 Registry（192.168.17.68:8235）注册 + 心跳。

调试结论沉淀在 `NMOS虚拟节点调试记录.md`（含 Blackmagic 发现问题的完整根因分析），改 JSON 资源树时**必读**，尤其是 audio source 的 `grain_rate` 字段坑。`restart_nmos.ps1` 为重启脚本。

## 常用命令

```powershell
# 测试平台（GUI）
cd test_platform
python main.py

# 测试平台 headless
# 见 test_platform/README.md 末节（QueueRunner 用法）

# 老脚本独立运行（"脚本即插件"，单跑不依赖平台）
python net/udp_reboot_test.py --ip 192.168.13.159 --rounds 3

# NMOS 虚拟节点
python net/nmos_demo/nmos_all.py --registry 192.168.17.68:8235 --iface 192.168.17.166 --host vhd-166.local.

# YOLOv5 检测
conda activate yolov5_env
cd pytorch/yolov5
python detect.py --source data\images --weights yolov5s.pt --conf 0.25
```

## 代码规范

以下规范从现有代码提炼，新代码**必须遵守**：

### 文件与编码
- 文件头声明：`# -*- coding: utf-8 -*-`（新文件保留此惯例）。
- Windows 控制台中文输出兜底（入口文件）：
  ```python
  try:
      sys.stdout.reconfigure(encoding="utf-8")
      sys.stderr.reconfigure(encoding="utf-8")
  except Exception:
      pass
  ```
- 注释、docstring、日志、UI 文案**使用中文**；模块级 docstring 需写明用途与用法示例（含命令行调用方式）。

### 语言版本与风格
- 目标 Python 3.8：类型注解用 `typing` 风格（`Dict` / `List` / `Optional`），**不要**用 3.9+ 的 `dict[str, int]` 内建泛型或 3.10+ 的 `X | Y` 语法。
- 数据结构优先 `@dataclass`，状态枚举用 `Enum`。
- f-string 格式化（不用 `%` / `format`）。
- 模块级常量大写（`HERE` / `PY` / `SERVER_CMD`）。
- 相对导入不可用时，用 `sys.path.insert(0, ...)` 显式处理导入路径（仓库无统一包结构）。

### 脚本组织（重要约定）
- **顶层禁止执行代码**：可执行逻辑全部放进函数/类，文件底部保留 `if __name__ == "__main__":` 独立入口。
- **"脚本即插件"模式**（接入 test_platform 的标准做法，模板见 `net/udp_reboot_test.py`）：
  1. 顶层执行代码搬进 `run()` / `_main()`；
  2. `@register` 注册 `TestCase` 子类，声明 `id` / `name` / `category` / `description` / `params`；
  3. 参数用 `ParamDef` 声明、禁止硬编码 IP，参数值支持 `{device_ip}` 等占位符；
  4. 在 `test_platform/platform.json` 的 `"plugins"` 里登记文件相对路径；
  5. 长等待必须用 `self.sleep_interruptible()`（可中断），勿用裸 `time.sleep`。
- 长驻服务用多进程/线程托管时，需处理：启动前清理同名旧进程、端口就绪检测、子进程崩溃退避重启、Ctrl+C 级联停止（参考 `nmos_all.py`）。

### 日志与产物
- 运行日志落 `logs/`，测试报告落 `reports/report_*.json`，采集产物落 `output/`；这些目录内容 git 忽略。
- 关键调参/踩坑结论写进同目录 `*.md`（如 `NMOS虚拟节点调试记录.md`、各 `README.md`）。

### Git 约定
- 运行产物（`logs/`、`output/`、`reports/`）、`__pycache__/`、PyInstaller `build/` 产物、大模型权重不入库。
- 提交信息用中文简述改动（现有惯例）。
- 历史遗留：部分 `.pyc` 已被跟踪，新增文件勿再提交此类产物。

## 修改指引（给 Agent）

- 动 `test_platform/core/` 时注意兼容 headless 用法（README 末节的 `discover_from_config` + `QueueRunner` 是公开 API）。
- 动 `net/nmos_demo/html/` 下 JSON 前，先读 `NMOS虚拟节点调试记录.md` §8（audio source 的 `grain_rate` 会卡死 Blackmagic 发现流程）。
- `pytorch/yolov5/` 是上游框架的克隆，仅作使用与学习，勿大改框架内部代码。
- 老脚本重构优先选"原地重构"（方式二），不要搬家、不要改变独立可运行性。
- 新增测试项只需：建文件 → `@register` → 登记 `platform.json`，无需改平台代码。
