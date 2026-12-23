# -*- coding: utf-8 -*-
"""ModelSim Web MVP - zero-dependency standard-library HTTP service.

Flow:
  POST /submit  -> upload source + do files -> enqueue
  single worker -> vsim -c -do wrapper.do (auto VCD capture, user do untouched)
  GET /job/<id> -> report + transcript + download buttons
"""
import argparse
import os
import re
import sys
import json
import time
import uuid
import queue
import shutil
import subprocess
import threading
import html
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from email.parser import BytesParser
from email import policy
from urllib.parse import urlparse, unquote

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.path.join(BASE_DIR, "jobs")
VSIM = r"C:\Program Files\modelsim\win64\vsim.exe"
HOST = "0.0.0.0"
PORT = int(os.environ.get("MODELSIM_WEB_PORT", "8080"))

# Load .env for optional SSH dispatch to the ModelSim host.
# Default search paths keep direct runs / unit tests working; --env overrides explicitly.
DEFAULT_ENV_CANDIDATES = (
    os.path.join(os.path.dirname(BASE_DIR), ".env"),
    os.path.join(BASE_DIR, ".env"),
)


def load_env(path=None):
    """读取 .env 为 dict；path 为 None 时按默认候选路径查找。"""
    candidates = (path,) if path else DEFAULT_ENV_CANDIDATES
    result = {}
    for cand in candidates:
        if cand and os.path.isfile(cand):
            with open(cand, "r", encoding="utf-8-sig") as _f:
                for _line in _f:
                    _line = _line.strip()
                    if "=" in _line and not _line.startswith("#"):
                        _k, _v = _line.split("=", 1)
                        result[_k.strip()] = _v.strip()
            break
    return result


ENV = load_env()
MAX_FILE_BYTES = 2 * 1024 * 1024        # 2 MB per file
MAX_TOTAL_BYTES = 20 * 1024 * 1024      # 20 MB per submission
MAX_FILES = 40
SIM_TIMEOUT = 300                        # seconds

ALLOWED_EXT = {".v", ".sv", ".vhd", ".vhdl", ".vh", ".svh", ".do", ".tcl", ".txt", ".hex", ".mem"}
# Defense in depth only (Tcl is expressive; never treat this as the sole sandbox).
DO_DENY = re.compile(
    r"\b(exec|open|source|eval|catch\s*\{?\s*exec|fconfigure|file\s+(delete|copy|rename|mkdir|attributes)|"
    r"cd\s|pwd|env\(|exec\s)|([A-Za-z]:[\\/])|(\.\.[\\/])",
    re.IGNORECASE,
)

job_queue = queue.Queue()
jobs_lock = threading.Lock()

WRAPPER_TCL = """# Auto-generated VCD capture wrapper (user do-file is executed untouched)
rename run _ms_orig_run
proc run {args} {
    if {![info exists ::_ms_vcd_on]} {
        catch {vcd file sim.vcd}
        catch {vcd add -r /*}
        set ::_ms_vcd_on 1
    }
    return [uplevel 1 _ms_orig_run $args]
}
rename quit _ms_orig_quit
proc quit {args} {
    catch {vcd close}
    return [uplevel 1 _ms_orig_quit $args]
}
do "%s"
quit -f
"""


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def job_path(job_id, *parts):
    return os.path.join(JOBS_DIR, job_id, *parts)


