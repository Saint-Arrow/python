# -*- coding: utf-8 -*-
"""UDP 发送单条命令插件 —— "脚本即插件"（一份代码，两种用法）

向设备的 UDP 端口发送一条十六进制报文，可选等待并校验设备响应；
收到的响应写入 Context，下游测试项可用 {udp_resp_hex} 占位符引用。

用法 1：单独运行
    python udp_send_cmd.py
    python udp_send_cmd.py --ip 192.168.13.169 --msg 8101040003ff
    python udp_send_cmd.py --msg 8101040003ff --recv-wait 3

用法 2：被测试平台挂载
    test_platform/platform.json 的 "plugins" 列表登记本文件路径，
    平台启动时自动 import 本文件，@register 的类即出现在 UI 测试项列表。

约束：平台加载本文件时只做类注册、不执行测试动作（顶层无执行代码）。
"""

import binascii
import os
import socket
import sys
import time

# ---- 独立运行时把 test_platform 根目录加入 sys.path；被平台加载时不触发 ----
if __name__ == "__main__":
    _HERE = os.path.dirname(os.path.abspath(__file__))
    _PLATFORM = os.path.normpath(os.path.join(_HERE, "..", "test_platform"))
    if os.path.isdir(_PLATFORM):
        sys.path.insert(0, _PLATFORM)

from core.base import (  # noqa: E402
    Context, LogFn, ParamDef, TestCase, TestResult, TestStatus,
)
from core.registry import register  # noqa: E402


def parse_hex(hex_msg: str) -> bytes:
    """十六进制字符串转 bytes（容忍空格/换行/0x 前缀）。

    非法（含非 hex 字符、奇数长度、空）抛 ValueError。
    """
    h = "".join(hex_msg.split()).lower()
    if h.startswith("0x"):
        h = h[2:]
    if not h:
        raise ValueError("报文为空")
    try:
        return binascii.unhexlify(h)
    except binascii.Error as e:
        raise ValueError(f"非法十六进制报文: {hex_msg!r}（{e}）")


@register
class UdpSendCase(TestCase):
    id = "udp_send"
    name = "UDP 发送命令"
    category = "设备控制"
    description = ("向设备 UDP 端口发送一条十六进制报文；可选等待设备响应"
                   "并校验内容，产出 {udp_resp_hex}")
    params = [
        ParamDef("ip", "设备 IP", "192.168.13.169", "str",
                 "支持 {device_ip} 引用 mDNS 发现结果"),
        ParamDef("port", "UDP 端口", "1259", "int"),
        ParamDef("msg", "报文(hex)", "8101040003ff", "str",
                 "十六进制，可含空格/换行，如 81 01 04 00 03 FF"),
        ParamDef("recv_wait", "等响应(秒)", "0", "int",
                 "0=发送即完成；>0=等待设备回包，超时未收到判失败"),
        ParamDef("expect", "响应须包含(hex)", "", "str",
                 "如 9041；留空则只收不校验"),
    ]

    def run(self, ctx: Context, log: LogFn) -> TestResult:
        ip = self.p_str("ip")
        port = self.p_int("port", 1259)
        recv_wait = self.p_int("recv_wait", 0)
        expect = "".join(self.p_str("expect").split()).lower()

        try:
            data = parse_hex(self.p_str("msg"))
        except ValueError as e:
            return TestResult(TestStatus.ERROR, f"参数错误: {e}")

        msg_hex = data.hex()
        log(f"UDP -> {ip}:{port} 报文 {msg_hex}（{len(data)} 字节）"
            + (f"，等待响应 {recv_wait}s" if recv_wait > 0 else "，不等响应"))

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(data, (ip, port))
                if recv_wait <= 0:
                    return TestResult(
                        TestStatus.PASSED, f"报文已发送: {msg_hex}")

                # 等待响应：分片超时轮询，等待期间可被平台停止
                s.settimeout(0.2)
                deadline = time.time() + recv_wait
                resp = None
                while True:
                    if self.stop_requested:
                        return TestResult(
                            TestStatus.SKIPPED, "用户停止（等待响应中）")
                    if time.time() >= deadline:
                        break
                    try:
                        resp, _addr = s.recvfrom(65535)
                        break
                    except socket.timeout:
                        continue

                if resp is None:
                    return TestResult(
                        TestStatus.FAILED,
                        f"报文已发送，但 {recv_wait}s 内未收到设备响应")

                resp_hex = resp.hex()
                log(f"收到响应 {resp_hex}（{len(resp)} 字节）")

                if expect and expect not in resp_hex:
                    return TestResult(
                        TestStatus.FAILED,
                        f"响应不含期望字段 {expect}: {resp_hex}",
                        data={"udp_resp_hex": resp_hex})

                return TestResult(
                    TestStatus.PASSED,
                    f"报文已发送，收到响应 {resp_hex}"
                    + (f"（含 {expect}）" if expect else ""),
                    data={"udp_resp_hex": resp_hex})
        except OSError as e:
            return TestResult(
                TestStatus.ERROR, f"UDP 发送异常: {type(e).__name__}: {e}")


# ---------------- 单独运行入口 ----------------
def _main() -> None:
    import argparse
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description="UDP 发送单条命令（可独立运行，亦可被 test_platform 挂载）")
    ap.add_argument("--ip", default="192.168.13.169", help="设备 IP")
    ap.add_argument("--port", type=int, default=1259, help="UDP 端口")
    ap.add_argument("--msg", default="8101040003ff",
                    help="十六进制报文（可含空格）")
    ap.add_argument("--recv-wait", type=int, default=0,
                    help="等待响应秒数，0=发送即完成")
    args = ap.parse_args()

    case = UdpSendCase({
        "ip": args.ip, "port": str(args.port), "msg": args.msg,
        "recv_wait": str(args.recv_wait)})
    try:
        result = case.run(Context(), log=print)
    except KeyboardInterrupt:
        print("\n[中断] 用户 Ctrl+C")
        return
    print(f"[结果] {result.status.value}  {result.message}")


if __name__ == "__main__":
    _main()
