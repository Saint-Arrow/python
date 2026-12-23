#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用多服务编排启动器（Windows 优先，跨平台可用）。

用法:
    python base/service_launcher.py -f <services.json>          # 单个清单
    python base/service_launcher.py -f <目录>                    # 拉起目录下全部 services_*.json
    python base/service_launcher.py -f a.json -f b.json         # 多个清单合并

JSON 清单约定（见 company_conf/services_*.json 示例）:
{
  "name": "可选标题",
  "log_dir": "<CONF>/logs",              # 各服务日志目录，可选
  "cleanup": [                          # 启动前清理遗留同名进程，可选
    {"image": "python.exe", "match": "nmos_(server|mdns|register)\\.py"}
  ],
  "services": [
    {
      "name": "server",                 # 标识，用于日志文件名与 depends_on
      "cmd": ["<PY>", "<ROOT>/net/nmos_demo/nmos_server.py", "8090"],
      "cwd": "<ROOT>/net/nmos_demo",    # 工作目录，默认 <CONF>
      "env": {"KEY": "VAL"},            # 追加环境变量，可选
      "depends_on": ["server"],         # 依赖的服务（按顺序在其后启动）
      "ready": {"http": "http://...", "timeout": 10},  # 或 {"tcp": "host:port"}
      "delay": 1.0,                     # 启动后固定等待秒数（无 ready 时用）
      "daemon": false,                  # true=进程自行后台化(如 nginx)，不监控/不重启
      "restart": true,                  # 崩溃自动重启，默认同 !daemon
      "stop_cmd": ["<ROOT>/net/nginx_st2110_license/nginx.exe", "-s", "stop"]
    }
  ]
}

占位符:
    <CONF>  当前 JSON 清单所在目录（如 company_conf），配置/数据文件放这里
    <DIR>   <CONF> 的兼容别名（同上）
    <PY>    当前 Python 解释器(sys.executable)
    <ROOT>  工作区根目录(base 的上级)

设计要点:
  - 按清单顺序、清单内 services 数组顺序逐个启动，每个等 ready/delay 后再起下一个
  - 普通前台服务用 Popen 后台化并挂在独立进程组，Ctrl+C 时级联停止整棵进程树
  - daemon 服务(nginx)启动即自行后台返回，不按 poll() 判活、不做重启，用 stop_cmd 停
  - 每个服务 stdout/stderr 重定向到独立日志，后台运行也能查错
  - JSON 以 utf-8-sig 读取，兼容 Windows 编辑器带 BOM 的保存