def load_job(job_id):
    p = job_path(job_id, "report.json")
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_job(job_id, data):
    with open(job_path(job_id, "report.json"), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def parse_multipart(content_type, body):
    """Return list of (field_name, filename, bytes)."""
    raw = ("Content-Type: " + content_type + "\r\nMIME-Version: 1.0\r\n\r\n").encode("latin-1") + body
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    items = []
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        data = part.get_payload(decode=True) or b""
        items.append((name, filename, data))
    return items


def analyze_transcript(text):
    errors = len(re.findall(r"\*\*\s*Error", text, re.IGNORECASE))
    warnings = len(re.findall(r"\*\*\s*(Warning|Note:.*vsim-)", text, re.IGNORECASE))
    comp_err = re.findall(r"#\s*Errors:\s*(\d+),\s*Warnings:\s*(\d+)", text)
    last_comp = comp_err[-1] if comp_err else None
    passed = bool(re.search(r"SIM_PASS", text))
    failed = bool(re.search(r"SIM_FAIL", text))
    finished = bool(re.search(r"\$finish", text))
    if failed:
        verdict = "FAIL"
    elif passed:
        verdict = "PASS"
    elif errors or (last_comp and int(last_comp[0]) > 0):
        verdict = "ERROR"
    elif finished:
        verdict = "FINISHED"
    else:
        verdict = "UNKNOWN"
    return {
        "verdict": verdict,
        "errors": errors,
        "warnings": warnings,
        "last_compile_errors": int(last_comp[0]) if last_comp else None,
        "last_compile_warnings": int(last_comp[1]) if last_comp else None,
        "finished": finished,
    }


def _decode(b):
    for enc in ("utf-8", "gbk"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode("utf-8", errors="replace")


def ssh_connect(timeout=15):
    import paramiko
    host = ENV.get("ssh_server")
    if not host:
        raise RuntimeError("未配置 ssh_server")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(host, username=ENV.get("user", "Administrator"),
                   password=ENV.get("password", ""), timeout=timeout,
                   allow_agent=False, look_for_keys=False)
    return client


def remote_work_dir(job_id):
    user = ENV.get("user", "Administrator")
    return "C:\\Users\\%s\\modelsim_web_remote\\%s" % (user, job_id)


_status_cache = {"ts": 0.0, "online": False, "detail": "", "mode": "ssh"}
STATUS_TTL = 30


def server_status():
    """Return cached online state of the ModelSim backend (local or SSH)."""
    if os.path.isfile(VSIM):
        return {"online": True, "detail": "本地 ModelSim", "mode": "local"}
    host = ENV.get("ssh_server", "")
    if time.time() - _status_cache["ts"] < STATUS_TTL and _status_cache["mode"] == "ssh":
        return dict(_status_cache)
    res = {"online": False, "detail": "SSH 离线: %s" % (host or "未配置 ssh_server"),
           "mode": "ssh", "host": host, "ts": time.time()}
    if host:
        try:
            c = ssh_connect(timeout=6)
            _, out, _ = c.exec_command("hostname", timeout=6)
            hn = _decode(out.read()).strip()
            c.close()
            res = {"online": True, "detail": "%s (%s)" % (hn, host),
                   "mode": "ssh", "host": host, "ts": time.time()}
        except Exception as ex:
            res["detail"] = "SSH 离线: %s" % str(ex)[:90]
    _status_cache.clear()
    _status_cache.update(res)
    return res


def remove_remote_job_dir(job_id):
    """Remove remote simulation dir for job_id. Return (ok, detail).

    Only when remote removal succeeds (or no remote dir exists) should the local
    job be deleted; otherwise the job is kept and shown.
    """
    if os.path.isfile(VSIM):
        return True, "本地模式，无远端目录"
    rwork = remote_work_dir(job_id)
    try:
        c = ssh_connect(timeout=15)
        cmd = 'if exist "%s" rd /s /q "%s" & if exist "%s" exit /b 1 & exit /b 0' % (rwork, rwork, rwork)
        _, out, err = c.exec_command(cmd, timeout=60)
        code = out.channel.recv_exit_status()
        msg = _decode(err.read()).strip() or _decode(out.read()).strip()
        c.close()
        if code == 0:
            return True, "远端仿真目录已移除"
        return False, "远端目录移除失败 (exit %d): %s" % (code, msg[:180])
    except Exception as ex:
        return False, "SSH 连接/移除失败: %s" % str(ex)[:180]


def execute_simulation(work):
    """Run vsim in work dir. Local if VSIM exists here, else dispatch over SSH.

    Returns (transcript, exit_code, timed_out).
    """
    if os.path.isfile(VSIM):
        try:
            proc = subprocess.run(
                [VSIM, "-c", "-do", "_wrapper.do"],
                cwd=work,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=SIM_TIMEOUT,
            )
            return proc.stdout.decode("utf-8", errors="replace"), proc.returncode, False
        except subprocess.TimeoutExpired as e:
            out = e.stdout or b""
            txt = _decode(out) if isinstance(out, bytes) else str(out)
            txt += "\n** TIMEOUT: simulator exceeded %d seconds **\n" % SIM_TIMEOUT
            try:
                subprocess.run(["taskkill", "/F", "/T", "/FI", "IMAGENAME eq vsim.exe"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            except Exception:
                pass
            return txt, -1, True

    # Remote dispatch via SSH (requires paramiko + .env ssh_server/user/password)
    import paramiko
    host = ENV.get("ssh_server")
    if not host:
        raise RuntimeError("本机无 vsim.exe，且 .env 未配置 ssh_server 无法派发到远程 ModelSim")
    rvsim = ENV.get("modelsim_path", r"C:\Program Files\modelsim\win64").rstrip("\\") + r"\vsim.exe"
    job_id = os.path.basename(os.path.dirname(work))
    rwork = remote_work_dir(job_id)

    client = ssh_connect(timeout=20)
    try:
        sftp = client.open_sftp()
        def mkdir_r(p):
            try:
                sftp.stat(p)
            except IOError:
                mkdir_r(p.rsplit("\\", 1)[0]) if "\\" in p else None
                sftp.mkdir(p)
        mkdir_r(rwork)
        for name in os.listdir(work):
            lp = os.path.join(work, name)
            if os.path.isfile(lp):
                sftp.put(lp, rwork + "\\" + name)
        cmd = 'cd /d "%s" && "%s" -c -do _wrapper.do' % (rwork, rvsim)
        timed_out = False
        try:
            _, out, _ = client.exec_command(cmd, timeout=SIM_TIMEOUT)
            transcript = _decode(out.read())
            code = out.channel.recv_exit_status()
        except paramiko.SSHException as e:
            transcript = "** TIMEOUT/SSH ERROR: %s **\n" % e
            code = -1
            timed_out = True
            try:
                client.exec_command("taskkill /F /T /FI \"IMAGENAME eq vsim.exe\"", timeout=15)
            except Exception:
                pass
        # fetch artifacts back
        for name in ("sim.vcd", "sim.wlf", "vsim.wlf"):
            try:
                sftp.get(rwork + "\\" + name, os.path.join(work, name))
            except IOError:
                pass
        sftp.close()
        return transcript, code, timed_out
    finally:
        client.close()


def run_job(job_id):
    rep = load_job(job_id)
    if not rep:
        return
    work = job_path(job_id, "work")
    rep["status"] = "running"
    rep["started_at"] = now()
    save_job(job_id, rep)

    entry = rep["entry_do"]
    wrapper = os.path.join(work, "_wrapper.do")
    with open(wrapper, "w", encoding="utf-8") as f:
        f.write(WRAPPER_TCL % entry.replace("\\", "/"))

    t0 = time.time()
    transcript = ""
    timed_out = False
    try:
        transcript, code, timed_out = execute_simulation(work)
        rep["exit_code"] = code
    except Exception as e:
        transcript = "** LAUNCH ERROR: %s **\n" % e
        rep["exit_code"] = -2

    elapsed = round(time.time() - t0, 2)
    with open(job_path(job_id, "transcript.log"), "w", encoding="utf-8") as f:
        f.write(transcript)

    analysis = analyze_transcript(transcript)
    rep["elapsed_sec"] = elapsed
    rep["finished_at"] = now()
    rep["analysis"] = analysis
    rep["timed_out"] = timed_out

    artifacts = []
    for name in ("sim.vcd", "transcript.log", "sim.wlf", "vsim.wlf", "_wrapper.do"):
        p = job_path(job_id, "work" if name in ("sim.vcd", "sim.wlf", "vsim.wlf", "_wrapper.do") else "", name)
        p = p if os.path.isfile(p) else job_path(job_id, name)
        if os.path.isfile(p) and os.path.getsize(p) > 0:
            dest = job_path(job_id, name)
            if os.path.abspath(p) != os.path.abspath(dest):
                shutil.copyfile(p, dest)
            artifacts.append({"name": name, "size": os.path.getsize(dest)})
    rep["artifacts"] = artifacts

    if timed_out:
        rep["status"] = "timeout"
    elif rep["exit_code"] not in (0,):
        rep["status"] = "failed"
    elif analysis["verdict"] in ("FAIL", "ERROR"):
        rep["status"] = "failed"
    else:
        rep["status"] = "done"
    save_job(job_id, rep)


def worker_loop():
    while True:
        job_id = job_queue.get()
        try:
            run_job(job_id)
        except Exception as e:
            rep = load_job(job_id)
            if rep:
                rep["status"] = "failed"
                rep["error"] = str(e)
                save_job(job_id, rep)
        finally:
            job_queue.task_done()


def list_jobs():
    out = []
    if os.path.isdir(JOBS_DIR):
        for d in os.listdir(JOBS_DIR):
            rep = load_job(d)
            if rep:
                out.append(rep)
    out.sort(key=lambda r: r.get("created_at", ""), reverse=True)
    return out


CSS = """
*{box-sizing:border-box}body{margin:0;font-family:Segoe UI,Microsoft YaHei,sans-serif;background:#0f1420;color:#e6edf7}
.wrap{max-width:1100px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:26px 0 12px;color:#9ec5ff}
.sub{color:#8fa3bf;font-size:13px;margin-bottom:22px}
.card{background:#182032;border:1px solid #26334d;border-radius:10px;padding:20px;margin-bottom:16px}
label{display:block;font-size:13px;color:#aab8d0;margin:12px 0 6px}
input[type=text],input[type=file]{background:#0f1625;border:1px solid #2c3b59;color:#e6edf7;padding:9px 12px;border-radius:6px;width:100%;font-size:13px}
input[type=file]{padding:7px}
button{background:#2f7bff;color:#fff;border:0;border-radius:6px;padding:10px 22px;font-size:14px;cursor:pointer;font-weight:600}
button:hover{background:#1f66e0}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:10px 12px;border-bottom:1px solid #26334d}
th{color:#8fa3bf;font-weight:600}
.badge{display:inline-block;padding:3px 9px;border-radius:12px;font-size:12px;font-weight:600}
.b-queued{background:#3a3f2b;color:#e3d06a}.b-running{background:#1d3b5c;color:#79c0ff}
.b-done{background:#1c4632;color:#6ee7a0}.b-failed{background:#4d2329;color:#ff8b96}
.b-timeout{background:#4d3a1c;color:#ffcf70}
.b-online{background:#1c4632;color:#6ee7a0}.b-offline{background:#4d2329;color:#ff8b96}
.v-PASS{color:#6ee7a0;font-weight:700}.v-FAIL{color:#ff8b96;font-weight:700}
.v-ERROR{color:#ff8b96;font-weight:700}.v-FINISHED{color:#79c0ff;font-weight:700}
a{color:#79c0ff;text-decoration:none}a:hover{text-decoration:underline}
.btn{display:inline-block;background:#243452;border:1px solid #35507d;color:#cfe0ff;padding:6px 12px;border-radius:6px;font-size:12px;margin:3px 4px 3px 0}
.btn:hover{background:#2e446c;text-decoration:none}
.btn-danger{background:#4d2329;border-color:#7d3545;color:#ffb3bd}
.btn-danger:hover{background:#662e38}
.btn-run{background:#1c4632;border-color:#2e7d55;color:#9ff0c4}
.btn-run:hover{background:#245a40}
.err{background:#4d2329;border:1px solid #7d3545;color:#ffb3bd;padding:10px 14px;border-radius:8px;font-size:13px;margin-bottom:16px}
.hdr-right{display:flex;align-items:center;gap:10px}
pre{background:#0b101b;border:1px solid #26334d;border-radius:8px;padding:14px;overflow:auto;max-height:460px;font-size:12px;line-height:1.5;color:#c9d6ea}
.head{display:flex;justify-content:space-between;align-items:center}
"""
HEADER = "<!doctype html><html><head><meta charset='utf-8'><title>ModelSim Web</title><style>%s</style></head><body><div class='wrap'>" % CSS


def e(s):
    return html.escape(str(s))


def render_index():
    st_srv = server_status()
    online_cls = "b-online" if st_srv["online"] else "b-offline"
    online_txt = "服务器在线" if st_srv["online"] else "服务器离线"
    status_badge = "<span class='badge %s' title='%s'>● %s</span>" % (
        online_cls, e(st_srv["detail"]), online_txt)
    rows = ""
    for r in list_jobs():
        st = r.get("status", "?")
        verdict = (r.get("analysis") or {}).get("verdict", "-")
        err_note = ""
        if r.get("delete_error"):
            err_note = "<div style='color:#ff8b96;font-size:11px'>移除失败:%s</div>" % e(r["delete_error"][:60])
        rows += (
            "<tr><td><a href='/job/%s'>%s</a></td><td>%s</td>"
            "<td><span class='badge b-%s'>%s</span></td><td class='v-%s'>%s</td>"
            "<td>%s</td><td>%s s</td>"
            "<td><a class='btn' href='/job/%s'>详情</a>"
            "<a class='btn btn-danger' href='/delete/%s'>移除</a>%s</td></tr>"
        ) % (
            e(r["id"]), e(r["id"][:8]), e(r["entry_do"]),
            e(st), e(st), e(verdict), e(verdict),
            e(r.get("created_at", "")), e(r.get("elapsed_sec", "-")),
            e(r["id"]), e(r["id"]), err_note,
        )
    if not rows:
        rows = "<tr><td colspan='7' style='color:#8fa3bf'>暂无任务</td></tr>"
    return HEADER + """
    <div class='head'><div><h1>ModelSim 在线仿真平台</h1>
    <div class='sub'>上传 Verilog/VHDL 源码与 do 文件，后台自动仿真并生成 VCD 波形 · 单 worker 串行 · 自动本地/SSH 派发到 ModelSim</div></div>
    <div class='hdr-right'>%s<a class='btn' href='/api/jobs'>JSON API</a></div></div>
    <div class='card'>
      <form action='/submit' method='post' enctype='multipart/form-data'>
        <label>选择仿真文件（可多选：.v .sv .vhd .do .tcl 等）</label>
        <input type='file' name='files' multiple required>
        <label>入口 do 文件名（即仿真主 do，例如 sim.do；留空则自动选择唯一的 .do）</label>
        <input type='text' name='entry_do' placeholder='sim.do'>
        <div style='margin-top:18px'><button type='submit'>提交仿真</button></div>
      </form>
    </div>
    <h2>任务列表</h2>
    <div class='card'><table>
      <tr><th>ID</th><th>入口 do</th><th>状态</th><th>结果</th><th>提交时间</th><th>耗时</th><th>操作</th></tr>
      %s
    </table></div>
    """ % (status_badge, rows) + "</div></body></html>"


def render_job(rep):
    jid = rep["id"]
    st = rep.get("status", "?")
    an = rep.get("analysis") or {}
    verdict = an.get("verdict", "-")
    dtls = "<div class='card'><table>" \
           "<tr><th>字段</th><th>值</th></tr>" \
           "<tr><td>Job ID</td><td>%s</td></tr>" \
           "<tr><td>入口 do</td><td>%s</td></tr>" \
           "<tr><td>状态</td><td><span class='badge b-%s'>%s</span></td></tr>" \
           "<tr><td>判定</td><td class='v-%s'>%s</td></tr>" \
           "<tr><td>提交时间</td><td>%s</td></tr>" \
           "<tr><td>耗时</td><td>%s s</td></tr>" \
           "<tr><td>退出码</td><td>%s</td></tr>" \
           "<tr><td>Errors / Warnings</td><td>%s / %s</td></tr>" \
           "<tr><td>上传文件</td><td>%s</td></tr>" \
           "</table></div>" % (
               e(jid), e(rep.get("entry_do")), e(st), e(st), e(verdict), e(verdict),
               e(rep.get("created_at")), e(rep.get("elapsed_sec", "-")),
               e(rep.get("exit_code", "-")), e(an.get("errors", "-")), e(an.get("warnings", "-")),
               e(", ".join(rep.get("uploads", []))),
           )
    dl = ""
    for a in rep.get("artifacts", []):
        dl += "<a class='btn' href='/download/%s/%s'>下载 %s (%d B)</a>" % (
            e(jid), e(a["name"]), e(a["name"]), a["size"])
    if not dl:
        dl = "<span style='color:#8fa3bf'>暂无产物</span>"
    log = ""
    lp = job_path(jid, "transcript.log")
    if os.path.isfile(lp):
        with open(lp, "r", encoding="utf-8", errors="replace") as f:
            log = f.read()
    err_banner = ""
    if rep.get("delete_error"):
        err_banner = "<div class='err'>移除失败，任务已保留：%s</div>" % e(rep["delete_error"])
    if rep.get("error"):
        err_banner += "<div class='err'>执行异常：%s</div>" % e(rep["error"])
    busy = st in ("queued", "running")
    actions = "<div class='card'>" \
              "<div style='display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px'>" \
              "<a class='btn btn-run' href='/rerun/%s'>重新执行（用现有文件）</a>" \
              "<a class='btn btn-danger' href='/delete/%s'>移除任务（含远端目录）</a>" \
              "%s</div>" \
              "<form action='/rerun/%s' method='post' enctype='multipart/form-data'>" \
              "<label>或用新文件更新后重新执行（上传同名文件覆盖，再点击按钮）</label>" \
              "<input type='file' name='files' multiple>" \
              "<div style='margin-top:10px'><button type='submit'>上传并重新执行</button></div>" \
              "</form></div>" % (
                  e(jid), e(jid),
                  "<span style='color:#8fa3bf;font-size:12px'>任务运行中，请稍候…</span>" if busy else "",
                  e(jid),
              )
    return HEADER + """
    <div class='head'><div><h1>仿真报告</h1><div class='sub'><a href='/'>← 返回任务列表</a></div></div>
    <a class='btn' href='/api/job/%s'>JSON</a></div>
    %s%s
    <h2>操作</h2>%s
    <h2>产物下载</h2><div class='card'>%s</div>
    <h2>仿真日志 (transcript)</h2><div class='card'><pre>%s</pre></div>
    """ % (e(jid), err_banner, dtls, actions, dl, e(log)) + "</div></body></html>"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (now(), fmt % args))

    def send_html(self, code, text):
        b = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def send_json(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.end_headers()

    def _handle_delete(self, jid):
        rep = load_job(jid)
        if not rep:
            return self.send_html(404, "Not found")
        if rep.get("status") in ("queued", "running"):
            rep["delete_error"] = "任务正在运行，无法移除，请稍候"
            save_job(jid, rep)
            return self._redirect("/job/" + jid)
        ok, detail = remove_remote_job_dir(jid)
        if ok:
            shutil.rmtree(job_path(jid), ignore_errors=True)
            return self._redirect("/")
        rep["delete_error"] = detail
        save_job(jid, rep)
        return self._redirect("/job/" + jid)

    def _handle_rerun(self, jid, items=None):
        rep = load_job(jid)
        if not rep:
            return self.send_html(404, "Not found")
        if rep.get("status") in ("queued", "running"):
            return self.send_html(409, "任务正在运行，请稍候")
        work = job_path(jid, "work")
        if not os.path.isdir(work):
            return self.send_html(400, "任务工作目录不存在，无法重新执行")
        if items:
            for name, filename, data in items:
                if name != "files" or not filename:
                    continue
                base = os.path.basename(filename.replace("\\", "/"))
                ext = os.path.splitext(base)[1].lower()
                if ext not in ALLOWED_EXT or len(data) > MAX_FILE_BYTES:
                    return self.send_html(400, "非法文件类型或文件过大: %s" % e(base))
                if base.lower().endswith(".do") and DO_DENY.search(data.decode("utf-8", "replace")):
                    return self.send_html(400, "do 文件包含被禁止的命令: %s" % e(base))
                with open(os.path.join(work, base), "wb") as f:
                    f.write(data)
            rep["uploads"] = sorted(os.listdir(work))
        rep["status"] = "queued"
        rep["delete_error"] = ""
        rep["error"] = ""
        rep["artifacts"] = []
        rep["analysis"] = None
        rep["started_at"] = ""
        rep["finished_at"] = ""
        rep["elapsed_sec"] = ""
        rep["exit_code"] = ""
        rep["timed_out"] = False
        rep["run_count"] = int(rep.get("run_count", 1)) + 1
        # remove stale artifacts from previous run
        for fn in ("sim.vcd", "sim.wlf", "vsim.wlf", "transcript.log", "_wrapper.do"):
            p = job_path(jid, fn)
            if os.path.isfile(p):
                os.remove(p)
        save_job(jid, rep)
        job_queue.put(jid)
        return self._redirect("/job/" + jid)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            return self.send_html(200, render_index())
        if path == "/api/jobs":
            return self.send_json(200, list_jobs())
        if path == "/api/status":
            return self.send_json(200, server_status())
        m = re.fullmatch(r"/delete/([0-9a-f\-]{8,})", path)
        if m:
            return self._handle_delete(m.group(1))
        m = re.fullmatch(r"/rerun/([0-9a-f\-]{8,})", path)
        if m:
            return self._handle_rerun(m.group(1))
        m = re.fullmatch(r"/api/job/([0-9a-f\-]{8,})", path)
        if m:
            rep = load_job(m.group(1))
            return self.send_json(200 if rep else 404, rep or {"error": "not found"})
        m = re.fullmatch(r"/job/([0-9a-f\-]{8,})", path)
        if m:
            rep = load_job(m.group(1))
            return self.send_html(200, render_job(rep)) if rep else self.send_html(404, "Not found")
        m = re.fullmatch(r"/download/([0-9a-f\-]{8,})/([A-Za-z0-9_.\-]+)", path)
        if m:
            jid, name = m.group(1), m.group(2)
            p = job_path(jid, name)
            if os.path.isfile(p):
                data = open(p, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            return self.send_html(404, "File not found")
        return self.send_html(404, "Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/rerun/([0-9a-f\-]{8,})", path)
        if m:
            ctype = self.headers.get("Content-Type", "")
            length = int(self.headers.get("Content-Length", "0"))
            if "multipart/form-data" not in ctype or length > MAX_TOTAL_BYTES + 1024 * 1024:
                return self.send_html(400, "Bad request")
            items = parse_multipart(ctype, self.rfile.read(length))
            return self._handle_rerun(m.group(1), items)
        if path != "/submit":
            return self.send_html(404, "Not found")
        ctype = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        if "multipart/form-data" not in ctype or length > MAX_TOTAL_BYTES + 1024 * 1024:
            return self.send_html(400, "Bad request")
        body = self.rfile.read(length)
        items = parse_multipart(ctype, body)
        entry = ""
        files = []
        total = 0
        for name, filename, data in items:
            if name == "entry_do":
                entry = data.decode("utf-8", errors="replace").strip()
                continue
            if name != "files" or not filename:
                continue
            base = os.path.basename(filename.replace("\\", "/"))
            ext = os.path.splitext(base)[1].lower()
            if ext not in ALLOWED_EXT or len(data) > MAX_FILE_BYTES:
                return self.send_html(400, "非法文件类型或文件过大: %s" % e(base))
            if base.lower().endswith(".do") and DO_DENY.search(data.decode("utf-8", errors="replace")):
                return self.send_html(400, "do 文件包含被禁止的命令: %s" % e(base))
            total += len(data)
            if total > MAX_TOTAL_BYTES or len(files) >= MAX_FILES:
                return self.send_html(400, "提交总量或文件数超限")
            files.append((base, data))
        if not files:
            return self.send_html(400, "未上传任何文件")
        do_files = [n for n, _ in files if n.lower().endswith(".do")]
        if not entry:
            if len(do_files) == 1:
                entry = do_files[0]
            else:
                return self.send_html(400, "请指定入口 do 文件名")
        if entry not in [n for n, _ in files]:
            return self.send_html(400, "入口 do 文件不在上传列表中: %s" % e(entry))

        jid = str(uuid.uuid4())
        work = job_path(jid, "work")
        os.makedirs(work, exist_ok=True)
        for base, data in files:
            with open(os.path.join(work, base), "wb") as f:
                f.write(data)
        rep = {
            "id": jid,
            "status": "queued",
            "created_at": now(),
            "entry_do": entry,
            "uploads": [n for n, _ in files],
            "artifacts": [],
        }
        save_job(jid, rep)
        job_queue.put(jid)
        self.send_response(303)
        self.send_header("Location", "/job/" + jid)
        self.end_headers()


def main():
    global ENV
    ap = argparse.ArgumentParser(description="ModelSim Web")
    ap.add_argument("--env", "-e", help="指定 .env 配置文件路径（默认按项目目录查找）")
    args = ap.parse_args()
    if args.env:
        ENV = load_env(args.env)
        print("Loaded env from %s (%d keys)" % (args.env, len(ENV)), flush=True)
    os.makedirs(JOBS_DIR, exist_ok=True)
    t = threading.Thread(target=worker_loop, daemon=True)
    t.start()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print("ModelSim Web listening on %s:%d" % (HOST, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
