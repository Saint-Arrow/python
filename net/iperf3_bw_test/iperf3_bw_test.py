# -*- coding: utf-8 -*-
"""
iperf3 带宽测试（TCP / UDP 两个测试项） - 测试平台插件 + 独立 CLI

目标: 对指定服务器(默认 192.168.13.169，服务端已运行 iperf3 -s)做带宽/质量测试。
默认参数按千兆(1000M)链路设定；百兆场景后续复用同一测试项、
只改参数(min_mbps/rate/checks 阈值)另存方案即可，无需改代码。

测试项（"脚本即插件"，登记于 test_platform/platform.json）:
- iperf3_tcp_bw : TCP 带宽测试，子项可勾选:
      up_single / down_single / up_parallel / down_parallel / bidir
  各子项独立判定 Mbps 阈值，全部通过才 PASS。
- iperf3_udp_bw : UDP 带宽/丢包/抖动测试，按方向(up,down)逐向打流，
  判定吞吐下限、丢包率上限、抖动上限；放宽阈值即为满载探测实例。

工具: iperf 3.7 (cygwin x64)，默认路径 F:\WORK\VHD_CWJ_File\tool\iperf3.7_64\iperf3.exe
本机实测结论(2026-12-02, 对向 192.168.13.169):
  - TCP 上/下行均达线速 ~935-955 Mbps，稳定可靠 → 带宽判定以 TCP 为准；
  - UDP 上行 400M 0% 丢包，但 -b 800M 时 cygwin 发送端只能发 ~505 Mbps(上限)；
  - UDP 下行(-R)原来默认 socket 接收缓冲只有 64KB，单流会突发丢包
    0.2~2.6%(与速率无关，TCP 下行 954M 佐证链路无辜)。实测 -w 4M 把缓冲
    提到 4MB 后单流丢包降到 0.01~0.02%；-P 8 + 每流 -b 50M(总量 400M)
    也能降到 0.1~0.3%。故 UDP 默认带 -w 4M，避免接收端配置不足误判链路。
说明: cygwin 版在 Win10 会打印 "Ignoring nonsense TCP MSS" 告警，无害；
      本脚本用 -J --logfile 把 JSON 结果与控制台告警分离，不受影响。
      iperf3 服务端一次只服务一个客户端，队列中的带宽测试项请勿并发。

单独运行:
    python iperf3_bw_test.py --server 192.168.13.169 --tcp
    python iperf3_bw_test.py --server 192.168.13.169 --udp --rate 800M
    python iperf3_bw_test.py --server 192.168.13.169 --udp --directions up,down
    python iperf3_bw_test.py --server 192.168.13.169 --tcp --checks up_single --duration 3
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from typing import Callable, List, Optional, Tuple

# ---- sys.path: 独立运行 / 被平台加载 / 被其他脚本导入 三种场景通用 ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_NET = os.path.normpath(os.path.join(_HERE, ".."))
if _NET not in sys.path:
    sys.path.insert(0, _NET)
_PLATFORM = os.path.normpath(os.path.join(_HERE, "..", "..", "test_platform"))
if os.path.isdir(_PLATFORM) and _PLATFORM not in sys.path:
    sys.path.insert(0, _PLATFORM)

from core.base import (  # noqa: E402
    Context, LogFn, ParamDef, TestCase, TestResult, TestStatus,
)
from core.registry import register  # noqa: E402

# ============ 默认配置（按千兆 1000M 链路设定） ============
DEFAULT_SERVER = "192.168.13.169"
DEFAULT_IPERF = r"F:\WORK\VHD_CWJ_File\tool\iperf3.7_64\iperf3.exe"
DEFAULT_PORT = 5201
DEFAULT_DURATION = 10        # 每个子项/方向测试时长(秒)
DEFAULT_PARALLEL = 8         # TCP 并行流数

# 千兆判定线: 理论 1000Mbps，扣以太网/TCP/IP 开销后实际 ~940-950
MIN_SINGLE = 850             # TCP 单流阈值
MIN_PARALLEL = 930           # TCP 并行阈值
MIN_BIDIR_EACH = 400         # 双向测试每方向阈值(合计约满载)

UDP_RATE = "400M"            # UDP 默认打流速率(上行实测 0% 丢包；cygwin 发送上限 ~505M)
UDP_MIN_MBPS = 380           # UDP 吞吐下限
UDP_MAX_LOSS_PCT = 0.5       # UDP 丢包率上限(%)
UDP_MAX_JITTER_MS = 2.0      # UDP 抖动上限(ms)
UDP_SOCK_BUF = "4M"          # UDP -w 接收缓冲，默认 4M(0=系统默认约 64KB，不推荐)

# 原始 iperf JSON 证据落盘目录(平台 output/ 下，git 忽略)
_OUTPUT_DIR = (os.path.join(_PLATFORM, "output", "iperf3")
               if os.path.isdir(_PLATFORM)
               else os.path.join(_HERE, "output"))

# 平台用 pythonw.exe 启动(无控制台)：Windows 会为控制台子进程 iperf3.exe
# 自动新建一个黑框；CREATE_NO_WINDOW 禁止弹窗，输出仍由 capture_output 捕获。
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # 非 Windows 上为 0

# TCP 子项固定执行顺序
_TCP_CHECK_ORDER = ["up_single", "down_single", "up_parallel",
                    "down_parallel", "bidir"]


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_iperf(iperf_path: str, server: str, port: int, extra_args: List[str],
              duration: int, log: Callable[[str], None]
              ) -> Tuple[Optional[dict], str]:
    """执行一次 iperf3 客户端测试，返回 (解析后的 JSON, 错误信息)。

    用 -J --logfile 把 JSON 结果写入文件，与 cygwin 控制台告警分离；
    原始 JSON 留在 output/iperf3/ 作证据。
    """
    if not os.path.isfile(iperf_path):
        return None, f"iperf3.exe 不存在: {iperf_path}"
    os.makedirs(_OUTPUT_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    logfile = os.path.join(_OUTPUT_DIR, f"iperf3_{stamp}.json")
    argv = ([iperf_path, "-c", server, "-p", str(port)] + list(extra_args)
            + ["-J", "--logfile", logfile])
    log("    cmd: " + " ".join(argv))
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              errors="replace", timeout=duration + 60,
                              creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return None, f"iperf3 超时(>{duration + 60}s)被强制结束"
    if proc.returncode != 0 and not os.path.isfile(logfile):
        return None, f"iperf3 退出码 {proc.returncode}: {(proc.stderr or '').strip()[:200]}"
    if not os.path.isfile(logfile):
        return None, "iperf3 未生成结果文件"
    try:
        with open(logfile, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except Exception as e:
        return None, f"结果 JSON 解析失败: {e}"
    if data.get("error"):
        return data, str(data["error"])
    return data, ""


def _tcp_rates(data: dict) -> dict:
    """提取 TCP 端到端速率: sum_sent=发送端, sum_received=接收端实测。"""
    end = (data or {}).get("end") or {}
    out = {}
    for key in ("sum_sent", "sum_received"):
        s = end.get(key) or {}
        if "bits_per_second" in s:
            out[key] = float(s["bits_per_second"])
    return out


def _interval_stats(data: dict) -> Optional[Tuple[float, float, float]]:
    """逐区间速率统计 (min, avg, max) Mbps，观察稳定性。"""
    rates = []
    for iv in (data or {}).get("intervals", []) or []:
        s = iv.get("sum") or {}
        if "bits_per_second" in s:
            rates.append(float(s["bits_per_second"]) / 1e6)
    if not rates:
        return None
    return min(rates), sum(rates) / len(rates), max(rates)


def _udp_stats(data: dict) -> dict:
    """提取 UDP 接收端统计: 吞吐/抖动/丢包率。"""
    end = (data or {}).get("end") or {}
    s = end.get("sum") or {}
    out = {}
    if "bits_per_second" in s:
        out["mbps"] = float(s["bits_per_second"]) / 1e6
    if "jitter_ms" in s:
        out["jitter_ms"] = float(s["jitter_ms"])
    if "lost_percent" in s:
        out["loss_pct"] = float(s["lost_percent"])
    return out


def _parse_list(text: str, known: List[str]) -> Tuple[List[str], str]:
    """解析逗号分隔子项列表并校验合法。返回 (列表, 错误信息)。"""
    items = [t.strip() for t in str(text).replace("，", ",").split(",")
             if t.strip()]
    if not items:
        return [], "列表为空"
    bad = [t for t in items if t not in known]
    if bad:
        return [], f"未知子项: {bad}（可选: {', '.join(known)}）"
    return items, ""


def _fmt_mbps(bps: float) -> str:
    return f"{bps / 1e6:.1f}"


# ============ 测试平台接入（"脚本即插件"） ============
@register
class IperfTcpBwCase(TestCase):
    """iperf3 TCP 带宽测试(默认千兆判定线)，子项可勾选。"""
    id = "iperf3_tcp_bw"
    name = "iperf3 TCP 带宽测试"
    category = "网络带宽"
    description = ("iperf3 TCP 带宽测试(默认按 1000M 链路判定)。子项: 单流上行/"
                   "单流下行/并行上行/并行下行/双向(--bidir)，各子项独立判定 "
                   "Mbps 阈值，全部通过才 PASS；百兆场景复用本项改阈值即可")
    params = [
        ParamDef("server", "服务器 IP", DEFAULT_SERVER, "str",
                 "服务端需已运行 iperf3 -s"),
        ParamDef("iperf_path", "iperf3.exe 路径", DEFAULT_IPERF),
        ParamDef("port", "端口", str(DEFAULT_PORT), "int"),
        ParamDef("duration", "每子项时长(秒)", str(DEFAULT_DURATION), "int"),
        ParamDef("parallel", "并行流数", str(DEFAULT_PARALLEL), "int"),
        ParamDef("checks", "子项(逗号分隔)",
                 "up_single,down_single,up_parallel,down_parallel",
                 "str", "可选: up_single/down_single/up_parallel/"
                        "down_parallel/bidir。bidir 需服务端 iperf3 支持"
                        "(当前 13.169 服务端较老，跑 bidir 会 Connection reset)"),
        ParamDef("min_single", "单流阈值(Mbps)", str(MIN_SINGLE), "float"),
        ParamDef("min_parallel", "并行阈值(Mbps)", str(MIN_PARALLEL), "float"),
        ParamDef("min_bidir_each", "双向每方向阈值(Mbps)", str(MIN_BIDIR_EACH),
                 "float", "双向同时打流，两方向各判此线，合计约满载"),
    ]

    def run(self, ctx: Context, log: LogFn) -> TestResult:
        server = self.p_str("server")
        iperf_path = self.p_str("iperf_path")
        port = self.p_int("port", DEFAULT_PORT)
        duration = max(1, self.p_int("duration", DEFAULT_DURATION))
        parallel = max(1, self.p_int("parallel", DEFAULT_PARALLEL))
        min_single = self.p_float("min_single", MIN_SINGLE)
        min_parallel = self.p_float("min_parallel", MIN_PARALLEL)
        min_bidir = self.p_float("min_bidir_each", MIN_BIDIR_EACH)

        checks, err = _parse_list(self.p_str("checks"), _TCP_CHECK_ORDER)
        if err:
            return TestResult(TestStatus.FAILED, f"参数错误: {err}")
        log(f"目标 {server}:{port}  TCP 子项: {checks}  时长 {duration}s")

        thresholds = {"up_single": min_single, "down_single": min_single,
                      "up_parallel": min_parallel, "down_parallel": min_parallel,
                      "bidir": min_bidir}
        labels = {"up_single": "单流上行", "down_single": "单流下行",
                  "up_parallel": f"并行上行(P{parallel})",
                  "down_parallel": f"并行下行(P{parallel})",
                  "bidir": f"双向(bidir,P{parallel})"}

        results = []   # [(check, pass, detail)]
        for check in [c for c in _TCP_CHECK_ORDER if c in checks]:
            if self.stop_requested:
                return TestResult(TestStatus.SKIPPED, "用户停止",
                                  data=self._data(results))
            log(f"----- {labels[check]} (阈值 {thresholds[check]:.0f} Mbps) -----")
            args = ["-t", str(duration)]
            if check in ("up_parallel", "down_parallel", "bidir"):
                args += ["-P", str(parallel)]
            if check in ("down_single", "down_parallel"):
                args += ["-R"]
            if check == "bidir":
                args += ["--bidir"]

            data, err = run_iperf(iperf_path, server, port, args, duration, log)
            if err:
                log(f"  执行失败: {err}")
                results.append((check, False, f"执行失败: {err}"))
                continue

            rates = _tcp_rates(data)
            if check == "bidir":
                fwd, rev = rates.get("sum_sent"), rates.get("sum_received")
                if fwd is None or rev is None:
                    results.append((check, False, "结果缺少双向速率字段"))
                    continue
                ok = fwd / 1e6 >= min_bidir and rev / 1e6 >= min_bidir
                detail = (f"客户端→服务器 {_fmt_mbps(fwd)} Mbps / "
                          f"服务器→客户端 {_fmt_mbps(rev)} Mbps "
                          f"(每方向 ≥{min_bidir:.0f})")
            else:
                bps = rates.get("sum_received", rates.get("sum_sent"))
                if bps is None:
                    results.append((check, False, "结果缺少速率字段"))
                    continue
                ok = bps / 1e6 >= thresholds[check]
                detail = f"{_fmt_mbps(bps)} Mbps (≥{thresholds[check]:.0f})"
                st = _interval_stats(data)
                if st:
                    detail += f"，区间 min/avg/max {st[0]:.0f}/{st[1]:.0f}/{st[2]:.0f}"
            log(f"  => {'PASS' if ok else 'FAIL'}  {detail}")
            results.append((check, ok, detail))

        if self.stop_requested:
            return TestResult(TestStatus.SKIPPED, "用户停止",
                              data=self._data(results))

        n_pass = sum(1 for _, ok, _ in results if ok)
        if n_pass == len(results):
            msg = "; ".join(f"{labels[c]}: {d}" for c, ok, d in results if ok)
            return TestResult(TestStatus.PASSED,
                              f"{n_pass}/{len(results)} 子项通过: {msg}",
                              data=self._data(results))
        fails = "; ".join(f"{labels[c]}: {d}" for c, ok, d in results if not ok)
        return TestResult(
            TestStatus.FAILED,
            f"通过 {n_pass}/{len(results)}，失败: {fails}",
            data=self._data(results))

    @staticmethod
    def _data(results) -> dict:
        return {"iperf_tcp_results": [{"check": c, "pass": ok, "detail": d}
                                      for c, ok, d in results]}


@register
class IperfUdpBwCase(TestCase):
    """iperf3 UDP 带宽/丢包/抖动测试，按方向逐向打流与判定。"""
    id = "iperf3_udp_bw"
    name = "iperf3 UDP 带宽/丢包/抖动测试"
    category = "网络带宽"
    description = ("iperf3 UDP 打流(默认上行 400M)，按方向逐向测试，判定: "
                   "吞吐≥min_mbps、丢包率≤max_loss_pct、抖动≤max_jitter_ms。"
                   "默认带 -w 4M 放大 socket 接收缓冲，避免本机 64KB 默认缓冲"
                   "在突发时丢包导致误判链路；设 sock_buf=0 可恢复系统默认。"
                   "百兆场景复用本项改 rate/min_mbps 即可")
    params = [
        ParamDef("server", "服务器 IP", DEFAULT_SERVER, "str",
                 "服务端需已运行 iperf3 -s"),
        ParamDef("iperf_path", "iperf3.exe 路径", DEFAULT_IPERF),
        ParamDef("port", "端口", str(DEFAULT_PORT), "int"),
        ParamDef("duration", "每方向时长(秒)", str(DEFAULT_DURATION), "int"),
        ParamDef("rate", "打流速率", UDP_RATE, "str",
                 "如 800M / 1000M / 500M；满载探测用 1000M 并放宽阈值"),
        ParamDef("directions", "方向(逗号分隔)", "up", "str",
                 "up=本机→服务器, down=服务器→本机(-R)。可写 up,down 同时测两向"),
        ParamDef("sock_buf", "socket 缓冲(-w)", UDP_SOCK_BUF, "str",
                 "默认 4M；0=使用系统默认(约 64KB，突发丢包，不推荐)。"
                 "实测 4M 可把单流下行丢包从 0.2~2.6% 压到 0.01~0.02%"),
        ParamDef("min_mbps", "吞吐下限(Mbps)", str(UDP_MIN_MBPS), "float",
                 "设 0 表示不判定吞吐"),
        ParamDef("max_loss_pct", "丢包率上限(%)", str(UDP_MAX_LOSS_PCT), "float",
                 "设 100 表示不判定丢包"),
        ParamDef("max_jitter_ms", "抖动上限(ms)", str(UDP_MAX_JITTER_MS),
                 "float", "设 0 表示不判定抖动"),
        ParamDef("packet_len", "包长(字节,0=默认)", "0", "int",
                 "如 200 做小包转发测试"),
    ]

    def run(self, ctx: Context, log: LogFn) -> TestResult:
        server = self.p_str("server")
        iperf_path = self.p_str("iperf_path")
        port = self.p_int("port", DEFAULT_PORT)
        duration = max(1, self.p_int("duration", DEFAULT_DURATION))
        rate = self.p_str("rate").strip() or UDP_RATE
        min_mbps = self.p_float("min_mbps", UDP_MIN_MBPS)
        max_loss = self.p_float("max_loss_pct", UDP_MAX_LOSS_PCT)
        max_jitter = self.p_float("max_jitter_ms", UDP_MAX_JITTER_MS)
        pkt_len = self.p_int("packet_len", 0)
        sock_buf = self.p_str("sock_buf").strip() or UDP_SOCK_BUF

        directions, err = _parse_list(self.p_str("directions"), ["up", "down"])
        if err:
            return TestResult(TestStatus.FAILED, f"参数错误: {err}")
        log(f"目标 {server}:{port}  UDP {rate}  方向: {directions}  "
            f"时长 {duration}s  缓冲(-w): {sock_buf}(0=系统默认)  "
            f"判定: ≥{min_mbps:.0f}Mbps / "
            f"丢包≤{max_loss}% / 抖动≤{max_jitter}ms")

        results = []   # [(direction, pass, detail)]
        for d in directions:
            if self.stop_requested:
                return TestResult(TestStatus.SKIPPED, "用户停止",
                                  data=self._data(results))
            label = "本机→服务器" if d == "up" else "服务器→本机(-R)"
            log(f"----- {label} -----")
            args = ["-u", "-b", rate, "-t", str(duration)]
            if sock_buf and sock_buf != "0":
                args += ["-w", sock_buf]
            if pkt_len > 0:
                args += ["-l", str(pkt_len)]
            if d == "down":
                args += ["-R"]

            data, err = run_iperf(iperf_path, server, port, args, duration, log)
            if err:
                log(f"  执行失败: {err}")
                results.append((d, False, f"执行失败: {err}"))
                continue

            st = _udp_stats(data)
            if "mbps" not in st:
                results.append((d, False, "结果缺少 UDP 统计字段"))
                continue
            problems = []
            if min_mbps > 0 and st["mbps"] < min_mbps:
                problems.append(f"吞吐 {st['mbps']:.1f} < {min_mbps:.0f} Mbps")
            if "loss_pct" in st and max_loss < 100 and st["loss_pct"] > max_loss:
                problems.append(f"丢包 {st['loss_pct']:.3f}% > {max_loss}%")
            if ("jitter_ms" in st and max_jitter > 0
                    and st["jitter_ms"] > max_jitter):
                problems.append(f"抖动 {st['jitter_ms']:.2f} > {max_jitter} ms")
            detail = (f"吞吐 {st.get('mbps', 0):.1f} Mbps，"
                      f"丢包 {st.get('loss_pct', float('nan')):.3f}%，"
                      f"抖动 {st.get('jitter_ms', float('nan')):.2f} ms")
            ok = not problems
            if problems:
                detail += "；不达标: " + "; ".join(problems)
            log(f"  => {'PASS' if ok else 'FAIL'}  {detail}")
            results.append((d, ok, detail))

        if self.stop_requested:
            return TestResult(TestStatus.SKIPPED, "用户停止",
                              data=self._data(results))

        n_pass = sum(1 for _, ok, _ in results if ok)
        labels = {"up": "上行", "down": "下行"}
        if n_pass == len(results):
            msg = "; ".join(f"{labels[d]}: {det}" for d, ok, det in results)
            return TestResult(TestStatus.PASSED,
                              f"{n_pass}/{len(results)} 方向通过: {msg}",
                              data=self._data(results))
        fails = "; ".join(f"{labels[d]}: {det}" for d, ok, det in results if not ok)
        return TestResult(
            TestStatus.FAILED,
            f"通过 {n_pass}/{len(results)}，失败: {fails}",
            data=self._data(results))

    @staticmethod
    def _data(results) -> dict:
        return {"iperf_udp_results": [{"direction": d, "pass": ok, "detail": det}
                                      for d, ok, det in results]}


# ============ 独立运行入口 ============
def _run_case(case_id: str, params: dict) -> int:
    from core.registry import create
    case = create(case_id, params)
    if case is None:
        print(f"测试项未注册: {case_id}")
        return 2
    print("=" * 60)
    print(f"  {case.name}  {now()}")
    print("=" * 60)
    result = case.run(Context(), print)
    print(f"\n[{now()}] 结果: {result.status.value}  {result.message}")
    return 0 if result.status == TestStatus.PASSED else 1


def main() -> None:
    parser = argparse.ArgumentParser(
        description="iperf3 带宽测试（TCP/UDP，默认千兆判定线，需服务端先运行 iperf3 -s）")
    parser.add_argument("--server", default=DEFAULT_SERVER,
                        help=f"服务器 IP (默认: {DEFAULT_SERVER})")
    parser.add_argument("--iperf", default=DEFAULT_IPERF,
                        help="iperf3.exe 路径")
    parser.add_argument("--tcp", action="store_true", help="跑 TCP 带宽测试")
    parser.add_argument("--udp", action="store_true", help="跑 UDP 质量测试")
    parser.add_argument("--rate", default=UDP_RATE, help=f"UDP 打流速率 (默认: {UDP_RATE})")
    parser.add_argument("--checks", default="up_single,down_single,up_parallel,"
                                            "down_parallel",
                        help="TCP 子项(逗号分隔，bidir 需服务端支持)")
    parser.add_argument("--directions", default="up", help="UDP 方向(逗号分隔, 默认 up)")
    parser.add_argument("--sock-buf", default=UDP_SOCK_BUF,
                        help=f"UDP socket 缓冲(-w，默认 {UDP_SOCK_BUF}；0=系统默认)")
    parser.add_argument("--duration", type=int, default=DEFAULT_DURATION,
                        help=f"每子项/方向时长秒数 (默认: {DEFAULT_DURATION})")
    parser.add_argument("--parallel", type=int, default=DEFAULT_PARALLEL,
                        help=f"TCP 并行流数 (默认: {DEFAULT_PARALLEL})")
    args = parser.parse_args()

    if not (args.tcp or args.udp):
        args.tcp = args.udp = True
    rc = 0
    if args.tcp:
        rc = _run_case("iperf3_tcp_bw", {
            "server": args.server, "iperf_path": args.iperf,
            "duration": str(args.duration), "parallel": str(args.parallel),
            "checks": args.checks})
    if args.udp and rc == 0:
        rc = _run_case("iperf3_udp_bw", {
            "server": args.server, "iperf_path": args.iperf,
            "duration": str(args.duration), "rate": args.rate,
            "directions": args.directions, "sock_buf": args.sock_buf})
    sys.exit(rc)


if __name__ == "__main__":
    main()
