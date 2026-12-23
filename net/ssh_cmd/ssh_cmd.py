# -*- coding: utf-8 -*-
"""SSH 命令执行插件 —— "脚本即插件"（一份代码，两种用法）

通过 SSH 登录设备执行命令（支持多行多条，逐条执行），按退出码判断
通过/失败，可选关键字断言；整体输出写入 Context，下游测试项可用
{ssh_output} 占位符引用。

依赖：pip install paramiko

用法 1：单独运行
    python ssh_cmd.py
    python ssh_cmd.py --ip 192.168.13.169 --command "uname -a"
    python ssh_cmd.py --command "cd /tmp && ls -l"

用法 2：被测试平台挂载
    test_platform/platform.json 的 "plugins" 列表登记本文件路径，
    平台启动时自动 import 本文件，@register 的类即出现在 UI 测试项列表。
"""

import os
import sys
import time

# ---- 独立运行时把 test_platform 根目录加入 sys.path；被平台加载时不触发 ----
if __name__ == "__main__":
    _HERE = os.path.dirname(os.path.abspath(__file__))
    _PLATFORM = os.path.normpath(os.path.join(_HERE, "..", "..", "test_platform"))
    if os.path.isdir(_PLATFORM):
        sys.path.insert(0, _PLATFORM)

from core.base import (  # noqa: E402
    Context, LogFn, ParamDef, TestCase, TestResult, TestStatus,
)
from core.registry import register  # noqa: E402

# paramiko 缺失不阻断插件注册（与 registry 的容错策略一致），运行时才提示安装
try:
    import paramiko  # type: ignore
    HAS_PARAMIKO = True
except ImportError:
    paramiko = None
    HAS_PARAMIKO = False


class SshCommandTimeout(Exception):
    """命令在超时时间内没有执行结束。"""


def ssh_execute_command(host, port, user, password, command, timeout=10):
    """SSH 登录 host 执行单条命令，返回 (退出码, stdout, stderr)。

    - 命令结束等待带超时轮询，避免 recv_exit_status 无限期阻塞；
    - 输出按 UTF-8 解码，解码失败字符替换（不抛异常）；
    - 连接/认证/超时异常由调用方捕获处理。
    """
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, port=port, username=user, password=password,
                   timeout=timeout, look_for_keys=False, allow_agent=False)
    try:
        chan = client.get_transport().open_session()
        chan.settimeout(timeout)
        chan.exec_command(command)
        deadline = time.time() + timeout
        while not chan.exit_status_ready():
            if time.time() >= deadline:
                chan.close()
                raise SshCommandTimeout(
                    f"命令 {timeout}s 未结束: {command[:60]}")
            time.sleep(0.1)
        out, err = b"", b""
        while chan.recv_ready():
            out += chan.recv(65536)
        while chan.recv_stderr_ready():
            err += chan.recv_stderr(65536)
        exit_code = chan.recv_exit_status()
        return (exit_code,
                out.decode("utf-8", errors="replace"),
                err.decode("utf-8", errors="replace"))
    finally:
        client.close()


def _mask_password(pwd: str) -> str:
    """密码打码：本文件日志不落密码明文。"""
    if not pwd:
        return "(空)"
    return pwd[:1] + "***" if len(pwd) > 1 else "*"


