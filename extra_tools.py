"""ssh-mcp 扩展工具集（2026-10-11 增补）

补齐运维时常缺的能力：日志、文件检索、内容搜索、删除、进程、网络诊断、
二进制收发、定时任务、一键自检。

约定：与 mcp_server.py 的 TOOLS 项同构 -> (name, description, schema, func)
schema 取值 str/int/bool/obj/list；函数入参为 dict，返回可 JSON 化的 dict。
纯标准库实现，可独立加载（不在 mcp_server 内也能跑）。
"""

import base64
import os
import subprocess

MAX_OUT = 120000


# ---------- 内部小工具 ----------

def _cut(s, n=MAX_OUT):
    s = s or ""
    return s if len(s) <= n else s[:n] + "\n...[truncated %d bytes]" % (len(s) - n)


def _q(s):
    if s is None:
        return "''"
    return "'" + str(s).replace("'", "'\\''") + "'"


def _run(cmd, timeout=60, cwd=None):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout, cwd=cwd)
        return (p.returncode,
                _cut(p.stdout.decode("utf-8", "replace")),
                _cut(p.stderr.decode("utf-8", "replace")))
    except subprocess.TimeoutExpired as e:
        o = e.stdout.decode("utf-8", "replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return 124, _cut(o), "TIMEOUT after %ss" % timeout
    except Exception as e:
        return 1, "", str(e)


def _flag(a, key, default=False):
    """宽松布尔解析：兼容 true/false、"true"/"false"、1/0、yes/no"""
    v = a.get(key, default)
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on", "y")


def _int(a, key, default=0, lo=None, hi=None):
    try:
        v = int(a.get(key, default))
    except Exception:
        v = default
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _mark(path):
    """命中已登记项目时排队自动同步（懒加载，出错不影响主流程）"""
    try:
        import mcp_server
        return mcp_server.gs_mark_dirty(path)
    except Exception as e:
        return {"error": str(e)}


# ---------- 1. 日志 ----------

def t_logs(a):
    unit = (a.get("unit") or "").strip()
    path = (a.get("path") or "").strip()
    n = _int(a, "lines", 200, 1, 20000)
    kw = (a.get("filter") or "").strip()
    if unit:
        cmd = "journalctl -u %s -n %d --no-pager -o short-iso" % (_q(unit), n)
        if a.get("since"):
            cmd += " --since %s" % _q(a["since"])
    elif path:
        cmd = "tail -n %d %s" % (n, _q(path))
    else:
        return {"ok": False, "error": "unit 或 path 必填"}
    if kw:
        cmd += " | grep -i -- %s" % _q(kw)
    code, out, err = _run(cmd, 90)
    return {"ok": code == 0, "source": unit or path, "lines": n,
            "output": out, "error": err}


# ---------- 2. 文件尾部 ----------

def t_tail(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    if a.get("kb"):
        code, out, err = _run("tail -c %d %s" % (_int(a, "kb", 64, 1, 4096) * 1024, _q(path)), 60)
    else:
        code, out, err = _run("tail -n %d %s" % (_int(a, "lines", 200, 1, 20000), _q(path)), 60)
    return {"ok": code == 0, "path": path, "output": out, "error": err}


# ---------- 3. 查找文件 ----------

def t_find(a):
    root = a.get("path") or "/opt"
    parts = ["find", _q(root), "-xdev"]
    if a.get("type") in ("f", "d"):
        parts += ["-type", a["type"]]
    if a.get("name"):
        parts += ["-name", _q(a["name"])]
    if a.get("ext"):
        parts += ["-name", _q("*." + str(a["ext"]).lstrip("."))]
    if a.get("mtime_days"):
        parts += ["-mtime", "-%d" % _int(a, "mtime_days", 7, 1, 3650)]
    if a.get("min_kb"):
        parts += ["-size", "+%dk" % _int(a, "min_kb", 1, 1, 10 ** 8)]
    for d in (".git", "node_modules", "__pycache__", ".venv", "venv", "lost+found"):
        parts += ["-not", "-path", _q("*/%s/*" % d)]
    parts += ["-printf", "'%TY-%Tm-%Td %TH:%TM %10s  %p\\n'"]
    cmd = " ".join(parts) + " 2>/dev/null | sort -r | head -n %d" % _int(a, "max", 200, 1, 2000)
    code, out, err = _run(cmd, 120)
    return {"ok": code == 0, "root": root, "output": out, "error": err}


# ---------- 4. 搜索文件内容 ----------

def t_grep(a):
    pat = a.get("pattern")
    if not pat:
        return {"ok": False, "error": "pattern required"}
    root = a.get("path") or "/opt"
    cmd = ["grep", "-rnI", "-E", "-m", str(_int(a, "max_per_file", 20, 1, 1000))]
    if _flag(a, "ignore_case", True):
        cmd.append("-i")
    if a.get("glob"):
        cmd.append("--include=" + _q(a["glob"]))
    for d in (".git", "node_modules", "__pycache__", ".venv", "venv"):
        cmd.append("--exclude-dir=" + d)
    cmd += ["--", _q(pat), _q(root)]
    code, out, err = _run(" ".join(cmd) + " | head -n %d" % _int(a, "max", 200, 1, 2000), 120)
    return {"ok": code in (0, 1), "pattern": pat, "root": root,
            "matches": len([x for x in out.splitlines() if x.strip()]),
            "output": out, "error": err}


# ---------- 5. 删除文件（默认演练） ----------

def t_rm(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    ap = os.path.abspath(path)
    if ap in ("/", "/opt", "/etc", "/usr", "/var", "/root", "/home", "/bin", "/sbin", "/boot", "/srv", "/mnt"):
        return {"ok": False, "error": "拒绝删除关键目录: %s" % ap}
    if not os.path.exists(ap):
        return {"ok": False, "error": "not found: %s" % ap}
    code, size, _ = _run("du -sh %s 2>/dev/null" % _q(ap), 120)
    code2, files, _ = _run("find %s | wc -l" % _q(ap), 60)
    info = {"ok": True, "path": ap, "size": (size or "").split("\t")[0],
            "entries": (files or "").strip(), "is_dir": os.path.isdir(ap)}
    if not _flag(a, "confirm", False):
        info.update({"dry_run": True, "deleted": False,
                     "hint": "确认无误后传 confirm=true 真正删除（默认只能演练）"})
        return info
    cmd = "rm -rf %s" % _q(ap) if (os.path.isdir(ap) and _flag(a, "recursive", True)) else "rm -f %s" % _q(ap)
    code3, out, err = _run(cmd, 180)
    info.update({"dry_run": False, "deleted": code3 == 0 and not os.path.exists(ap),
                 "error": err if code3 != 0 else ""})
    if info["deleted"]:
        info["git_sync"] = _mark(ap)
    return info


# ---------- 6. 进程 ----------

def t_process(a):
    action = (a.get("action") or "list").lower()
    if action == "list":
        name = (a.get("name") or "").strip()
        cmd = "ps -eo pid,ppid,user,pcpu,pmem,etime,cmd --sort=-pcpu --no-headers"
        if name:
            cmd += " | grep -i -- %s | grep -v grep" % _q(name)
        cmd += " | head -n %d" % _int(a, "lines", 30, 1, 500)
        code, out, err = _run(cmd, 60)
        return {"ok": code == 0, "output": out, "error": err}
    if action == "kill":
        sig = (a.get("signal") or "TERM").replace("-", "").upper()
        pid = _int(a, "pid", 0)
        name = (a.get("name") or "").strip()
        if pid:
            if pid in (1,):
                return {"ok": False, "error": "拒绝 kill pid=1"}
            cmd = "kill -%s %d" % (sig, pid)
        elif name:
            cmd = "pkill -%s -f -- %s" % (sig, _q(name))
        else:
            return {"ok": False, "error": "pid 或 name 必填"}
        code, out, err = _run(cmd, 30)
        return {"ok": code == 0, "signal": sig, "output": out or ("signal sent"),
                "error": err}
    return {"ok": False, "error": "unsupported action: %s（list|kill）" % action}


# ---------- 7. 网络诊断 ----------

def t_net(a):
    action = (a.get("action") or "http").lower()
    target = (a.get("target") or "").strip()
    if not target and action != "conn":
        return {"ok": False, "error": "target required"}
    if action == "ping":
        cmd = "ping -c %d -W 2 %s 2>&1 | tail -n 6" % (_int(a, "count", 3, 1, 20), _q(target))
    elif action == "dns":
        cmd = ("getent hosts %s; echo '--- dig ---'; (dig +short %s A 2>/dev/null || echo 'no dig'); "
               "echo '--- resolvectl ---'; (resolvectl query %s 2>/dev/null | head -5 || true)") % (
                  _q(target), _q(target), _q(target))
    elif action == "http":
        cmd = ("curl -sS -o /dev/null -m %d -w 'code=%%{http_code} time=%%{time_total}s size=%%{size_download} "
               "ip=%%{remote_ip} ssl=%%{ssl_verify_result}\\n' %s") % (
                  _int(a, "timeout", 20, 1, 300), _q(target))
    elif action == "tls":
        host = target.split(":")[0]
        cmd = ("echo | openssl s_client -connect %s -servername %s 2>/dev/null | openssl x509 -noout "
               "-subject -issuer -dates 2>/dev/null") % (_q(target + ("" if ":" in target else ":443")), _q(host))
    elif action == "port":
        cmd = "timeout 5 bash -c 'cat < /dev/null > /dev/tcp/%s/%d' && echo OPEN || echo CLOSED" % (
            _q(target.split(":")[0]), _int(a, "port", 443, 1, 65535))
    elif action == "conn":
        cmd = "ss -tunp state established 2>/dev/null | head -n %d" % _int(a, "lines", 25, 1, 200)
    elif action == "route":
        cmd = "ip -brief addr; echo '--- route ---'; ip route | head -20"
    else:
        return {"ok": False, "error": "unsupported action: %s（ping|dns|http|tls|port|conn|route）" % action}
    code, out, err = _run(cmd, 90)
    return {"ok": code == 0, "action": action, "target": target,
            "output": out, "error": err}


# ---------- 8. 上传/写入二进制 ----------

def t_upload(a):
    path = (a.get("path") or "").strip()
    b64 = a.get("content_base64") or ""
    if not path or not b64:
        return {"ok": False, "error": "path / content_base64 required"}
    try:
        if "," in b64[:64] and b64.lstrip()[:5] == "data:":
            b64 = b64.split(",", 1)[1]
        data = base64.b64decode(b64, validate=False)
    except Exception as e:
        return {"ok": False, "error": "base64 解码失败: %s" % e}
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        mode = str(a.get("mode") or "").strip()
        if mode:
            os.chmod(path, int(mode, 8))
        import hashlib
        return {"ok": True, "path": path, "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest()[:16],
                "git_sync": _mark(path)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- 9. 下载/读取二进制 ----------

def t_download(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    if not os.path.isfile(path):
        return {"ok": False, "error": "not a file: %s" % path}
    size = os.path.getsize(path)
    kb = _int(a, "max_kb", 256, 1, 4096)
    truncated = size > kb * 1024
    try:
        with open(path, "rb") as f:
            data = f.read(kb * 1024)
        code, magic, _ = _run("file -b %s" % _q(path), 30)
        return {"ok": True, "path": path, "size": size, "truncated": truncated,
                "mime_hint": (magic or "").strip(), "content_base64": base64.b64encode(data).decode()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ---------- 10. 定时任务 ----------

def t_timer(a):
    action = (a.get("action") or "list").lower()
    if action == "list":
        code, out, err = _run("systemctl list-timers --all --no-pager 2>&1 | head -40", 40)
    elif action == "units":
        code, out, err = _run("systemctl list-units --type=timer --all --no-pager --no-legend | head -40", 40)
    elif action == "show":
        name = (a.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "name required"}
        code, out, err = _run("systemctl status %s --no-pager -l 2>&1 | head -30; echo '--- unit ---'; "
                              "systemctl cat %s 2>&1 | head -40" % (_q(name), _q(name)), 40)
    elif action == "cron":
        code, out, err = _run("crontab -l 2>&1 | head -40; echo '--- /etc/cron.d ---'; "
                              "ls -la /etc/cron.d/ 2>/dev/null | head -20", 40)
    else:
        return {"ok": False, "error": "unsupported action: %s（list|units|show|cron）" % action}
    return {"ok": code == 0, "action": action, "output": out or err}


# ---------- 11. 一键自检 ----------

def t_selfcheck(a):
    out = {"ok": True, "time": __import__("time").strftime("%Y-%m-%d %H:%M:%S")}
    code, o, _ = _run("systemctl --failed --no-pager --no-legend | head -10", 30)
    out["failed_units"] = (o or "").strip() or "无"
    code, o, _ = _run("df -h / /opt 2>/dev/null | tail -2; echo '---'; free -h | head -2", 30)
    out["disk_mem"] = o
    code, o, _ = _run("for f in /etc/letsencrypt/live/*/fullchain.pem; do "
                      "printf '%s: ' \"$(dirname $f | xargs basename)\"; "
                      "openssl x509 -enddate -noout -in $f 2>/dev/null | cut -d= -f2; done", 60)
    out["certs_expire"] = o
    code, o, _ = _run("ss -lntp 2>/dev/null | awk 'NR>1 && $4 ~ /^0\\.0\\.0\\.0|^\\[::\\]|^\\*:/ {print $4\"\\t\"$6}' | sort -u", 30)
    out["public_binds"] = (o or "").strip() or "无"
    code, o, _ = _run("systemctl is-active fail2ban nginx ssh; echo '--- banned ---'; fail2ban-client status sshd 2>/dev/null | head -6", 40)
    out["services"] = o
    try:
        import mcp_server
        out["backup"] = mcp_server.t_backup_status({})
    except Exception as e:
        out["backup"] = {"error": str(e)}
    return out


EXTRA_TOOLS = [
    ("ssh_logs", "看日志（journalctl -u 服务 或 tail 文件，可过滤关键字）",
     {"unit": "str", "path": "str", "lines": "int", "since": "str", "filter": "str"}, t_logs),
    ("ssh_tail", "读取文件末尾（行或 KB，适合大日志）",
     {"path": "str", "lines": "int", "kb": "int"}, t_tail),
    ("ssh_find", "查找文件（按名字/后缀/修改时间/大小，跳过 .git 等）",
     {"path": "str", "name": "str", "ext": "str", "type": "str", "mtime_days": "int",
      "min_kb": "int", "max": "int"}, t_find),
    ("ssh_grep", "搜索文件内容（递归，可限后缀）",
     {"path": "str", "pattern": "str", "glob": "str", "ignore_case": "bool",
      "max": "int", "max_per_file": "int"}, t_grep),
    ("ssh_rm", "删除文件/目录（默认只演练，需 confirm=true 才真删）",
     {"path": "str", "recursive": "bool", "confirm": "bool"}, t_rm),
    ("ssh_process", "查看进程占用 / 结束进程（list|kill）",
     {"action": "str", "name": "str", "pid": "int", "signal": "str", "lines": "int"}, t_process),
    ("ssh_net", "网络诊断（ping|dns|http|tls|port|conn|route）",
     {"action": "str", "target": "str", "port": "int", "count": "int", "timeout": "int",
      "lines": "int"}, t_net),
    ("ssh_upload", "写入二进制文件（base64 上传，如部署产物/图片）",
     {"path": "str", "content_base64": "str", "mode": "str"}, t_upload),
    ("ssh_download", "读取二进制文件（base64 返回，可限大小）",
     {"path": "str", "max_kb": "int"}, t_download),
    ("ssh_timer", "查看定时任务（systemd timer / crontab）",
     {"action": "str", "name": "str"}, t_timer),
    ("ssh_selfcheck", "服务器一键自检（失败服务/磁盘内存/证书到期/公网端口/备份状态）",
     {}, t_selfcheck),
]