"""

import argparse
import glob
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

IS_WIN = os.name == "nt"
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def expand(value, conf_dir):
    """展开占位符；支持 str / list / dict 递归。"""
    if isinstance(value, str):
        return (value.replace("<CONF>", conf_dir)
                     .replace("<DIR>", conf_dir)
                     .replace("<PY>", sys.executable)
                     .replace("<ROOT>", ROOT))
    if isinstance(value, list):
        return [expand(x, conf_dir) for x in value]
    if isinstance(value, dict):
        return {k: expand(v, conf_dir) for k, v in value.items()}
    return value


def collect_manifests(targets):
    """-f 可传单个 json、目录(收集 services_*.json)或多个路径。返回 [(path, cfg)]。"""
    files = []
    for t in targets:
        if os.path.isdir(t):
            files.extend(sorted(glob.glob(os.path.join(t, "services_*.json"))))
        else:
            files.append(t)
    manifests = []
    for path in files:
        path = os.path.abspath(path)
        conf_dir = os.path.dirname(path)
        with open(path, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
        manifests.append((conf_dir, cfg))
    return manifests


def cleanup_old(cleanup, conf_dir):
    """启动前按命令行正则清理遗留进程，释放端口/避免重复注册。"""
    if not cleanup:
        return
    for rule in cleanup:
        image = rule["image"]
        pattern = rule["match"]
        try:
            ps = (
                "Get-CimInstance Win32_Process -Filter \"Name='%s'\" | "
                "Where-Object {$_.CommandLine -match '%s'} | "
                "ForEach-Object { $_.ProcessId }" % (image, pattern)
            )
            out = subprocess.check_output(
                ["powershell", "-NoProfile", "-Command", ps],
                text=True, stderr=subprocess.DEVNULL)
            for line in out.split():
                pid = line.strip()
                if pid.isdigit():
                    subprocess.run(["taskkill", "/PID", pid, "/F", "/T"],
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
            print("[LAUNCH] 已清理遗留进程: %s / %s" % (image, pattern))
        except Exception as e:
            print("[LAUNCH] 清理 %s 跳过: %s" % (image, e))


def wait_ready(ready, timeout=10):
    """等待 HTTP / TCP 就绪。"""
    if not ready:
        return True
    deadline = time.time() + timeout
    if "http" in ready:
        url = ready["http"]
        while time.time() < deadline:
            try:
                urllib.request.urlopen(url, timeout=1)
                return True
            except Exception:
                time.sleep(0.3)
        return False
    if "tcp" in ready:
        host, port = ready["tcp"].rsplit(":", 1)
        while time.time() < deadline:
            try:
                with socket.create_connection((host, int(port)), timeout=1):
                    return True
            except Exception:
                time.sleep(0.3)
        return False
    return True


def kill_tree(proc):
    """终止进程及其子进程树。"""
    if proc.poll() is not None:
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/F", "/T"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            proc.terminate()
        except Exception:
            pass


def spawn(svc, log_dir):
    cmd = svc["cmd"]
    cwd = svc["cwd"]
    env = None
    if svc.get("env"):
        env = os.environ.copy()
        env.update(svc["env"])

    out = None
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        out = open(os.path.join(log_dir, svc["name"] + ".log"), "ab")

    flags = NEW_GROUP
    if IS_WIN:
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.Popen(cmd, cwd=cwd, env=env, stdout=out,
                            stderr=subprocess.STDOUT if out else None,
                            creationflags=flags)


def main():
    ap = argparse.ArgumentParser(description="多服务编排启动器")
    ap.add_argument("-f", "--file", action="append", required=True,
                    help="服务清单 JSON 或目录（收集 services_*.json），可重复指定")
    ap.add_argument("--no-restart", action="store_true", help="禁用崩溃自动重启")
    args = ap.parse_args()

    manifests = collect_manifests(args.file)
    if not manifests:
        print("[LAUNCH] 未找到任何 services_*.json")
        return

    # 合并所有清单：先清理旧进程，再把占位符全部展开成具体值
    plan = []  # 每个元素是一条已展开的 svc 字典，附 _log_dir
    for conf_dir, cfg in manifests:
        cleanup_old(expand(cfg.get("cleanup", []), conf_dir), conf_dir)
        log_dir = expand(cfg.get("log_dir", "<CONF>/logs"), conf_dir)
        print("[LAUNCH] 清单: %s (%d 个服务)" % (cfg.get("name", "services"), len(cfg["services"])))
        for raw in cfg["services"]:
            svc = expand(raw, conf_dir)
            svc["cwd"] = svc.get("cwd", conf_dir)
            svc["_log_dir"] = log_dir
            plan.append(svc)

    print("[LAUNCH] 合计 %d 个服务，按顺序拉起；Ctrl+C 级联停止全部。" % len(plan))
    live = {}       # name -> Popen (仅非 daemon)
    ready_map = {}  # name -> svc 的 ready 定义，供 depends_on 复用

    for svc in plan:
        name = svc["name"]
        for dep in svc.get("depends_on", []):
            if dep in ready_map and ready_map[dep]:
                ok = wait_ready(ready_map[dep],
                                float(ready_map[dep].get("timeout", 10)))
                if not ok:
                    print("[LAUNCH] 警告: 依赖 %s 未就绪，仍继续启动 %s" % (dep, name))
        p = spawn(svc, svc["_log_dir"])
        daemon = bool(svc.get("daemon", False))
        if not daemon:
            live[name] = p
        ready_map[name] = svc.get("ready")
        print("[LAUNCH] %-10s pid=%-7s %s" % (name, p.pid, "(daemon)" if daemon else ""))
        if ready_map[name]:
            ok = wait_ready(ready_map[name],
                            float(ready_map[name].get("timeout", 10)))
            print("[LAUNCH] %-10s ready=%s" % (name, ok))
        elif svc.get("delay"):
            time.sleep(float(svc["delay"]))

    # 看护循环：仅对非 daemon 且开启 restart 的服务做崩溃重启
    try:
        while True:
            time.sleep(1)
            if args.no_restart:
                continue
            for svc in plan:
                name = svc["name"]
                if svc.get("daemon", False) or svc.get("restart", True) is False:
                    continue
                p = live.get(name)
                if p is not None and p.poll() is not None:
                    print("[LAUNCH] %s 退出(code=%s)，2s 后重启"
                          % (name, p.returncode))
                    time.sleep(2)
                    live[name] = spawn(svc, svc["_log_dir"])
                    print("[LAUNCH] %-10s restarted pid=%d"
                          % (name, live[name].pid))
                    if svc.get("ready"):
                        wait_ready(svc["ready"], float(svc["ready"].get("timeout", 10)))
    except KeyboardInterrupt:
        print("\n[LAUNCH] 收到 Ctrl+C，正在停止子进程...")
    finally:
        for svc in reversed(plan):
            name = svc["name"]
            if svc.get("daemon", False) and svc.get("stop_cmd"):
                cwd = svc["cwd"]
                subprocess.run(svc["stop_cmd"], cwd=cwd,
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL)
                print("[LAUNCH] %-10s stopped via stop_cmd" % name)
            elif name in live:
                kill_tree(live[name])
                print("[LAUNCH] %-10s killed" % name)
        print("[LAUNCH] 已停止全部服务")


if __name__ == "__main__":
    main()
