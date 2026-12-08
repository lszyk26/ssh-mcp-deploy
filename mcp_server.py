#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ssh-mcp: 服务器运维 MCP (rebuild 2026-10-11, 纯标准库)
在服务器本机执行命令/文件/服务/Docker/网络诊断，供远程 AI 客户端调用。"""
import os, json, time, subprocess, threading, uuid, sys, re, codecs, shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import oauth_mcp
try:
    import git_ephemeral
except Exception:
    git_ephemeral = None

try:
    import sys as _sys
    if "/opt/code-gate/lib" not in _sys.path:
        _sys.path.insert(0, "/opt/code-gate/lib")
    import cqg_bridge as CQG
except Exception:
    CQG = None

try:
    import backup_jobs as bj
except Exception:
    bj = None
try:
    import backup_gitlab as GLM
except Exception:
    GLM = None

HOST = os.environ.get("SSHMCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("SSHMCP_PORT", "9090"))
TOKEN = os.environ.get("SSHMCP_TOKEN", "")
TOKEN_PREV = os.environ.get("SSHMCP_TOKEN_PREV", "")  # 轮换过渡期的上一代 token
TOKEN_PREV2 = os.environ.get("SSHMCP_TOKEN_PREV2", "")
TOKEN_PREV3 = os.environ.get("SSHMCP_TOKEN_PREV3", "")
MAX_OUT = 24000

JOBS = {}
JOB_LOCK = threading.Lock()
MAX_JOBS = 200


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def cut(s, n=MAX_OUT):
    s = s or ""
    if len(s) <= n:
        return s
    head = int(n * 0.65)
    tail = max(0, n - head)
    return (s[:head]
            + "\n...[中间省略 %d 字节；要用完整内容请用 ssh_grep / ssh_tail / 分段 sed -n]...\n" % (len(s) - n)
            + (s[-tail:] if tail else ""))


def run(cmd, timeout=60, cwd=None):
    try:
        p = subprocess.run(cmd, shell=True, executable="/bin/bash", capture_output=True, timeout=timeout, cwd=cwd)
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace")
        return p.returncode, cut(out), cut(err)
    except subprocess.TimeoutExpired as e:
        o = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, cut(o), "TIMEOUT after %ss（长任务请改用 ssh_job_start，稍后用 ssh_job_log 取输出）" % timeout
    except Exception as e:
        return 1, "", str(e)


MAX_JOB_LOG = 400000  # 单任务在内存里保留的日志字符上限（超出只留尾部）


def _job_append(jid, text):
    """边跑边把输出写进 JOBS。
    2026-11-15：旧版把输出攒在局部 buf，p.wait() 之后才写 JOBS[jid]["log"]
    → 任务运行期间 ssh_job_log 永远返回空，只能「等 X 秒再一次性看」，这就是痛点根源。"""
    if not text:
        return
    with JOB_LOCK:
        j = JOBS.get(jid)
        if j is None:
            return
        j["log"] = (j.get("log") or "") + text
        j["chars"] = (j.get("chars") or 0) + len(text)
        if len(j["log"]) > MAX_JOB_LOG:
            drop = len(j["log"]) - MAX_JOB_LOG
            j["log"] = j["log"][drop:]
            j["trimmed_chars"] = (j.get("trimmed_chars") or 0) + drop


def job_worker(jid, cmd, cwd):
    try:
        p = subprocess.Popen(cmd, shell=True, executable="/bin/bash", cwd=cwd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, bufsize=0)
        with JOB_LOCK:
            j = JOBS.get(jid)
            if j is not None:
                j["pid"] = p.pid
                j["status"] = "running"
        # 按 4KB 块读（不是 readline）：进度条那种用 \r 刷新的输出也能实时看到，
        # 且不会因为「长时间没有换行」而卡住不返回。
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        fd = p.stdout.fileno()
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            _job_append(jid, dec.decode(chunk))
        _job_append(jid, dec.decode(b"", True))
        p.wait()
        with JOB_LOCK:
            j = JOBS.get(jid)
            if j is not None:
                j["status"] = "done"
                j["exit"] = p.returncode
                j["end"] = now()
    except Exception as e:
        with JOB_LOCK:
            j = JOBS.get(jid)
            if j is not None:
                j["status"] = "error"
                j["exit"] = j.get("exit")
                j["end"] = now()
                j["log"] = (j.get("log") or "") + "\n[worker error] " + str(e)
                j["chars"] = (j.get("chars") or 0) + len(str(e)) + 15


# ---------- tools ----------

_PKILL_RE = re.compile(r"pkill((?:\s+-\S+)*)\s+-f\s+(\"[^\"]*\"|'[^']*'|[^\s;&|]+)")


def _inside_quotes(s, idx):
    """粗略判断 idx 是否落在引号内，避免误改 echo/grep 里提到的说明文字。"""
    q = None
    i = 0
    while i < idx:
        ch = s[i]
        if q:
            if ch == "\\" and q == '"':
                i += 2
                continue
            if ch == q:
                q = None
        else:
            if ch in "\"'":
                q = ch
            elif ch == "\\":
                i += 2
                continue
        i += 1
    return q is not None


def esc_pkill(cmd):
    """pkill -f 的 pattern 会出现在本进程命令行里，直接自匹配把自己杀掉。
    把 pattern 首字符包成 [x]：仍能匹配目标进程，但不再匹配自己的 argv。
    只在 pkill 不在引号内时改写。"""
    notes = []

    def repl(m):
        if _inside_quotes(cmd, m.start()):
            return m.group(0)
        flags, pat = m.group(1), m.group(2)
        q = ""
        if pat[:1] in "\"'":
            q, pat = pat[0], pat[1:-1]
        if not pat or pat.startswith("["):
            return m.group(0)
        esc = "[" + pat[0] + "]" + pat[1:]
        notes.append("自匹配保护已改写 pattern: %s -> %s" % (pat, esc))
        return "pkill%s -f %s%s%s" % (flags, q, esc, q)

    return _PKILL_RE.sub(repl, cmd), notes


def t_exec(a):
    cmd = a.get("command") or ""
    if not cmd:
        return {"ok": False, "error": "command required"}
    cmd, notes = esc_pkill(cmd)
    code, out, err = run(cmd, int(a.get("timeout", 60)), a.get("cwd"))
    res = {"ok": code == 0, "exit_code": code, "stdout": out, "stderr": err}
    if notes:
        res["notes"] = notes
    return res


def t_ls(a):
    path = a.get("path") or "."
    code, out, err = run("ls -la --time-style=long-iso " + shell_quote(path), 30)
    return {"ok": code == 0, "path": path, "output": out, "error": err}


def t_read_file(a):
    path = a.get("path") or ""
    if not path:
        return {"ok": False, "error": "path required"}
    off = int(a.get("offset", 0))
    lim = int(a.get("limit", 2000))
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return {"ok": True, "path": path, "total_lines": len(lines),
                "content": "".join(lines[off:off + lim])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def t_write_file(a):
    path = a.get("path") or ""
    if not path:
        return {"ok": False, "error": "path required"}
    content = a.get("content", "")
    mode = a.get("mode", "w")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, mode, encoding="utf-8") as f:
            f.write(content)
        r = {"ok": True, "path": path, "bytes": len(content.encode("utf-8"))}
        r["git_sync"] = gs_mark_dirty(path)
        return r
    except Exception as e:
        return {"ok": False, "error": str(e)}


def t_edit_file(a):
    path = a.get("path") or ""
    old = a.get("old")
    new = a.get("new")
    if not path or old is None or new is None:
        return {"ok": False, "error": "path/old/new required"}
    try:
        with open(path, "r", encoding="utf-8") as f:
            s = f.read()
        if old not in s:
            return {"ok": False, "error": "old text not found"}
        s2 = s.replace(old, new, int(a.get("count", -1)) if a.get("count") else 1)
        with open(path, "w", encoding="utf-8") as f:
            f.write(s2)
        r = {"ok": True, "path": path}
        r["git_sync"] = gs_mark_dirty(path)
        return r
    except Exception as e:
        return {"ok": False, "error": str(e)}


def t_service(a):
    action = a.get("action") or "status"
    name = a.get("name") or ""
    if action in ("list", "list-units"):
        code, out, err = run("systemctl list-units --type=service --state=running --no-pager --no-legend")
        return {"ok": code == 0, "output": out}
    # 不需要实例名的动作（改完单元文件后必备）
    if action in ("daemon-reload", "reset-failed", "daemon-reexec") or not name:
        if action in ("daemon-reload", "reset-failed", "daemon-reexec"):
            code, out, err = run("systemctl %s 2>&1" % shell_quote(action), 40)
            return {"ok": code == 0, "action": action, "output": out or err}
    if not name:
        return {"ok": False, "error": "name required（除 list/daemon-reload/reset-failed 外都需要 name）"}
    code, out, err = run("systemctl %s %s 2>&1" % (shell_quote(action), shell_quote(name)), 40)
    return {"ok": code == 0, "action": action, "name": name, "output": out or err}


def t_disk(a):
    code, out, err = run("df -h; echo; du -sh /opt/* 2>/dev/null | sort -rh | head -20")
    return {"ok": code == 0, "output": out}


def t_sysinfo(a):
    code, out, err = run("uptime; echo; free -h; echo; nproc; echo '---'; "
                         "cat /etc/os-release | head -3; echo '---'; "
                         "ps -eo pid,pcpu,pmem,cmd --sort=-pcpu --no-headers | head -8")
    return {"ok": code == 0, "output": out}


def t_http(a):
    url = a.get("url") or ""
    if not url:
        return {"ok": False, "error": "url required"}
    method = (a.get("method") or "GET").upper()
    cmd = ["curl", "-s", "-m", str(a.get("timeout", 30)), "-X", method, "-w", "\\n__HTTP_CODE__%{http_code}", url]
    headers = a.get("headers") or {}
    for k, v in headers.items():
        cmd += ["-H", "%s: %s" % (k, v)]
    if a.get("body"):
        cmd += ["--data-binary", a["body"]]
    code, out, err = run(" ".join(shell_quote(c) for c in cmd), int(a.get("timeout", 35)) + 5)
    mc = int(a.get("max_chars") or 8000)
    return {"ok": code == 0, "output": cut(out, mc), "bytes": len(out or ""),
            "truncated": len(out or "") > mc, "error": err}


def t_docker(a):
    action = a.get("action") or "ps"
    if action == "ps":
        code, out, err = run("docker ps -a --format 'table {{.Names}}\\t{{.Status}}\\t{{.Ports}}'")
    elif action == "restart" and a.get("name"):
        code, out, err = run("docker restart " + shell_quote(a["name"]), 90)
    elif action == "logs" and a.get("name"):
        code, out, err = run("docker logs --tail %d %s 2>&1" % (int(a.get("lines", 100)), shell_quote(a["name"])), 40)
    else:
        return {"ok": False, "error": "unsupported action"}
    return {"ok": code == 0, "output": out or err}


def t_port(a):
    code, out, err = run("ss -ltnp 2>/dev/null || netstat -ltnp")
    return {"ok": code == 0, "output": out}


def _start_job(cmd, cwd=None):
    jid = uuid.uuid4().hex[:12]
    with JOB_LOCK:
        JOBS[jid] = {"id": jid, "cmd": cmd, "status": "starting", "log": "",
                     "start": now(), "pid": None, "exit": None,
                     "chars": 0, "trimmed_chars": 0}
        if len(JOBS) > MAX_JOBS:
            for k in list(JOBS.keys())[:len(JOBS) - MAX_JOBS]:
                JOBS.pop(k, None)
    threading.Thread(target=job_worker, args=(jid, cmd, cwd), daemon=True).start()
    return jid


def _job_snap(jid):
    with JOB_LOCK:
        j = JOBS.get(jid)
        return dict(j) if j else None


def _wait_job(jid, wait, since=None):
    """阻塞最多 wait 秒：任务结束、（且给了 since 游标时）有新输出就先返回。"""
    deadline = time.time() + max(0, wait)
    while True:
        snap = _job_snap(jid)
        if snap is None:
            return None
        if snap.get("status") in ("done", "error", "killed"):
            return snap
        if since is not None and (snap.get("chars") or 0) > since:
            return snap
        if time.time() >= deadline:
            return snap
        time.sleep(0.15)


def _job_log_view(snap, since):
    """按字符游标切增量，返回 (text, next_pos, skipped_chars)。"""
    log = snap.get("log") or ""
    trimmed = snap.get("trimmed_chars") or 0
    total = trimmed + len(log)
    if since is None or since < 0:
        since = 0
    if since >= total:
        return "", total, 0
    if since <= trimmed:
        return log, total, trimmed - since
    return log[since - trimmed:], total, 0


def t_job_start(a):
    cmd = a.get("command") or ""
    if not cmd:
        return {"ok": False, "error": "command required"}
    jid = _start_job(cmd, a.get("cwd"))
    return {"ok": True, "job_id": jid, "status": "running",
            "hint": "现在就能 ssh_job_log(job_id=\"%s\", since_pos=0, wait=8) 看实时增量" % jid}


def t_job_status(a):
    jid = a.get("job_id")
    snap = _job_snap(jid)
    if not snap:
        return {"ok": False, "error": "job not found"}
    return {"ok": True, "id": snap["id"], "status": snap.get("status"), "pid": snap.get("pid"),
            "exit": snap.get("exit"), "start": snap.get("start"), "end": snap.get("end"),
            "pos": snap.get("chars") or 0}


def t_job_log(a):
    """取后台任务输出。带 since_pos 只返回新增部分（增量）；wait>0 最多等这么多秒。"""
    jid = a.get("job_id")
    since = a.get("since_pos")
    if since is not None:
        since = int(since)
    wait = int(a.get("wait") or 0)
    if wait > 0:
        _wait_job(jid, wait, since)
    snap = _job_snap(jid)
    if not snap:
        return {"ok": False, "error": "job not found"}
    text, total, skipped = _job_log_view(snap, since)
    res = {"ok": True, "id": snap["id"], "status": snap.get("status"), "exit": snap.get("exit"),
           "output": cut(text), "next_pos": total, "total_chars": total, "waited_secs": wait,
           "start": snap.get("start"), "end": snap.get("end")}
    # 2026-11-25：不带游标时以前还会多带一份 res["log"]，与 "output" 完全相同 → 去掉。
    # 需要全量就不传 since_pos，看 "output" 即可。
    if skipped:
        res["skipped_chars"] = skipped
    if snap.get("status") == "running":
        res["hint"] = "还在跑：继续 ssh_job_log(job_id=\"%s\", since_pos=%d, wait=8)" % (snap["id"], total)
    return res


def t_exec_stream(a):
    """执行命令但不等它跑完：阻塞 wait 秒后带回这段输出 + job_id，之后用 ssh_job_log 追增量。"""
    cmd = a.get("command") or ""
    if not cmd:
        return {"ok": False, "error": "command required"}
    cmd, notes = esc_pkill(cmd)
    jid = _start_job(cmd, a.get("cwd"))
    wait = int(a.get("wait", 5))
    _wait_job(jid, wait, None)
    snap = _job_snap(jid) or {}
    text, total, _ = _job_log_view(snap, 0)
    res = {"ok": True, "job_id": jid, "status": snap.get("status"), "exit": snap.get("exit"),
           "output": cut(text), "next_pos": total, "waited_secs": wait}
    if snap.get("status") == "running":
        res["hint"] = ("命令还在跑（已看 %s 秒）。继续 ssh_job_log(job_id=\"%s\", since_pos=%d, wait=8) "
                       "取之后的增量；要停用 ssh_job_kill。" % (wait, jid, total))
    if notes:
        res["notes"] = notes
    return res


def t_job_kill(a):
    j = JOBS.get(a.get("job_id"))
    if not j:
        return {"ok": False, "error": "job not found"}
    if j.get("pid"):
        run("kill -9 %d 2>/dev/null; pkill -9 -P %d 2>/dev/null" % (j["pid"], j["pid"]), 15)
    j["status"] = "killed"
    j["end"] = now()
    return {"ok": True, "id": j["id"], "status": "killed"}


def t_job_list(a):
    with JOB_LOCK:
        items = [{"id": j["id"], "status": j["status"], "cmd": cut(j["cmd"], 120),
                  "start": j["start"]} for j in JOBS.values()]
    return {"ok": True, "jobs": items}


def t_ping(a):
    return {"ok": True, "time": now(), "host": subprocess.run("hostname", shell=True,
            capture_output=True, text=True).stdout.strip()}


# ===================== 项目自动同步到 GitHub =====================
# 目标：AI 在服务器上改动/新建的项目，自动备份到 GitHub，服务器挂了源码不丢。
# 机制：① 写文件/编辑文件后自动排队同步 ② 定时扫描新项目并登记 ③ systemd 定时兜底全量同步

GS_CFG = "/opt/ssh-mcp/git_sync.json"
GS_LOG = "/var/log/ssh-git-sync.log"
GS_TOKEN_FILES = ("/opt/gh-mcp/gh_token", "/opt/ssh-mcp/gh_token")
GS_DEFAULT = {
    "branch": "main",
    "private": True,
    "max_file_mb": 10,
    "max_scan_mb": 800,
    "user_name": "server-autobackup",
    "user_email": "autobackup@local",
    "project_markers": ["package.json", "pyproject.toml", "go.mod", "Cargo.toml", "requirements.txt",
                        "index.html", "Makefile", "docker-compose.yml", "compose.yml", ".git",
                        "src", "main.go", "main.py", "MANIFEST.in"],
    "exclude_dirs": ["node_modules", "__pycache__", ".venv", "venv", "data", "tmp", "cache",
                     "uploads", "backup", "backups", "backup-*", "lost+found", ".snapshots"],
    "exclude_globs": ["*.bak*", "*.pre-*", "*.orig", "*.snippet", "*.log", "*.tar", "*.tar.*",
                      "*.zip", "*.gz", "*.zst", "*.db", "*.sqlite", "*.sqlite3", "*.sql", "*.dump",
                      "*.pem", "*.key", "*.crt", "*.p12", "*password*", "*secret*", "*token*",
                      ".env*", "env", "*.pyc", ".DS_Store", "git_sync.json"],
    "auto_scan_roots": ["/opt", "/mnt/data", "/srv", "/root"],
    "auto_scan_deny": ["backup", "containerd", "deployed", "snap", "lost+found", "docker", "systemd",
                       "gh-mcp-e2e", "gptlogin"],
    "gitlab_mirror": True,
    "auto_create_repo": True,
    "auto_register": True,
    # 临时仓库模式：服务器上不留 .git，历史只存在 GitHub
    "ephemeral_git": True,
}
GS_LOCK = threading.Lock()
GS_EVENT = threading.Event()
GS_WORKER = {"thread": None}


def gs_log(msg):
    try:
        with open(GS_LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s%s" % (now(), msg, chr(10)))
    except Exception:
        pass


def gs_load():
    with GS_LOCK:
        try:
            cfg = json.load(open(GS_CFG, encoding="utf-8"))
        except Exception:
            cfg = {}
    for k, v in GS_DEFAULT.items():
        cfg.setdefault(k, v)
    cfg.setdefault("projects", [])
    return cfg


GS_RUNLOCK = "/run/ssh-mcp-sync.lock"
GS_SAVELOCK = "/run/ssh-mcp-git_sync_save.lock"


def _flock(path, timeout=0):
    """跨进程文件锁。拿到返回 fd，拿不到返回 None（timeout=0 时立即放弃）。"""
    import fcntl
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    except Exception:
        return None
    end = time.time() + max(0, timeout)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except Exception:
            if time.time() >= end:
                try:
                    os.close(fd)
                except Exception:
                    pass
                return None
            time.sleep(0.2)


def _funlock(fd):
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


def gs_save(cfg):
    with GS_LOCK:
        lk = _flock(GS_SAVELOCK, timeout=10)
        # 临时文件名带上 pid：两个进程同时保存时不会再互相把对方的 .tmp 抢走
        # （以前固定叫 git_sync.json.tmp，就会报 No such file or directory: ...tmp -> git_sync.json）
        tmp = GS_CFG + ".tmp.%d" % os.getpid()
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            os.replace(tmp, GS_CFG)
        finally:
            if lk is not None:
                _funlock(lk)


def _gs_notify(text):
    """Git 备份失败告警：发 Telegram。配置放 /etc/ssh-mcp/notify.json ——
    本目录是 git 仓库（会同步到 GitHub），token 不能留在仓库里。"""
    try:
        conf = os.environ.get("SSHMCP_NOTIFY_CONF", "/etc/ssh-mcp/notify.json")
        if not os.path.exists(conf):
            return
        with open(conf, encoding="utf-8") as f:
            nc = json.load(f)
        tok = (nc.get("bot_token") or "").strip()
        ids = nc.get("chat_ids") or []
        if not tok or not ids:
            return
        import urllib.request as _rq
        for cid in ids:
            body = json.dumps({"chat_id": cid, "text": text,
                               "disable_web_page_preview": True}).encode()
            req = _rq.Request("https://api.telegram.org/bot%s/sendMessage" % tok,
                              data=body, headers={"Content-Type": "application/json"})
            _rq.urlopen(req, timeout=15).read()
    except Exception as ex:
        gs_log("告警发送失败: %s" % ex)


def gs_token():
    t = (os.environ.get("SSH_GH_TOKEN") or "").strip()
    if t:
        return t
    for p in GS_TOKEN_FILES:
        try:
            v = open(p, encoding="utf-8").read().strip()
            if v:
                return v
        except Exception:
            pass
    return ""


def gs_api(method, path, body=None, timeout=30):
    import urllib.request as _rq
    import urllib.error as _er
    tok = gs_token()
    if not tok:
        return {"ok": False, "error": "no github token"}
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = _rq.Request("https://api.github.com" + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + tok)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "ssh-mcp-autosync")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with _rq.urlopen(req, timeout=timeout) as r:
            return {"ok": True, "status": r.status,
                    "data": json.loads(r.read().decode("utf-8") or "{}")}
    except _er.HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            d = {}
        return {"ok": False, "status": e.code, "error": d.get("message") or str(e.code)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def gs_clean_name(nm):
    nm = (nm or "").strip().replace(" ", "-")
    out = "".join([c if (c.isalnum() or c in "._-") else "-" for c in nm])
    return out.strip("-.") or "server-project"


def gs_ensure_repo(entry):
    repo = entry.get("repo")
    if repo and "/" in repo:
        return repo, None
    name = gs_clean_name(entry.get("name") or os.path.basename((entry.get("path") or "").rstrip("/")))
    me = gs_api("GET", "/user")
    if not me["ok"]:
        return None, "github token 不可用: %s" % me.get("error")
    login = (me.get("data") or {}).get("login")
    full = "%s/%s" % (login, name)
    chk = gs_api("GET", "/repos/" + full)
    if chk["ok"]:
        entry["repo"] = full
        return full, None
    created = gs_api("POST", "/user/repos", {
        "name": name, "private": bool(entry.get("private", True)),
        "description": "server auto-backup: %s" % entry.get("path"),
        "has_issues": True, "has_wiki": False, "auto_init": False})
    if not created["ok"] and created.get("status") != 422:
        return None, "建仓失败: %s" % created.get("error")
    entry["repo"] = full
    entry["_new_repo"] = True
    return full, None


def gs_run(cmd, cwd=None, timeout=600):
    env = dict(os.environ)
    env["HOME"] = env.get("HOME") or "/root"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/bin/true"
    # 2026-11-25：网络卡住时让 git 自己早点放弃（连续 30s 低于 1000B/s 就断）
    env.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1000")
    env.setdefault("GIT_HTTP_LOW_SPEED_TIME", "30")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")
    try:
        # start_new_session + killpg：超时要连 git-remote-https 这类子进程一起杀。
        # 旧写法 subprocess.run(shell=True, timeout=) 只杀 shell，git 会变成孤儿进程一直挂着，
        # 上一轮没跑完下一轮又起来 → 两轮抢同一个 git_sync.json.tmp。
        p = subprocess.Popen(cmd, shell=True, cwd=cwd, env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, start_new_session=True)
        try:
            o, e = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(p.pid), 9)
            except Exception:
                pass
            try:
                p.communicate(timeout=10)
            except Exception:
                pass
            return 124, "", "timeout %ss（已强杀进程组）" % timeout
        return (p.returncode, o.decode("utf-8", "replace"), e.decode("utf-8", "replace"))
    except Exception as ex:
        return 1, "", str(ex)


def gs_git(path, args, timeout=600):
    return gs_run("git -c safe.directory=* -C %s %s" % (shell_quote(path), args), timeout=timeout)


def gs_excludes(entry, cfg):
    dirs = list(cfg.get("exclude_dirs") or []) + list(entry.get("extra_exclude_dirs") or [])
    globs = list(cfg.get("exclude_globs") or []) + list(entry.get("extra_exclude_globs") or [])
    spec = []
    for d in dirs:
        spec.append(":(exclude,glob)**/%s/**" % d)
        spec.append(":(exclude,glob)%s/**" % d)
    for g in globs:
        spec.append(":(exclude,glob)**/%s" % g)
        spec.append(":(exclude,glob)%s" % g)
        spec.append(":(exclude,glob)**/%s/**" % g)
    return spec


GS_IGNORE_MARK = "# >>> server-autobackup (ssh-mcp) >>>"
GS_IGNORE_END = "# <<< server-autobackup (ssh-mcp) <<<"


def gs_write_gitignore(path, entry, cfg):
    pats = []
    for d in (cfg.get("exclude_dirs") or []):
        pats.append("%s/" % d)
        pats.append("**/%s/" % d)
    pats += list(cfg.get("exclude_globs") or [])
    pats += list(entry.get("extra_exclude_globs") or [])
    block = GS_IGNORE_MARK + chr(10) + chr(10).join(sorted(set(pats))) + chr(10) + GS_IGNORE_END + chr(10)
    fp = os.path.join(path, ".gitignore")
    cur = ""
    if os.path.exists(fp):
        try:
            cur = open(fp, encoding="utf-8").read()
        except Exception:
            cur = ""
    if GS_IGNORE_MARK in cur and GS_IGNORE_END in cur:
        pre = cur.split(GS_IGNORE_MARK)[0]
        post = cur.split(GS_IGNORE_END)[-1].lstrip(chr(10))
        new = pre + block + post
    else:
        new = cur + ("" if (not cur or cur.endswith(chr(10))) else chr(10)) + block
    if new == cur:
        return False
    try:
        open(fp, "w", encoding="utf-8").write(new)
        return True
    except Exception:
        return False


GS_STACK_ROOT = "/opt/.stacks"
GS_DOCS = "/opt/ssh-mcp/docs"


def _stack_excludes(cfg, entry):
    """rsync 用的排除参数（和 .gitignore 那套保持一致的语义）"""
    dirs = list(cfg.get("exclude_dirs") or []) + list(entry.get("extra_exclude_dirs") or [])
    globs = list(cfg.get("exclude_globs") or []) + list(entry.get("extra_exclude_globs") or [])
    args = ["--exclude=.git"]
    for d in dirs:
        args.append(shell_quote("--exclude=%s/" % d))
    for g in globs:
        # 必须加引号：不然 shell 会把 *.bak* 之类先按当前目录展开，排除规则就失效了
        args.append(shell_quote("--exclude=%s" % g))
    return args


def _put_doc(entry, dest_dir, prefer_readme=False):
    """把 docs/<name>.md 放到仓库里：已有 README.md 就写 DEPLOY.md，避免覆盖上游文档"""
    name = entry.get("name") or ""
    src = os.path.join(GS_DOCS, name + ".md")
    if not (name and os.path.isfile(src)):
        return None
    has_readme = os.path.exists(os.path.join(dest_dir, "README.md"))
    if prefer_readme:
        target = os.path.join(dest_dir, "README.md")          # 合并仓库：说明书就是 README
    else:
        target = os.path.join(dest_dir, "DEPLOY.md" if has_readme else "README.md")
    try:
        shutil.copy2(src, target)
        return os.path.basename(target)
    except Exception:
        return None


def gs_sync_stack(entry, cfg, res, message=None, force=False, dry=False):
    """一个仓库装多个目录（前后端合并）。
    members 里每个目录 rsync 到 /opt/.stacks/<name>/<dest>，在暂存目录里提交推送；
    源目录自己的 .git 完全不动。"""
    name = entry.get("name") or "stack"
    branch = (entry.get("branch") or cfg.get("branch") or "main").strip()
    full, err = gs_ensure_repo(entry)
    if err:
        res.update({"ok": False, "error": err})
        return res
    res["repo"] = full
    stage = os.path.join(GS_STACK_ROOT, name)
    os.makedirs(stage, exist_ok=True)
    # 临时仓库模式：暂存目录也不留 .git
    _eph = bool(cfg.get("ephemeral_git")) and git_ephemeral is not None \
        and not os.path.exists(os.path.join(stage, ".git"))
    if _eph:
        ex = _stack_excludes(cfg, entry)
        copied = []
        for m in (entry.get("members") or []):
            src = (m.get("path") or "").rstrip("/")
            dest = (m.get("dest") or os.path.basename(src)).strip("/")
            if not src or not os.path.isdir(src):
                res.setdefault("missing_members", []).append(src or "?")
                continue
            target = os.path.join(stage, dest)
            os.makedirs(target, exist_ok=True)
            c, o, e = gs_run("rsync -a --delete %s %s/ %s/" % (" ".join(ex), shell_quote(src),
                                                              shell_quote(target)), timeout=1800)
            if c != 0:
                res.update({"ok": False, "error": "rsync %s 失败: %s" % (dest, (e or o)[:200])})
                return res
            copied.append(dest)
        res["members"] = copied
        _doc = _put_doc(entry, stage, prefer_readme=True)
        if _doc:
            res["doc"] = _doc
        er = git_ephemeral.eg_sync(stage, full, entry, cfg, name,
                                   message=message, force=force, dry=dry)
        for k, v in er.items():
            if k != "ok":
                res[k] = v
        res["ok"] = bool(er.get("ok"))
        if not res["ok"]:
            res["error"] = er.get("error")
        res["url"] = "https://github.com/" + full
        return res
    if not os.path.exists(os.path.join(stage, ".git")):
        c, o, e = gs_run("git init -q -b %s %s" % (branch, shell_quote(stage)), timeout=120)
        if c != 0:
            gs_run("git init -q %s" % shell_quote(stage), timeout=120)
        res["inited"] = True
    gs_git(stage, "config user.name %s" % shell_quote(cfg.get("user_name") or "server-autobackup"))
    gs_git(stage, "config user.email %s" % shell_quote(cfg.get("user_email") or "autobackup@local"))
    gs_git(stage, "remote remove origin")
    gs_git(stage, "remote add origin %s" % shell_quote("https://github.com/%s.git" % full))
    ex = _stack_excludes(cfg, entry)
    copied = []
    for m in (entry.get("members") or []):
        src = (m.get("path") or "").rstrip("/")
        dest = (m.get("dest") or os.path.basename(src)).strip("/")
        if not src or not os.path.isdir(src):
            res.setdefault("missing_members", []).append(src or "?")
            continue
        target = os.path.join(stage, dest)
        os.makedirs(target, exist_ok=True)
        c, o, e = gs_run("rsync -a --delete %s %s/ %s/" % (" ".join(ex), shell_quote(src),
                                                          shell_quote(target)), timeout=1800)
        if c != 0:
            res.update({"ok": False, "error": "rsync %s 失败: %s" % (dest, (e or o)[:200])})
            return res
        copied.append(dest)
    res["members"] = copied
    doc = _put_doc(entry, stage, prefer_readme=True)
    if doc:
        res["doc"] = doc
    c, o, e = gs_run("git -C %s add -A" % shell_quote(stage), timeout=1800)
    if c != 0:
        res.update({"ok": False, "error": "git add 失败: " + (e or o)[:300]})
        return res
    c_ig, o_ig, _ = gs_git(stage, "ls-files -ci --exclude-standard", timeout=120)
    if c_ig == 0 and o_ig.strip():
        for _f in o_ig.splitlines():
            _f = _f.strip()
            if _f:
                gs_git(stage, "rm --cached --quiet -- %s" % shell_quote(_f), timeout=60)
    c, o, e = gs_git(stage, "diff --cached --quiet")
    if c == 0:
        res["changed"] = 0
        res["commit"] = None
    else:
        msg = message or ("autosync: %s @ %s" % (name, now()))
        c, o, e = gs_git(stage, "commit -q -m %s" % shell_quote(msg), timeout=1800)
        if c != 0:
            res.update({"ok": False, "error": "commit 失败: " + (e or o)[:400]})
            return res
        res["commit"] = gs_git(stage, "rev-parse --short HEAD")[1].strip()
        res["changed"] = len([x for x in gs_git(stage, "show --stat --oneline HEAD")[1].splitlines()])
    if dry:
        res["dry_run"] = True
        res["ok"] = True
        return res
    pushcmd = "push -u origin %s%s" % (branch, " --force" if (force or entry.get("force")) else "")
    c, o, e = gs_git(stage, pushcmd, timeout=300)
    if c != 0:
        c2, o2, e2 = gs_git(stage, "fetch origin %s" % branch, timeout=180)
        if c2 == 0:
            c2, o2, e2 = gs_git(stage, "merge -s ours --no-edit --allow-unrelated-histories -m autosync-merge origin/%s" % branch, timeout=180)
        if c2 == 0:
            c, o, e = gs_git(stage, pushcmd, timeout=300)
        if c != 0:
            res.update({"ok": False, "pushed": False, "error": "push 失败: " + (e or o)[:300]})
            return res
        res["rebase_recovered"] = True
    res["pushed"] = res.get("commit") is not None
    res["ok"] = True
    res["url"] = "https://github.com/" + full
    return res


def gs_sync_project(entry, message=None, force=False, dry=False):
    path = entry.get("path") or ""
    name = entry.get("name") or os.path.basename(path.rstrip("/"))
    res = {"name": name, "path": path}
    cfg = gs_load()
    if entry.get("members"):
        return gs_sync_stack(entry, cfg, res, message=message, force=force, dry=dry)
    if not path or not os.path.isdir(path):
        res.update({"ok": False, "error": "目录不存在"})
        return res
    branch = (entry.get("branch") or cfg.get("branch") or "main").strip()
    # 临时仓库模式：项目目录下不留 .git，历史只在 GitHub
    _eph = bool(cfg.get("ephemeral_git")) and git_ephemeral is not None \
        and not os.path.exists(os.path.join(path, ".git"))
    if not _eph and not os.path.exists(os.path.join(path, ".git")):
        c, o, e = gs_git(path, "init -q -b %s" % branch)
        if c != 0:
            gs_git(path, "init -q")
        res["inited"] = True
    full, err = gs_ensure_repo(entry)
    if err:
        res.update({"ok": False, "error": err})
        return res
    res["repo"] = full
    if entry.pop("_new_repo", None):
        res["repo_created"] = True
    if _eph:
        if gs_write_gitignore(path, entry, cfg):
            res["gitignore_updated"] = True
        _doc = _put_doc(entry, path)
        if _doc:
            res["doc"] = _doc
        er = git_ephemeral.eg_sync(path, full, entry, cfg, name,
                                   message=message, force=force, dry=dry)
        for k, v in er.items():
            if k != "ok":
                res[k] = v
        res["ok"] = bool(er.get("ok"))
        if not res["ok"]:
            res["error"] = er.get("error")
        res["url"] = "https://github.com/" + full
        return res
    gs_git(path, "config user.name %s" % shell_quote(cfg.get("user_name") or "server-autobackup"))
    gs_git(path, "config user.email %s" % shell_quote(cfg.get("user_email") or "autobackup@local"))
    gs_git(path, "remote remove origin")
    gs_git(path, "remote add origin %s" % shell_quote(
        "https://github.com/%s.git" % full))
    if gs_write_gitignore(path, entry, cfg):
        res["gitignore_updated"] = True
    _doc = _put_doc(entry, path)
    if _doc:
        res["doc"] = _doc
    c, o, e = gs_run("git -c safe.directory=* -C %s add -A" % shell_quote(path), timeout=900)
    if c != 0:
        res.update({"ok": False, "error": "git add 失败: " + (e or o)[:400]})
        return res
    # 之前已经被 add 进索引、现在又被 .gitignore 排除的文件（比如 oauth_state.json、__bak*.py），
    # git add -A 不会把它们移出索引 → 这里主动撤出来，否则敏感文件会一直被提交上去
    c_ig, o_ig, _e_ig = gs_git(path, "ls-files -ci --exclude-standard", timeout=120)
    unignored = []
    if c_ig == 0 and o_ig.strip():
        for _f in o_ig.splitlines():
            _f = _f.strip()
            if not _f:
                continue
            if gs_git(path, "rm --cached --quiet -- %s" % shell_quote(_f), timeout=60)[0] == 0:
                unignored.append(_f)
    if unignored:
        res["unstaged_ignored"] = unignored[:15]
        res["unstaged_ignored_count"] = len(unignored)
    maxmb = float(entry.get("max_file_mb") or cfg.get("max_file_mb") or 10)
    c, o, e = gs_git(path, "diff --cached --name-only")
    staged = [x for x in o.splitlines() if x.strip()]
    big = []
    for f in staged:
        try:
            s = os.path.getsize(os.path.join(path, f))
        except Exception:
            continue
        if s > maxmb * 1048576:
            big.append(f)
    for f in big:
        gs_git(path, "reset -q -- %s" % shell_quote(f))
    if big:
        res["skipped_large"] = big[:15]
        res["skipped_large_count"] = len(big)
        try:
            _info = os.path.join(path, ".git", "info")
            os.makedirs(_info, exist_ok=True)
            _ex = os.path.join(_info, "exclude")
            _cur = open(_ex, encoding="utf-8").read() if os.path.exists(_ex) else ""
            _add = [x for x in big if x not in _cur.splitlines()]
            if _add:
                with open(_ex, "a", encoding="utf-8") as _f:
                    _f.write(("" if (not _cur or _cur.endswith(chr(10))) else chr(10)) + chr(10).join(_add) + chr(10))
                res["large_excluded"] = len(_add)
        except Exception:
            pass
    c, o, e = gs_git(path, "diff --cached --quiet")
    if c == 0:
        res["changed"] = 0
        res["commit"] = None
    else:
        msg = message or ("autosync: %s @ %s" % (name, now()))
        c, o, e = gs_git(path, "commit -q -m %s" % shell_quote(msg), timeout=900)
        if c != 0:
            res.update({"ok": False, "error": "commit 失败: " + (e or o)[:400]})
            return res
        res["changed"] = len(staged)
        res["commit"] = gs_git(path, "rev-parse --short HEAD")[1].strip()
    if dry:
        res["dry_run"] = True
        res["ok"] = True
        return res
    pushcmd = "push -u origin %s%s" % (branch, " --force" if (force or entry.get("force")) else "")
    c, o, e = gs_git(path, pushcmd, timeout=180)
    if c != 0 and "src refspec" in (e or "") and "does not match any" in (e or ""):
        # 配置写的是 main、仓库实际分支是 master 之类 → 用当前分支再推一次，别每轮都失败
        _cur = gs_git(path, "branch --show-current")[1].strip()
        if _cur and _cur != branch:
            branch = _cur
            pushcmd = "push -u origin %s%s" % (branch, " --force" if (force or entry.get("force")) else "")
            c, o, e = gs_git(path, pushcmd, timeout=180)
            if c == 0:
                res["branch_used"] = branch
    if c == 0:
        if res.get("changed") == 0 and res.get("commit") is None:
            res["pushed"] = False
            res["up_to_date"] = True
        else:
            res["pushed"] = True
        res["ok"] = True
    else:
        # 2026-12-04：不用 pull --rebase（冲突时被超时强杀会留下半截 rebase / 游离 HEAD，
        # 之前 20 多个仓库就是这么卡死的）。远端分叉时并历史、内容以本地现网为准再重推。
        c2, o2, e2 = gs_git(path, "fetch origin %s" % branch, timeout=180)
        if c2 == 0:
            c2, o2, e2 = gs_git(path, "merge -s ours --no-edit --allow-unrelated-histories -m autosync-merge origin/%s" % branch, timeout=180)
        if c2 == 0:
            c3, o3, e3 = gs_git(path, pushcmd, timeout=180)
            if c3 == 0:
                res["pushed"] = True
                res["rebase_recovered"] = True
                res["ok"] = True
            else:
                res.update({"ok": False, "pushed": False, "error": "push 失败: " + (e3 or o3)[:400]})
        else:
            res.update({"ok": False, "pushed": False, "error": "push 失败: " + (e or o)[:400]})
    if cfg.get("gitlab_mirror", True) and GLM is not None:
        try:
            _nm = entry.get("name") or os.path.basename(path.rstrip("/"))
            _mr = GLM.gl_mirror_push(path, _nm, branch=branch, desc="server backup: " + _nm)
            res["gitlab"] = _mr
            if _mr.get("project"):
                entry["gl_project"] = _mr["project"]
        except Exception as _ex:
            res["gitlab"] = {"ok": False, "error": str(_ex)}
    res["url"] = "https://github.com/" + full
    return res


def gs_dir_mb(p):
    c, o, e = gs_run("du -sm %s" % shell_quote(p), timeout=180)
    try:
        return int((o or "0").split()[0])
    except Exception:
        return 0


def gs_looks_like_project(p, cfg):
    for m in (cfg.get("project_markers") or []):
        if os.path.exists(os.path.join(p, m)):
            return True
    return False


def gs_autoscan(cfg=None):
    cfg = cfg or gs_load()
    deny = [str(d).lower() for d in (cfg.get("auto_scan_deny") or [])]
    known = [os.path.abspath(e.get("path") or "") for e in (cfg.get("projects") or [])]
    # 已经是某个合并仓库的成员目录 → 不再单独登记成项目
    member_paths = set()
    for _e in (cfg.get("projects") or []):
        for _m in (_e.get("members") or []):
            if _m.get("path"):
                member_paths.add(os.path.abspath(_m["path"]))
    added = []
    for root in (cfg.get("auto_scan_roots") or []):
        if not os.path.isdir(root):
            continue
        try:
            names = sorted(os.listdir(root))
        except Exception:
            continue
        for n in names:
            p = os.path.join(root, n)
            if not os.path.isdir(p) or n.startswith(".") or n.lower() in deny:
                continue
            ap = os.path.abspath(p)
            if ap in member_paths:
                continue
            if any(k and (ap == k or ap.startswith(k + os.sep)) for k in known):
                continue
            if not gs_looks_like_project(p, cfg):
                continue
            try:
                if gs_dir_mb(p) > float(cfg.get("max_scan_mb") or 800):
                    continue
            except Exception:
                pass
            cfg.setdefault("projects", []).append({
                "name": gs_clean_name(n), "path": ap, "enabled": True,
                "private": bool(cfg.get("private", True)), "auto": True})
            known.append(ap)
            added.append(ap)
    if added:
        gs_save(cfg)
        gs_log("autoscan 登记新项目: " + ", ".join(added))
    return added


def gs_sync_all(only=None, message=None, force=False, autoscan=True, dry=False):
    """跨进程互斥：上一轮还没跑完就直接跳过（timer 每 5 分钟触发，一轮可能更久）。"""
    lk = _flock(GS_RUNLOCK)
    if lk is None:
        gs_log("sync-all 跳过：上一轮还在跑")
        return {"ok": True, "skipped": "another sync-all is still running", "time": now()}
    try:
        return _gs_sync_all_inner(only=only, message=message, force=force,
                                  autoscan=autoscan, dry=dry)
    finally:
        _funlock(lk)


def _gs_sync_all_inner(only=None, message=None, force=False, autoscan=True, dry=False):
    cfg = gs_load()
    if autoscan and cfg.get("auto_register", True):
        gs_autoscan(cfg)
        cfg = gs_load()
    out = []
    for e in (cfg.get("projects") or []):
        # only 过滤放最前面：指定单个项目同步时，别把其它项目的「跳过」结果也塞回来
        if only:
            nm = str(only).lower()
            if not (nm in (e.get("name") or "").lower() or
                    os.path.abspath(str(only)) == os.path.abspath(e.get("path") or "")):
                continue
        # 目录已经没了的条目（删掉的项目/临时目录）：自动停用，不再每轮白跑；
        # 目录以后又出现就自动恢复
        _p = e.get("path") or ""
        if _p and not os.path.isdir(_p):
            if e.get("enabled", True):
                e["enabled"] = False
                e["disabled_reason"] = "目录不存在，%s 自动停用" % now()
                gs_save(cfg)
                gs_log("自动停用不存在的项目: %s (%s)" % (e.get("name"), _p))
            out.append({"name": e.get("name"), "path": _p, "ok": True,
                        "skipped": "目录不存在，已停用"})
            continue
        if e.get("disabled_reason") and not e.get("enabled", True):
            e["enabled"] = True
            e.pop("disabled_reason", None)
            gs_save(cfg)
            gs_log("目录已恢复，自动重新启用: %s (%s)" % (e.get("name"), _p))
        if not e.get("enabled", True):
            continue
        # 失败退避：连续 3 次失败（mtg 的 pre-commit、坏 refspec 之类）就 6 小时后再试，
        # 不再每 5 分钟撞同一堵墙、把日志刷满。手动指定 only 时无视退避，立刻重试。
        if not force and not dry and not only and int(e.get("fail_count") or 0) >= 3 and (e.get("next_try") or 0) > time.time():
            out.append({"name": e.get("name"), "path": e.get("path"), "ok": True,
                        "skipped": "退避中（连续失败 %s 次）：%s" % (e.get("fail_count"),
                                                                   e.get("last_error") or "")[:160]})
            continue
        r = gs_sync_project(e, message=message, force=force, dry=dry)
        out.append(r)
        try:
            if not dry:
                if r.get("ok"):
                    if e.get("fail_count") or e.get("next_try") or e.get("last_error"):
                        _prev = int(e.get("fail_count") or 0)
                        e.pop("fail_count", None)
                        e.pop("next_try", None)
                        e.pop("last_error", None)
                        gs_save(cfg)
                        if _prev >= 3:
                            _gs_notify("✅ Git 备份已恢复\n项目：%s\n仓库：%s"
                                       % (e.get("name"), e.get("repo") or "-"))
                else:
                    e["fail_count"] = int(e.get("fail_count") or 0) + 1
                    e["last_error"] = str(r.get("error") or "")[:200]
                    if e["fail_count"] >= 3:
                        e["next_try"] = int(time.time()) + 6 * 3600
                    gs_save(cfg)
                    # 连续失败告警：3 / 6 / 12 次各推一条，之后每 24 次一条，
                    # 既不会静默断链，也不会在退避期里刷屏。
                    _fc = int(e.get("fail_count") or 0)
                    if _fc >= 3 and (_fc in (3, 6, 12) or _fc % 24 == 0):
                        _gs_notify(
                            "⚠️ Git 备份连续失败 %d 次\n"
                            "项目：%s\n仓库：%s\n错误：%s\n"
                            "已进入 6 小时退避，修好后会自动恢复。"
                            % (_fc, e.get("name"), e.get("repo") or "-",
                               (e.get("last_error") or "-")[:300]))
        except Exception:
            pass
        if r.get("repo_created"):
            time.sleep(float(os.environ.get("SSH_GIT_REPO_GAP", "3")))
        if r.get("repo"):
            if e.get("repo") != r["repo"]:
                e["repo"] = r["repo"]
            gs_save(cfg)
    ok = all([x.get("ok") for x in out]) if out else True
    return {"ok": ok, "count": len(out), "backed_up": len([x for x in out if x.get("pushed")]),
            "results": out, "time": now()}


def gs_project_status(e):
    path = e.get("path") or ""
    st = {"name": e.get("name"), "path": path, "repo": e.get("repo"),
          "enabled": e.get("enabled", True), "exists": os.path.isdir(path)}
    if not st["exists"]:
        return st
    if not os.path.exists(os.path.join(path, ".git")):
        st["git"] = False
        try:
            _c = gs_load()
            if _c.get("ephemeral_git") and e.get("repo"):
                st["ephemeral"] = True
                _r = gs_api("GET", "/repos/%s/commits?per_page=1" % e["repo"])
                if _r.get("ok") and _r.get("data"):
                    _d = _r["data"][0]
                    st["head"] = _d.get("sha", "")[:7]
                    st["head_msg"] = ((_d.get("commit") or {}).get("message") or "").splitlines()[0][:80]
                    st["head_date"] = ((_d.get("commit") or {}).get("author") or {}).get("date")
        except Exception:
            pass
        return st
    st["git"] = True
    st["branch"] = gs_git(path, "branch --show-current")[1].strip()
    st["head"] = gs_git(path, "rev-parse --short HEAD")[1].strip()
    st["dirty_files"] = len([x for x in gs_git(path, "status --porcelain")[1].splitlines() if x.strip()])
    st["remote"] = gs_git(path, "remote get-url origin")[1].strip().split("@")[-1]
    return st


def gs_ensure_worker():
    with GS_LOCK:
        t = GS_WORKER.get("thread")
        if t and t.is_alive():
            return
        t = threading.Thread(target=gs_worker, daemon=True)
        GS_WORKER["thread"] = t
        t.start()


def gs_worker():
    while True:
        GS_EVENT.wait()
        time.sleep(float(os.environ.get("SSH_GIT_DEBOUNCE", "25")))
        GS_EVENT.clear()
        try:
            r = gs_sync_all(autoscan=True)
            for x in (r.get("results") or []):
                gs_log("auto-sync %s ok=%s changed=%s pushed=%s %s"
                       % (x.get("name"), x.get("ok"), x.get("changed"), x.get("pushed"), x.get("error") or ""))
        except Exception as ex:
            gs_log("auto-sync 异常: %s" % ex)


def gs_mark_dirty(path):
    """写文件后调用：命中已登记项目则排队同步；命中新项目目录则自动登记"""
    try:
        if not path:
            return None
        cfg = gs_load()
        ap = os.path.abspath(path)
        hit = []
        for e in (cfg.get("projects") or []):
            p = os.path.abspath(e.get("path") or "")
            if p and (ap == p or ap.startswith(p + os.sep)) and e.get("enabled", True):
                hit.append(e.get("name"))
        if not hit and cfg.get("auto_register", True):
            for r in (cfg.get("auto_scan_roots") or []):
                if ap.startswith(os.path.abspath(r) + os.sep):
                    hit = gs_autoscan(cfg)
                    break
        if hit:
            gs_ensure_worker()
            GS_EVENT.set()
        return hit or None
    except Exception as ex:
        return {"error": str(ex)}


def gs_cli(argv):
    cmd = (argv[0] if argv else "sync-all").lower()
    if cmd in ("sync-all", "sync"):
        res = gs_sync_all(only=(argv[1] if len(argv) > 1 else None), autoscan=True)
        gs_log("cli sync-all ok=%s count=%s backed_up=%s skipped=%s" % (
            res.get("ok"), res.get("count"), res.get("backed_up"), res.get("skipped")))
        print(json.dumps(res, ensure_ascii=False)[:3000])
        return 0
    if cmd == "scan":
        print(json.dumps(gs_autoscan(), ensure_ascii=False))
        return 0
    if cmd in ("secrets-backup", "secrets", "snapshot", "snapshot-release", "backup-status"):
        if bj is None:
            print(json.dumps({"ok": False, "error": "backup_jobs 模块未加载"}))
            return 1
        arg = "status" if cmd == "backup-status" else ("secrets-backup" if cmd.startswith("secret") else "snapshot")
        return bj.main([arg] + list(argv[1:]))
    if cmd == "status":
        cfg = gs_load()
        print(json.dumps([gs_project_status(e) for e in (cfg.get("projects") or [])],
                         ensure_ascii=False, indent=2))
        return 0
    print("unknown command: %s" % cmd)
    return 2


# ---------- Git 同步工具 ----------

def t_git_sync(a):
    if a.get("path") and not a.get("name"):
        path = os.path.abspath(str(a["path"]))
        if not os.path.isdir(path):
            return {"ok": False, "error": "path 不存在: %s" % path}
        cfg = gs_load()
        ent = None
        for e in (cfg.get("projects") or []):
            if os.path.abspath(e.get("path") or "") == path:
                ent = e
                break
        if ent is None:
            ent = {"name": gs_clean_name(a.get("name") or os.path.basename(path)), "path": path,
                   "enabled": True, "private": bool(a.get("private", True))}
            cfg.setdefault("projects", []).append(ent)
        if a.get("repo"):
            ent["repo"] = a["repo"]
        if a.get("branch"):
            ent["branch"] = a["branch"]
        gs_save(cfg)
        return gs_sync_project(ent, message=a.get("message"), force=bool(a.get("force")))
    if a.get("all") or not a.get("name"):
        return gs_sync_all(only=a.get("name"), message=a.get("message"),
                           force=bool(a.get("force")), autoscan=bool(a.get("autoscan", True)))
    cfg = gs_load()
    nm = str(a.get("name")).lower()
    for e in (cfg.get("projects") or []):
        if nm in (e.get("name") or "").lower() or os.path.abspath(str(a.get("name"))) == os.path.abspath(e.get("path") or ""):
            if a.get("branch"):
                e["branch"] = a["branch"]
            if a.get("private") is not None:
                e["private"] = bool(a["private"])
            if a.get("repo"):
                e["repo"] = a["repo"]
            gs_save(cfg)
            return gs_sync_project(e, message=a.get("message"), force=bool(a.get("force")))
    return {"ok": False, "error": "未找到项目: %s（先用 ssh_git_watch add 登记）" % a.get("name")}


def t_git_watch(a):
    action = (a.get("action") or "list").lower()
    cfg = gs_load()
    if action == "list":
        return {"ok": True, "config": GS_CFG, "auto_register": cfg.get("auto_register"),
                "auto_scan_roots": cfg.get("auto_scan_roots"),
                "exclude_dirs": cfg.get("exclude_dirs"), "exclude_globs": cfg.get("exclude_globs"),
                "count": len(cfg.get("projects") or []),
                "projects": [gs_project_status(e) for e in (cfg.get("projects") or [])]}
    path = os.path.abspath(str(a.get("path") or ""))
    if action in ("add", "register"):
        if not path or not os.path.isdir(path):
            return {"ok": False, "error": "path 不存在"}
        for e in (cfg.get("projects") or []):
            if os.path.abspath(e.get("path") or "") == path:
                return {"ok": True, "existed": True, "project": e}
        ent = {"name": gs_clean_name(a.get("name") or os.path.basename(path)), "path": path,
               "enabled": bool(a.get("enabled", True)), "private": bool(a.get("private", True))}
        if a.get("repo"):
            ent["repo"] = a["repo"]
        if a.get("branch"):
            ent["branch"] = a["branch"]
        if a.get("extra_exclude_globs"):
            ent["extra_exclude_globs"] = [x.strip() for x in str(a["extra_exclude_globs"]).split(",") if x.strip()]
        cfg.setdefault("projects", []).append(ent)
        gs_save(cfg)
        return {"ok": True, "added": ent,
                "hint": "已登记；调用 ssh_git_sync name=%s 立即备份" % ent["name"]}
    if action in ("remove", "delete"):
        nm = (a.get("name") or "").strip().lower()
        before = len(cfg.get("projects") or [])
        cfg["projects"] = [e for e in (cfg.get("projects") or [])
                           if not ((nm and nm == (e.get("name") or "").lower()) or
                                   (path and os.path.abspath(e.get("path") or "") == path))]
        gs_save(cfg)
        return {"ok": True, "removed": before - len(cfg["projects"]),
                "note": "仅取消自动同步，GitHub仓库与代码不受影响"}
    return {"ok": False, "error": "action 需为 add / remove / list"}


def t_git_status(a):
    cfg = gs_load()
    nm = (a.get("name") or "").strip().lower()
    out = []
    for e in (cfg.get("projects") or []):
        if nm and nm not in (e.get("name") or "").lower() and \
                os.path.abspath(str(a.get("name") or "")) != os.path.abspath(e.get("path") or ""):
            continue
        out.append(gs_project_status(e))
    return {"ok": True, "count": len(out), "projects": out,
            "token_set": bool(gs_token()), "worker_alive": bool(GS_WORKER.get("thread") and GS_WORKER["thread"].is_alive())}


# ---------- 密钥备份 / 快照发布 ----------

def t_secrets_backup(a):
    if bj is None:
        return {"ok": False, "error": "backup_jobs 模块未加载"}
    return bj.secrets_backup(retention=int(a.get("retention") or 3),
                            dry=bool(a.get("dry_run")), force=bool(a.get("force")),
                            min_interval_hours=float(a.get("min_interval_hours") or 20))


def t_snapshot_release(a):
    if bj is None:
        return {"ok": False, "error": "backup_jobs 模块未加载"}
    return bj.snapshot_release(retention=int(a.get("retention") or 8), tag=a.get("tag"),
                              dry=bool(a.get("dry_run")),
                              include_secrets=bool(a.get("include_secrets", True)),
                              with_sources=bool(a.get("with_sources", True)))


def t_backup_status(a):
    if bj is None:
        return {"ok": False, "error": "backup_jobs 模块未加载"}
    return bj.status()


TOOLS = [
    ("ssh_exec", "在服务器执行 shell 命令", {"command": "str", "timeout": "int", "cwd": "str"}, t_exec),
    ("ssh_ls", "列出目录", {"path": "str"}, t_ls),
    ("ssh_read_file", "读取文件", {"path": "str", "offset": "int", "limit": "int"}, t_read_file),
    ("ssh_write_file", "写入文件", {"path": "str", "content": "str", "mode": "str"}, t_write_file),
    ("ssh_edit_file", "替换文件内容", {"path": "str", "old": "str", "new": "str", "count": "int"}, t_edit_file),
    ("ssh_service", "systemd 服务管理", {"action": "str", "name": "str"}, t_service),
    ("ssh_disk_usage", "磁盘/目录占用", {}, t_disk),
    ("ssh_system_info", "系统负载/内存/进程", {}, t_sysinfo),
    ("ssh_http_request", "发起 HTTP 请求", {"url": "str", "method": "str", "headers": "obj", "body": "str", "timeout": "int", "max_chars": "int"}, t_http),
    ("ssh_docker", "Docker 管理", {"action": "str", "name": "str", "lines": "int"}, t_docker),
    ("ssh_ports", "查看监听端口", {}, t_port),
    ("ssh_job_start", "后台跑长命令（不等结果，立刻返回 job_id）", {"command": "str", "cwd": "str"}, t_job_start),
    ("ssh_job_status", "查后台任务状态", {"job_id": "str"}, t_job_status),
    ("ssh_job_log", "取后台任务日志：带 since_pos 只返回新增部分（边跑边看），wait>0 时最多等 N 秒等新输出",
     {"job_id": "str", "since_pos": "int", "wait": "int"}, t_job_log),
    ("ssh_exec_stream", "执行命令并流式查看：先阻塞 wait 秒（默认 5）带回这段输出，任务继续跑，之后用 ssh_job_log 追增量（长任务首选）",
     {"command": "str", "cwd": "str", "wait": "int"}, t_exec_stream),
    ("ssh_job_kill", "终止后台任务", {"job_id": "str"}, t_job_kill),
    ("ssh_job_list", "列后台任务", {}, t_job_list),
    ("ssh_ping", "连通性测试", {}, t_ping),
    ("ssh_git_sync", "把服务器项目同步备份到 GitHub（不传参数=全量；未登记项目自动建私有仓）", {"name": "str", "path": "str", "all": "bool", "repo": "str", "branch": "str", "private": "bool", "message": "str", "force": "bool", "autoscan": "bool"}, t_git_sync),
    ("ssh_git_watch", "项目自动同步登记表管理（add/remove/list）", {"action": "str", "path": "str", "name": "str", "repo": "str", "branch": "str", "private": "bool", "enabled": "bool", "extra_exclude_globs": "str"}, t_git_watch),
    ("ssh_git_status", "查看各项目同步状态（git/脏文件/远端/最新提交）", {"name": "str"}, t_git_status),
    ("ssh_secrets_backup", "加密备份服务器密钥与数据库到 GitHub 私有仓（AES-256，自动保留最近 N 份）",
     {"dry_run": "bool", "force": "bool", "retention": "int", "min_interval_hours": "int"}, t_secrets_backup),
    ("ssh_snapshot_release", "发布快照 Release（各项目源码 tar.gz + 加密密钥包）",
     {"tag": "str", "retention": "int", "include_secrets": "bool", "with_sources": "bool", "dry_run": "bool"}, t_snapshot_release),
    ("ssh_backup_status", "查看密钥备份仓与快照发布仓的状态", {}, t_backup_status),
]
TOOL_MAP = {n: (d, s, f) for (n, d, s, f) in TOOLS}


# ---------- 扩展工具（extra_tools.py）----------
for _mod in ("extra_tools", "extra_tools2", "extra_tools3", "extra_tools4", "extra_tools5"):
    try:
        _m = __import__(_mod)
        _names = {t[0] for t in TOOLS}
        TOOLS = TOOLS + [t for t in _m.EXTRA_TOOLS if t[0] not in _names]
    except Exception as _e:
        print("[ssh-mcp] %s 加载失败: %s" % (_mod, _e), flush=True)
TOOL_MAP = {n: (d, s, f) for (n, d, s, f) in TOOLS}


def shell_quote(s):
    if s is None:
        return "''"
    return "'" + str(s).replace("'", "'\\''") + "'"


def schema_of(params):
    # 注意：bool 必须映射成 boolean，否则客户端会把它当字符串传，
    # 而 "false" 在 Python 里是真值 -> 会出现「dry_run=false 却真跑」这类事故。
    tmap = {"str": "string", "int": "integer", "bool": "boolean",
            "obj": "object", "list": "array"}
    return {"type": "object", "properties": {k: {"type": tmap.get(v, "string")}
                                             for k, v in (params or {}).items()}}


def coerce_args(schema, args):
    """按工具签名把参数归一化：bool -> 真正的 bool，int -> int（兼容 "true"/"false"/"1"/"0"）"""
    out = {}
    for k, v in (args or {}).items():
        t = (schema or {}).get(k)
        if t == "bool" and not isinstance(v, bool):
            if isinstance(v, (int, float)):
                v = bool(v)
            elif isinstance(v, str):
                v = v.strip().lower() in ("1", "true", "yes", "on", "y")
            elif v is None:
                v = False
        elif t == "int" and not isinstance(v, int):
            try:
                v = int(str(v).strip())
            except Exception:
                pass
        out[k] = v
    for k, t in (schema or {}).items():
        out.setdefault(k, None)
    return {k: v for k, v in out.items() if v is not None}


class H(BaseHTTPRequestHandler):
    server_version = "ssh-mcp/1.0"

    def log_message(self, *a):
        pass

    def _reqlog(self, code=None, extra=""):
        """临时诊断：只在 SSHMCP_REQLOG=1 时记录请求元信息（token 值打码）"""
        if not os.environ.get("SSHMCP_REQLOG"):
            return
        try:
            import re as _re
            pth = _re.sub(r"(token|key)=([^&]*)", r"\1=***", self.path or "")
            h = self.headers
            line = "[reqlog] %s %s %s code=%s ua=%r accept=%r ct=%r mcp-sess=%r %s" % (
                now(), self.command, pth, code,
                (h.get("User-Agent") or "")[:100],
                (h.get("Accept") or "")[:70],
                (h.get("Content-Type") or "")[:40],
                (h.get("Mcp-Session-Id") or "")[:20], extra)
            with open("/var/log/ssh-mcp.log", "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        self._reqlog(code)
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        # 只有在 SSHMCP_OAUTH_ADVERTISE=1 时才在 401 里广播 OAuth 元数据。
        # 默认关闭：客户端（MCP 规范）一看到 401 + WWW-Authenticate 就会自动转去走 OAuth，
        # 表现为「明明 URL 里带了 token，还要我授权」。默认关掉，静态 token / Bearer 直接可用。
        if code == 401 and os.environ.get("SSHMCP_OAUTH_ADVERTISE") == "1":
            try:
                self.send_header("WWW-Authenticate",
                                 'Bearer resource_metadata="%s/.well-known/oauth-protected-resource"' % oauth_mcp.public_base(self))
            except Exception:
                pass
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization,Content-Type,X-Api-Key,Mcp-Session-Id")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _path(self):
        p = urlparse(self.path).path
        for pre in ("/ssh-mcp", "/sshmcp"):
            if p.startswith(pre):
                p = p[len(pre):]
        return p or "/"

    def do_OPTIONS(self):
        self._send(204, b"")

    def _authed(self, q):
        if not TOKEN:
            self._reqlog(extra="auth=disabled ok=True")
            return True
        src = "none"
        key = (q.get("token", [None])[0] or q.get("key", [None])[0]
               or q.get("access_token", [None])[0])
        if key:
            src = "query"
        if not key:
            h = self.headers.get("Authorization", "")
            if h.lower().startswith("bearer "):
                key = h[7:].strip()
                src = "bearer"
        if not key:
            key = (self.headers.get("X-Api-Key") or "").strip() or None
            if key:
                src = "xapikey"
        ok = False
        for cand in (TOKEN, TOKEN_PREV, TOKEN_PREV2, TOKEN_PREV3):
            if cand and key == cand:
                ok = True
                break
        if not ok:
            ok = bool(oauth_mcp.check_token(key))
        self._reqlog(extra="auth=%s keylen=%d ok=%s" % (src, len(key or ""), ok))
        return ok

    def do_GET(self):
        p = self._path()
        q = parse_qs(urlparse(self.path).query)
        if oauth_mcp.handle(self):
            return
        if p in ("/health", "/health/services") and not self._authed(q):
            return self._send(401, {"error": "unauthorized",
                                    "hint": "需 ?token=<MCP_TOKEN> 或请求头 Authorization: Bearer <token>"})
        if p == "/":
            # 探活端点不鉴权、不泄露工具清单：只回服务名，避免客户端的探测请求吃到 401 后误判「需要授权」
            return self._send(200, {"ok": True, "service": "ssh-mcp", "time": now(),
                                    "hint": "MCP 端点：POST /mcp?token=<你的密钥>"})
        if p == "/health":
            return self._send(200, {"ok": True, "service": "ssh-mcp", "time": now(),
                                    "host": subprocess.run("hostname", shell=True,
                                    capture_output=True, text=True).stdout.strip()})
        if p == "/health/services":
            names = ["student-api", "nginx", "memory-hub", "zsapi-go", "php8.3-fpm", "fail2ban"]
            out = {}
            for n in names:
                r = subprocess.run("systemctl is-active " + n, shell=True, capture_output=True, text=True)
                out[n] = r.stdout.strip() or "inactive"
            return self._send(200, {"ok": True, "services": out})
        if p in ("/mcp", "/sse"):
            q = parse_qs(urlparse(self.path).query)
            if not self._authed(q):
                return self._send(401, {"error": "unauthorized", "hint": "工具清单需要 ?token=..."})
            accept = self.headers.get("Accept", "") or ""
            if "text/event-stream" in accept or p == "/sse":
                return self._sse()
            return self._send(200, {"ok": True, "service": "ssh-mcp",
                                    "message": "这是 MCP 端点。请在 AI 客户端里配置，"
                                               "或用 POST 发送 JSON-RPC（initialize / tools/list / tools/call）。",
                                    "time": now(), "tools_count": len(TOOLS),
                                    "tools": [n for n, _, _, _ in TOOLS]})
        return self._send(404, {"error": "not_found", "path": p})

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(b": connected to ssh-mcp\n\n")
            self.wfile.flush()
            while True:
                time.sleep(15)
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except Exception:
            return

    def do_DELETE(self):
        q = parse_qs(urlparse(self.path).query)
        if not self._authed(q):
            return self._send(401, {"error": "unauthorized"})
        return self._send(200, {"ok": True, "message": "session closed"})

    def do_POST(self):
        p = self._path()
        q = parse_qs(urlparse(self.path).query)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}
        if oauth_mcp.handle(self, body=body, raw=raw):
            return
        if not self._authed(q):
            return self._send(401, {"jsonrpc": "2.0", "id": body.get("id"),
                                    "error": {"code": -32001, "message": "unauthorized"}})
        if isinstance(body, list):
            # JSON-RPC 批量：逐条回错误，别让 handler 抛异常（异常会导致 CF 502，客户端会当成服务坏了）
            return self._send(200, [
                {"jsonrpc": "2.0",
                 "id": (b.get("id") if isinstance(b, dict) else None),
                 "error": {"code": -32600, "message": "batch not supported, send one request per call"}}
                for b in body])
        if p in ("/mcp", "/"):
            # 只有显式要求流式（URL 带 ?stream=1 或请求头 X-Mcp-Stream）时才走 SSE，
            # 其它一切照旧返回 JSON —— 保证任何客户端的现有行为都不变。
            if body.get("method") == "tools/call" and self._stream_on(q):
                return self._mcp_stream(body)
            return self._mcp(body)
        return self._send(404, {"error": "not_found", "path": p})

    def _mcp(self, body):
        mid = body.get("id")
        method = body.get("method")
        if method == "initialize":
            return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}, "logging": {}},
                "serverInfo": {"name": "ssh-mcp", "version": "1.0.0"}}})
        if method in ("notifications/initialized", "notifications/cancelled"):
            return self._send(200, b"")
        if method == "ping":
            return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {}})
        if method == "tools/list":
            tl = [{"name": n, "description": d, "inputSchema": schema_of(s)} for n, d, s, f in TOOLS]
            return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {"tools": tl}})
        if method == "tools/call":
            pr = body.get("params") or {}
            name = pr.get("name")
            args = pr.get("arguments") or {}
            if name not in TOOL_MAP:
                return self._send(200, {"jsonrpc": "2.0", "id": mid, "error":
                                        {"code": -32602, "message": "unknown tool"}})
            try:
                res = TOOL_MAP[name][2](coerce_args(TOOL_MAP[name][1], args))
            except Exception as e:
                res = {"ok": False, "error": str(e)}
            # code-gate 统一出口：写入类做同步快检，所有工具都带回本项目的未读告警
            if CQG and isinstance(res, dict):
                try:
                    _p = None
                    if name in ("ssh_write_file", "ssh_edit_file"):
                        _p = (args or {}).get("path")
                    _repo = None
                    if not _p:
                        _hint = (args or {}).get("cwd") or (args or {}).get("path")
                        if not _hint and name == "ssh_exec":
                            # 从命令里的 cd 推断工作目录（如 "cd /opt/x && ..."）
                            import re as _re
                            _m = _re.search(r"(?:^|&&|;|\|)\s*cd\s+([^\s;&|]+)", (args or {}).get("command") or "")
                            if _m:
                                _hint = _m.group(1).strip("'\"")
                        if _hint:
                            _repo = CQG.project_of(_hint)
                    res = CQG.wrap_result(res, _p, _repo)
                except Exception as _e:
                    res["code_gate_bridge_error"] = str(_e)[:120]
            return self._send(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}})
        return self._send(200, {"jsonrpc": "2.0", "id": mid, "error":
                                {"code": -32601, "message": "method not found"}})

    # ---------- 真·流式：tools/call 用 SSE 边跑边推（2026-11-15 新增）----------
    # 只在 URL 带 ?stream=1 或请求头 X-Mcp-Stream 时启用；不带就完全走上面的 JSON 老路径。
    def _stream_on(self, q):
        v = (q.get("stream", [""])[0] or "").strip().lower()
        h = (self.headers.get("X-Mcp-Stream") or "").strip().lower()
        return v not in ("", "0", "off", "false") or h not in ("", "0", "off", "false")

    def _sse_send(self, obj):
        data = json.dumps(obj, ensure_ascii=False).replace("\r", "").replace("\n", "\\n")
        self.wfile.write(("data: " + data + "\n\n").encode("utf-8"))
        self.wfile.flush()

    def _sse_result(self, mid, res):
        self._sse_send({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}]}})

    def _mcp_stream(self, body):
        mid = body.get("id")
        pr = body.get("params") or {}
        name = pr.get("name")
        try:
            args = coerce_args(TOOL_MAP[name][1], pr.get("arguments") or {}) if name in TOOL_MAP else {}
        except Exception:
            args = pr.get("arguments") or {}
        ptok = (pr.get("_meta") or {}).get("progressToken")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.close_connection = True
        try:
            if name not in TOOL_MAP:
                return self._sse_send({"jsonrpc": "2.0", "id": mid, "error":
                                       {"code": -32602, "message": "unknown tool"}})
            # 只有「跑得久、边跑边有输出」的命令类工具才推流；其余工具照旧一次性返回
            if name not in ("ssh_exec", "ssh_exec_stream"):
                try:
                    res = TOOL_MAP[name][2](args)
                except Exception as e:
                    res = {"ok": False, "error": str(e)}
                return self._sse_result(mid, res)
            cmd = args.get("command") or ""
            if not cmd:
                return self._sse_result(mid, {"ok": False, "error": "command required"})
            cmd, notes = esc_pkill(cmd)
            jid = _start_job(cmd, args.get("cwd"))
            hard = int(args.get("timeout") or 900)
            deadline = time.time() + max(1, hard)
            # 分段返回：App 不渲染 notification 时，靠「每次调用最多等 budget 秒就把已有输出交回去、
            # 任务继续在后台跑」来实现准实时 —— 否则客户端会一直转到命令结束（实测 20 秒啥也看不到）。
            budget = float(args.get("wait") or 8)
            soft = time.time() + max(1.0, min(budget, 30))
            pos = 0
            beat = time.time()
            timed_out = False
            while True:
                snap = _job_snap(jid) or {}
                text, total, _ = _job_log_view(snap, pos)
                if text:
                    pos = total
                    if ptok is not None:
                        self._sse_send({"jsonrpc": "2.0", "method": "notifications/progress",
                                        "params": {"progressToken": ptok, "progress": total}})
                    self._sse_send({"jsonrpc": "2.0", "method": "notifications/message",
                                    "params": {"level": "info", "logger": "ssh-mcp", "data": cut(text)}})
                    beat = time.time()
                if snap.get("status") in ("done", "error", "killed"):
                    break
                if time.time() >= soft:          # 到预算就先把当前输出交回去（任务继续跑）
                    break
                if time.time() >= deadline:
                    timed_out = True
                    t_job_kill({"job_id": jid})
                    break
                if time.time() - beat > 10:      # 心跳，防代理把「长时间没数据」的连接掐掉
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    beat = time.time()
                time.sleep(0.15)
            snap = _job_snap(jid) or {}
            text, total, _ = _job_log_view(snap, 0)
            st = snap.get("status")
            running = st not in ("done", "error", "killed")
            res = {"ok": True, "job_id": jid, "status": st, "done": not running,
                   "exit_code": snap.get("exit"), "output": cut(text),
                   "next_pos": total, "streamed_chars": total}
            if running:
                res["hint"] = ("命令还在后台跑。继续调用 ssh_job_log(job_id=\"%s\", since_pos=%d, wait=8) "
                               "拿后面的输出，反复调直到 status=done；要中止用 ssh_job_kill。" % (jid, total))
            else:
                # 2026-11-25：以前这里再塞一份 res["stdout"]=cut(text)，和上面的 "output"
                # 一模一样 → 客户端把同一段输出渲染两遍、白烧 token。统一只留 "output"。
                res["ok"] = (snap.get("exit") == 0) and not timed_out
            if timed_out:
                res["error"] = "TIMEOUT after %ss（把 timeout 调大即可）" % hard
            if notes:
                res["notes"] = notes
            self._sse_result(mid, res)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            try:
                self._sse_result(mid, {"ok": False, "error": str(e)})
            except Exception:
                pass


def main():
    if len(sys.argv) > 1:
        return gs_cli(sys.argv[1:])
    print("[ssh-mcp] listening on %s:%d token_set=%s" % (HOST, PORT, bool(TOKEN)), flush=True)
    srv = ThreadingHTTPServer((HOST, PORT), H)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()