@register
class SshCmdCase(TestCase):
    id = "ssh_cmd"
    name = "SSH 命令执行"
    category = "设备控制"
    description = ("SSH 登录设备执行命令（每行一条，逐条执行），"
                   "退出码非 0 判失败；可校验输出关键字，产出 {ssh_output}")
    params = [
        ParamDef("ip", "设备 IP", "192.168.13.169", "str",
                 "支持 {device_ip} 引用 mDNS 发现结果"),
        ParamDef("port", "SSH 端口", "22", "int"),
        ParamDef("user", "用户名", "root"),
        ParamDef("password", "密码", "Vhd301318"),
        ParamDef("command", "命令(每行一条)", "uname -a", "str",
                 "多行=多条命令逐条执行；# 开头行视为注释忽略"),
        ParamDef("timeout", "单条命令超时(秒)", "10", "int"),
        ParamDef("expect", "期望输出包含", "", "str",
                 "逗号分隔关键字，须全部出现在整体输出中；留空只校验退出码"),
    ]

    def run(self, ctx: Context, log: LogFn) -> TestResult:
        if not HAS_PARAMIKO:
            return TestResult(
                TestStatus.ERROR,
                "缺少 paramiko 库，请先执行: pip install paramiko")

        ip = self.p_str("ip")
        port = self.p_int("port", 22)
        user = self.p_str("user")
        password = self.p_str("password")
        timeout = self.p_int("timeout", 10)
        expect = self.p_str("expect")

        cmds = [ln.strip() for ln in self.p_str("command").splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
        if not cmds:
            return TestResult(TestStatus.SKIPPED, "命令为空，未执行")

        log(f"SSH {user}@{ip}:{port}（密码 {_mask_password(password)}），"
            f"共 {len(cmds)} 条命令，单条超时 {timeout}s")

        all_output = []
        for i, cmd in enumerate(cmds, 1):
            if self.stop_requested:
                return TestResult(TestStatus.SKIPPED,
                                  f"用户停止，已完成 {i - 1}/{len(cmds)} 条")
            log(f"[{i}/{len(cmds)}] $ {cmd}")
            try:
                code, out, err = ssh_execute_command(
                    ip, port, user, password, cmd, timeout)
            except SshCommandTimeout as e:
                log(f"    超时: {e}")
                return TestResult(
                    TestStatus.FAILED, f"第 {i} 条命令超时: {cmd}",
                    data={"ssh_exit_code": -1, "ssh_output": ""})
            except paramiko.AuthenticationException:
                return TestResult(TestStatus.FAILED,
                                  "认证失败（检查用户名/密码）")
            except Exception as e:  # noqa: BLE001 网络不通等统一报异常
                return TestResult(
                    TestStatus.ERROR,
                    f"SSH 连接/执行异常: {type(e).__name__}: {e}")

            if out.strip():
                for line in out.rstrip().splitlines():
                    log(f"    {line}")
            if err.strip():
                log(f"    [stderr] {err.strip()}")
            log(f"    退出码 {code}")
            all_output.append(out)

            if code != 0:
                return TestResult(
                    TestStatus.FAILED, f"第 {i} 条命令退出码 {code}: {cmd}",
                    data={"ssh_exit_code": code,
                          "ssh_output": "\n".join(all_output)})

        joined = "\n".join(all_output)
        # 关键字断言：逗号分隔，须全部命中
        keywords = [k.strip() for k in expect.split(",") if k.strip()]
        missing = [k for k in keywords if k not in joined]
        if missing:
            return TestResult(
                TestStatus.FAILED, f"输出缺少期望关键字: {missing}",
                data={"ssh_exit_code": 0, "ssh_output": joined})

        return TestResult(
            TestStatus.PASSED,
            f"{len(cmds)} 条命令全部执行成功"
            + (f"，关键字 {keywords} 均命中" if keywords else ""),
            data={"ssh_exit_code": 0, "ssh_output": joined[:20000]})


# ---------------- 单独运行入口 ----------------
def _main() -> None:
    import argparse
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    ap = argparse.ArgumentParser(
        description="SSH 命令执行（可独立运行，亦可被 test_platform 挂载）")
    ap.add_argument("--ip", default="192.168.13.169", help="设备 IP")
    ap.add_argument("--port", type=int, default=22, help="SSH 端口")
    ap.add_argument("--user", default="root", help="用户名")
    ap.add_argument("--password", default="Vhd301318", help="密码")
    ap.add_argument("--command", default="uname -a", help="要执行的命令")
    ap.add_argument("--timeout", type=int, default=10, help="单条命令超时(秒)")
    args = ap.parse_args()

    case = SshCmdCase({
        "ip": args.ip, "port": str(args.port), "user": args.user,
        "password": args.password, "command": args.command,
        "timeout": str(args.timeout)})
    print(f"[单独运行] {case.name} -> {args.user}@{args.ip}:{args.port}")
    try:
        result = case.run(Context(), log=print)
    except KeyboardInterrupt:
        print("\n[中断] 用户 Ctrl+C")
        return
    print(f"[结果] {result.status.value}  {result.message}")


if __name__ == "__main__":
    _main()
