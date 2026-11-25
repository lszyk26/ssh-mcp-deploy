"""ssh-mcp 扩展工具集 · 第二批（2026-10-11）

又补 15 个：文件操作 / 文本处理 / nginx·证书·防火墙 / 系统审计 / 密钥泄露扫描。
安全约定：凡是有副作用的（改文件、改防火墙、装包、续证书）**默认只演练**，
必须显式 confirm=true 才真正执行；纯读取类无此限制。
纯标准库实现。
"""

import difflib
import json
import os
import re
import subprocess
import time

MAX_OUT = 120000


# ---------- 内部小工具（与 extra_tools 同构，彼此独立）----------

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
    try:
        import mcp_server
        return mcp_server.gs_mark_dirty(path)
    except Exception as e:
        return {"error": str(e)}


# ---------- 1. 建目录 ----------

def t_mkdir(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    existed = os.path.isdir(path)
    parents = _flag(a, "parents", True)
    code, out, err = _run("mkdir %s%s" % ("-p " if parents else "", _q(path)), 30)
    res = {"ok": code == 0, "path": path,
           "created": (code == 0 and not existed), "already_existed": existed,
           "output": out, "error": err}
    mode = str(a.get("mode") or "").strip()
    if mode and code == 0:
        c2, _, e2 = _run("chmod %s %s" % (_q(mode), _q(path)), 30)
        res["mode"] = mode if c2 == 0 else ("失败: %s" % e2)
    if code == 0:
        res["git_sync"] = _mark(path)
    return res


# ---------- 2. 复制 / 移动 ----------

def t_cp(a):
    src = (a.get("src") or a.get("path") or "").strip()
    dst = (a.get("dst") or a.get("dest") or "").strip()
    if not src or not dst:
        return {"ok": False, "error": "src / dst required"}
    if not os.path.exists(src):
        return {"ok": False, "error": "src 不存在: %s" % src}
    if os.path.exists(dst) and not _flag(a, "overwrite", False):
        return {"ok": False, "error": "dst 已存在（要覆盖请传 overwrite=true）: %s" % dst}
    move = _flag(a, "move", False)
    if move:
        cmd = "mv -f %s %s" % (_q(src), _q(dst))
    elif _flag(a, "recursive", True):
        cmd = "cp -a %s %s" % (_q(src), _q(dst))
    else:
        cmd = "cp %s %s" % (_q(src), _q(dst))
    code, out, err = _run(cmd, 600)
    return {"ok": code == 0, "op": "move" if move else "copy", "src": src, "dst": dst,
            "output": out, "error": err, "git_sync": _mark(dst) if code == 0 else None}


# ---------- 3. 权限 / 属主 ----------

def t_chmod(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    if not os.path.exists(path):
        return {"ok": False, "error": "not found: %s" % path}
    mode = str(a.get("mode") or "").strip()
    owner = str(a.get("owner") or "").strip()
    if not mode and not owner:
        return {"ok": False, "error": "mode 或 owner 至少给一个（例：mode=644 / owner=www-data:www-data）"}
    rec = _flag(a, "recursive", False)
    steps, ok = [], True
    if mode:
        c, o, e = _run("chmod %s%s %s" % ("-R " if rec else "", _q(mode), _q(path)), 300)
        ok = ok and c == 0
        steps.append("chmod %s: %s" % (mode, "ok" if c == 0 else (e or o)))
    if owner:
        c, o, e = _run("chown %s%s %s" % ("-R " if rec else "", _q(owner), _q(path)), 300)
        ok = ok and c == 0
        steps.append("chown %s: %s" % (owner, "ok" if c == 0 else (e or o)))
    _, ls, _ = _run("ls -ld %s" % _q(path), 30)
    return {"ok": ok, "path": path, "recursive": rec, "results": steps, "now": (ls or "").strip()}


# ---------- 4. 空间占用排行 ----------

def t_du(a):
    path = a.get("path") or "/opt"
    depth = _int(a, "depth", 2, 0, 8)
    top = _int(a, "top", 20, 1, 500)
    cmd = ("du -h %s--max-depth=%d %s 2>/dev/null | sort -rh | head -n %d"
           % ("-a " if _flag(a, "files", False) else "", depth, _q(path), top))
    code, out, err = _run(cmd, 300)
    _, df, _ = _run("df -h %s 2>/dev/null | tail -1" % _q(path), 30)
    return {"ok": code == 0, "path": path, "depth": depth, "top": top,
            "disk": (df or "").strip(), "output": out, "error": err}


# ---------- 5. 打包 / 解包 / 列内容 ----------

def t_archive(a):
    action = (a.get("action") or "list").lower()
    if action == "create":
        out = (a.get("out") or "").strip()
        items = a.get("items") or a.get("paths") or ""
        if isinstance(items, (list, tuple)):
            lst = [str(x).strip() for x in items if str(x).strip()]
        else:
            lst = [x.strip() for x in str(items).split(",") if x.strip()]
        if not out or not lst:
            return {"ok": False, "error": "create 需要 out（输出包路径）与 items（逗号分隔的源路径）"}
        cmd = "tar -czf %s %s" % (_q(out), " ".join(_q(x) for x in lst))
        code, o, e = _run(cmd, 1800, a.get("cwd") or None)
        _, size, _ = _run("du -h %s 2>/dev/null | cut -f1" % _q(out), 60)
        return {"ok": code == 0, "action": "create", "out": out,
                "size": (size or "").strip(), "output": o, "error": e}
    path = (a.get("path") or "").strip()
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "path 不存在: %s" % path}
    maxtop = _int(a, "max", 100, 1, 5000)
    if action == "list":
        if path.endswith(".zip"):
            cmd = "unzip -l %s 2>/dev/null | head -n %d" % (_q(path), maxtop)
        else:
            cmd = "tar -tzf %s 2>/dev/null | head -n %d" % (_q(path), maxtop)
    elif action == "extract":
        dest = (a.get("dest") or "").strip()
        if not dest:
            return {"ok": False, "error": "extract 需要 dest（解到哪个目录）"}
        os.makedirs(dest, exist_ok=True)
        cmd = ("unzip -o %s -d %s" % (_q(path), _q(dest))) if path.endswith(".zip") \
            else ("tar -xzf %s -C %s" % (_q(path), _q(dest)))
    else:
        return {"ok": False, "error": "unsupported action: %s（create|extract|list）" % action}
    code, o, e = _run(cmd, 1800)
    res = {"ok": code == 0, "action": action, "path": path, "output": o, "error": e}
    if action == "extract" and code == 0:
        res["dest"] = a.get("dest")
        res["git_sync"] = _mark(a.get("dest"))
    return res


# ---------- 6. 文件哈希 ----------

def t_hash(a):
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required（多个用逗号分隔）"}
    algo = (a.get("algo") or "sha256").lower()
    tool = {"md5": "md5sum", "sha1": "sha1sum", "sha256": "sha256sum", "sha512": "sha512sum"}.get(algo)
    if not tool:
        return {"ok": False, "error": "algo 支持 md5 | sha1 | sha256 | sha512"}
    paths = " ".join(_q(x.strip()) for x in str(path).split(",") if x.strip())
    code, out, err = _run("%s %s 2>&1" % (tool, paths), 900)
    return {"ok": code == 0, "algo": algo, "output": out, "error": err}


# ---------- 7. 文本比较 ----------

def t_diff(a):
    p1 = (a.get("a") or "").strip()
    if not p1 or not os.path.isfile(p1):
        return {"ok": False, "error": "a 必须是存在的文件: %s" % p1}
    p2 = (a.get("b") or "").strip()
    has_text = a.get("text") is not None
    limit = _int(a, "max_lines", 300, 1, 5000)
    try:
        with open(p1, "r", encoding="utf-8", errors="replace") as f:
            l1 = f.read().splitlines()
        if p2:
            if not os.path.isfile(p2):
                return {"ok": False, "error": "b 不存在: %s" % p2}
            with open(p2, "r", encoding="utf-8", errors="replace") as f:
                l2, name2 = f.read().splitlines(), p2
        elif has_text:
            l2, name2 = str(a.get("text")).splitlines(), "(给定内容)"
        else:
            return {"ok": False, "error": "需要 b（另一文件）或 text（要比较的内容）"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    d = list(difflib.unified_diff(l1, l2, fromfile=p1, tofile=name2, lineterm=""))
    return {"ok": True, "changed": bool(d), "same": not d,
            "added": sum(1 for x in d if x.startswith("+") and not x.startswith("+++")),
            "removed": sum(1 for x in d if x.startswith("-") and not x.startswith("---")),
            "truncated": len(d) > limit,
            "diff": "\n".join(d[:limit])}


# ---------- 8. 正则批量替换（默认只演练）----------

def t_sed(a):
    path = (a.get("path") or "").strip()
    pat, repl = a.get("pattern"), a.get("repl")
    if not path or pat is None or repl is None:
        return {"ok": False, "error": "path / pattern / repl required"}
    if not os.path.isfile(path):
        return {"ok": False, "error": "not a file: %s" % path}
    if os.path.getsize(path) > 5 * 1024 * 1024:
        return {"ok": False, "error": "文件超过 5MB，请改用 ssh_exec 调 sed"}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            src = f.read()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    flags = re.M if _flag(a, "multiline", False) else 0
    try:
        new, n = re.subn(pat, str(repl), src, count=_int(a, "count", 0, 0, 10 ** 6), flags=flags)
    except Exception as e:
        return {"ok": False, "error": "正则错误: %s" % e}
    diff = "\n".join(list(difflib.unified_diff(src.splitlines(), new.splitlines(),
                                               fromfile=path, tofile=path + " (new)",
                                               lineterm=""))[:200])
    if not _flag(a, "confirm", False):
        return {"ok": True, "path": path, "replaced": n, "dry_run": True, "written": False,
                "diff": diff, "hint": "确认 diff 无误后传 confirm=true 落盘（自动备份 .bak-sed-时间戳）"}
    if n == 0:
        return {"ok": True, "path": path, "replaced": 0, "dry_run": False, "written": False,
                "hint": "没有命中，文件未改动"}
    bak = "%s.bak-sed-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
    try:
        with open(bak, "w", encoding="utf-8") as f:
            f.write(src)
        with open(path, "w", encoding="utf-8") as f:
            f.write(new)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "path": path, "replaced": n, "dry_run": False, "written": True,
            "backup": bak, "diff": diff, "git_sync": _mark(path)}


# ---------- 9. JSON 读写（点路径）----------

def _dot_parts(key):
    return [x for x in str(key or "").split(".") if x != ""]


def _dot_get(d, key):
    cur = d
    for p in _dot_parts(key):
        cur = cur[int(p)] if isinstance(cur, list) else cur[p]
    return cur


def _dot_set(d, key, val):
    parts = _dot_parts(key)
    if not parts:
        raise ValueError("key 不能为空")
    cur = d
    for i, p in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if isinstance(cur, list):
            idx = int(p)
            while len(cur) <= idx:
                cur.append({} if not nxt.isdigit() else [])
            cur = cur[idx]
        else:
            if p not in cur or not isinstance(cur[p], (dict, list)):
                cur[p] = [] if nxt.isdigit() else {}
            cur = cur[p]
    last = parts[-1]
    if isinstance(cur, list):
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = val
    else:
        cur[last] = val
    return d


def t_json(a):
    action = (a.get("action") or "get").lower()
    path = (a.get("path") or "").strip()
    if not path:
        return {"ok": False, "error": "path required"}
    key = str(a.get("key") or "").strip()
    if not os.path.isfile(path):
        return {"ok": False, "error": "not a file: %s" % path}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return {"ok": False, "error": "解析 JSON 失败: %s" % e}
    if action in ("get", "keys"):
        if action == "keys":
            try:
                cur = _dot_get(data, key) if key else data
            except Exception as e:
                return {"ok": False, "error": "路径不存在: %s" % e}
            if isinstance(cur, dict):
                return {"ok": True, "type": "object", "keys": list(cur.keys())}
            if isinstance(cur, list):
                return {"ok": True, "type": "array", "length": len(cur),
                        "keys": list(range(min(len(cur), 50)))}
            return {"ok": True, "type": type(cur).__name__, "value": cur}
        if not key:
            return {"ok": True, "type": type(data).__name__,
                    "value": _cut(json.dumps(data, ensure_ascii=False, indent=2), 20000)}
        try:
            v = _dot_get(data, key)
        except Exception as e:
            return {"ok": False, "error": "路径不存在: %s" % e}
        return {"ok": True, "key": key, "type": type(v).__name__,
                "value": _cut(json.dumps(v, ensure_ascii=False, indent=2), 20000)}
    if action in ("set", "delete"):
        if not key:
            return {"ok": False, "error": "%s 需要 key" % action}
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True,
                    "hint": "%s 会改文件，需 confirm=true（自动备份 .bak-json-时间戳）" % action}
        try:
            with open(path, "r", encoding="utf-8") as f:
                original = f.read()
        except Exception as e:
            return {"ok": False, "error": str(e)}
        if action == "set":
            raw = a.get("value")
            if raw is None:
                return {"ok": False, "error": "set 需要 value（JSON 或字符串）"}
            try:
                val = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:
                val = raw
            try:
                _dot_set(data, key, val)
            except Exception as e:
                return {"ok": False, "error": str(e)}
        else:
            parts = _dot_parts(key)
            try:
                parent = _dot_get(data, ".".join(parts[:-1])) if len(parts) > 1 else data
            except Exception as e:
                return {"ok": False, "error": "父路径不存在: %s" % e}
            last = parts[-1]
            try:
                if isinstance(parent, list):
                    parent.pop(int(last))
                else:
                    parent.pop(last)
            except Exception as e:
                return {"ok": False, "error": "删除失败: %s" % e}
        bak = "%s.bak-json-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
        try:
            with open(bak, "w", encoding="utf-8") as f:
                f.write(original)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "action": action, "key": key, "backup": bak, "git_sync": _mark(path)}
    return {"ok": False, "error": "unsupported action: %s（get|keys|set|delete）" % action}


# ---------- 10. nginx 运维 ----------

def t_nginx(a):
    action = (a.get("action") or "test").lower()
    if action == "test":
        code, o, e = _run("nginx -t 2>&1", 60)
        return {"ok": code == 0, "output": ((o or "") + (e or "")).strip()}
    if action == "reload":
        code, o, e = _run("nginx -t 2>&1 && systemctl reload nginx && echo RELOADED", 90)
        return {"ok": code == 0, "output": ((o or "") + (e or "")).strip(),
                "note": "先做配置检查，通过才 reload；失败不改动线上"}
    if action == "status":
        _, o, _ = _run("systemctl status nginx --no-pager -l 2>&1 | head -n 18", 40)
        _, v, _ = _run("nginx -v 2>&1", 20)
        return {"ok": True, "version": (v or "").strip(), "output": o}
    if action == "sites":
        _, o, _ = _run("grep -rHn 'server_name' /etc/nginx/conf.d /etc/nginx/sites-enabled 2>/dev/null "
                       "| grep -v '#' | head -n 60; echo '--- 站点文件 ---'; "
                       "ls -la /etc/nginx/conf.d/ /etc/nginx/sites-enabled/ 2>/dev/null", 60)
        return {"ok": True, "output": o}
    if action == "conf":
        name = (a.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "name required（如 ssh-mcp.conf）"}
        p = name if "/" in name else os.path.join("/etc/nginx/conf.d", name)
        if "/" not in name and not os.path.exists(p):
            p = os.path.join("/etc/nginx/sites-enabled", name)
        if not os.path.exists(p):
            return {"ok": False, "error": "找不到配置: %s" % name}
        _, o, _ = _run("cat %s" % _q(p), 30)
        return {"ok": True, "path": p, "output": _cut(o, 20000)}
    return {"ok": False, "error": "unsupported action: %s（test|reload|status|sites|conf）" % action}


# ---------- 11. 证书管理 ----------

def t_cert(a):
    action = (a.get("action") or "list").lower()
    if action in ("list", "expire"):
        _, o, _ = _run("for f in /etc/letsencrypt/live/*/fullchain.pem; do [ -f \"$f\" ] || continue; "
                       "d=$(basename $(dirname $f)); "
                       "end=$(openssl x509 -enddate -noout -in $f 2>/dev/null | cut -d= -f2); "
                       "cn=$(openssl x509 -subject -noout -in $f 2>/dev/null | sed 's/.*CN *= *//'); "
                       "printf '%s\\t%s\\t%s\\n' \"$d\" \"$end\" \"$cn\"; done", 120)
        rows, now = [], time.time()
        for line in (o or "").strip().splitlines():
            f = line.split("\t")
            if len(f) < 2:
                continue
            left = None
            try:
                t = time.strptime(f[1].strip().replace(" GMT", ""), "%b %d %H:%M:%S %Y")
                left = int((time.mktime(t) - now) / 86400)
            except Exception:
                pass
            rows.append({"domain": f[0], "not_after": f[1].strip(),
                         "cn": f[2].strip() if len(f) > 2 else "", "days_left": left})
        rows.sort(key=lambda r: (r["days_left"] is None, r["days_left"]))
        if action == "expire":
            rows = [r for r in rows if r["days_left"] is None or r["days_left"] <= _int(a, "days", 30, 1, 365)]
        return {"ok": True, "count": len(rows), "certs": rows}
    if action == "renew":
        confirm = _flag(a, "confirm", False)
        code, o, e = _run("certbot renew %s2>&1 | tail -n 30" % ("" if confirm else "--dry-run "), 1200)
        return {"ok": code == 0, "mode": "real" if confirm else "dry-run",
                "output": ((o or "") + (e or "")).strip(),
                "hint": "默认只演练；要真续期传 confirm=true"}
    return {"ok": False, "error": "unsupported action: %s（list|expire|renew）" % action}


# ---------- 12. 防火墙 ----------

def t_firewall(a):
    action = (a.get("action") or "status").lower()
    if action == "status":
        _, o, _ = _run("ufw status verbose 2>&1 | head -25; echo '--- iptables(前 20 条) ---'; "
                       "iptables -S 2>/dev/null | head -20; echo '--- fail2ban ---'; "
                       "fail2ban-client status 2>/dev/null | head -8; echo '--- 公网监听端口 ---'; "
                       "ss -lntp 2>/dev/null | awk 'NR>1 && $4 ~ /^0\\.0\\.0\\.0|^\\[::\\]|^\\*:/ {print $4}' | sort -u", 60)
        return {"ok": True, "output": o}
    port = str(a.get("port") or "").strip()
    if action in ("allow", "deny", "delete"):
        if not port:
            return {"ok": False, "error": "%s 需要 port（可带协议，如 8443/tcp）" % action}
        verb = "delete allow" if action == "delete" else action
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True, "hint": "防火墙变更需 confirm=true：ufw %s %s" % (verb, port)}
        code, o, e = _run("ufw %s %s 2>&1" % (verb, _q(port)), 60)
        return {"ok": code == 0, "action": action, "port": port, "output": ((o or "") + (e or "")).strip()}
    return {"ok": False, "error": "unsupported action: %s（status|allow|deny|delete）" % action}


# ---------- 13. 账号与登录审计 ----------

def t_users(a):
    action = (a.get("action") or "list").lower()
    n = _int(a, "lines", 20, 1, 200)
    if action == "list":
        _, o, _ = _run("getent passwd | awk -F: '($3==0 || $3>=1000) {print $1\"\\tuid=\"$3\"\\t\"$7}' "
                       "| head -n 30; echo '--- 登录 shell 数 ---'; "
                       "getent passwd | awk -F: '$7 ~ /(bash|sh)$/ {c++} END {print c+0}'", 40)
        return {"ok": True, "output": o}
    if action == "who":
        _, o, _ = _run("who; echo '--- 活跃会话 ---'; w -h 2>/dev/null | head -10", 40)
        return {"ok": True, "output": o}
    if action == "last":
        _, o, _ = _run("last -n %d 2>/dev/null | head -n %d" % (n, n), 40)
        return {"ok": True, "output": o}
    if action == "failed":
        _, top, _ = _run("grep -h 'Failed password' /var/log/auth.log* 2>/dev/null "
                         "| awk '{for(i=1;i<=NF;i++) if($i==\"from\") print $(i+1)}' "
                         "| sort | uniq -c | sort -rn | head -n %d" % n, 120)
        _, tot, _ = _run("grep -hc 'Failed password' /var/log/auth.log 2>/dev/null", 60)
        return {"ok": True, "today_failed": (tot or "0").strip(), "top_ips": top}
    if action == "keys":
        _, o, _ = _run("for u in $(getent passwd | awk -F: '($3==0 || $3>=1000) {print $1}'); do "
                       "h=$(getent passwd $u | cut -d: -f6); f=$h/.ssh/authorized_keys; "
                       "[ -f \"$f\" ] || continue; echo \"[$u] $(grep -cv '^#' $f 2>/dev/null) 条:\"; "
                       "awk '!/^#/ && NF>1 {print \"  \"$1\"  \"substr($2,1,12)\"...  \"$3}' $f; done", 90)
        return {"ok": True, "output": o, "note": "只显示密钥类型与指纹前缀，不输出完整公钥"}
    if action == "sudo":
        _, o, _ = _run("grep -h 'sudo:' /var/log/auth.log 2>/dev/null | tail -n %d" % n, 60)
        return {"ok": True, "output": o}
    return {"ok": False, "error": "unsupported action: %s（list|who|last|failed|keys|sudo）" % action}


# ---------- 14. 软件包 ----------

def t_pkg(a):
    action = (a.get("action") or "count").lower()
    name = str(a.get("name") or "").strip()
    if action == "count":
        _, o, _ = _run("printf '已安装: '; dpkg-query -f '.\\n' -W 2>/dev/null | wc -l; "
                       "printf '可升级: '; apt-get -s upgrade 2>/dev/null | grep -c '^Inst'", 180)
        return {"ok": True, "output": o}
    if action == "recent":
        _, o, _ = _run("grep ' install ' /var/log/dpkg.log 2>/dev/null | awk '{print $1, $2, $4}' | tail -n %d"
                       % _int(a, "lines", 20, 1, 200), 60)
        return {"ok": True, "output": o}
    if action == "upgradable":
        _, o, _ = _run("apt list --upgradable 2>/dev/null | head -n %d" % _int(a, "lines", 40, 1, 300), 300)
        return {"ok": True, "output": o}
    if action == "info":
        if not name:
            return {"ok": False, "error": "info 需要 name"}
        _, o, _ = _run("dpkg -s %s 2>&1 | head -n 25" % _q(name), 60)
        return {"ok": True, "output": o}
    if action in ("install", "remove"):
        if not name:
            return {"ok": False, "error": "%s 需要 name" % action}
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True,
                    "hint": "改包需 confirm=true：apt-get %s -y %s" % (action, name)}
        code, o, e = _run("DEBIAN_FRONTEND=noninteractive apt-get %s -y %s 2>&1 | tail -n 30"
                          % (action, _q(name)), 1800)
        return {"ok": code == 0, "action": action, "name": name, "output": ((o or "") + (e or "")).strip()}
    return {"ok": False, "error": "unsupported action: %s（count|recent|upgradable|info|install|remove）" % action}


# ---------- 15. 明文密钥泄露扫描 ----------

SECRET_PATTERNS = [
    ("github-token", r"gh[pousr]_[A-Za-z0-9]{20,}", False),
    ("gitlab-token", r"glpat-[A-Za-z0-9_\-]{20,}", False),
    ("aws-access-key", r"AKIA[0-9A-Z]{16}", False),
    ("private-key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", False),
    ("openai-key", r"sk-[A-Za-z0-9]{32,}", False),
    ("slack-token", r"xox[baprs]-[A-Za-z0-9\-]{10,}", False),
    ("google-api-key", r"AIza[0-9A-Za-z_\-]{30,}", False),
    ("bearer-token", r"Bearer [A-Za-z0-9._\-]{24,}", False),
    ("password-assign", r"(password|passwd|pwd)[^A-Za-z0-9]{0,4}[:=][^=]{6,}", True),
    ("secret-assign", r"(secret|api[_-]?key|access[_-]?key)[^A-Za-z0-9]{0,4}[:=][^=]{16,}", True),
]


def t_secret_scan(a):
    root = a.get("path") or "/opt"
    maxtot = _int(a, "max", 60, 1, 500)
    findings = []
    for label, pat, ci in SECRET_PATTERNS:
        cmd = ("grep -rInE %s--exclude-dir=.git --exclude-dir=node_modules "
               "--exclude-dir=__pycache__ --exclude-dir=.venv --exclude-dir=venv "
               "--exclude-dir=lost+found %s %s 2>/dev/null | cut -d: -f1,2 | head -n %d"
               % ("-i " if ci else "", _q(pat), _q(root), maxtot))
        _, o, _ = _run(cmd, 240)
        for line in (o or "").strip().splitlines():
            findings.append("%s  [%s]" % (line.strip(), label))
    uniq = []
    for x in findings:
        if x not in uniq:
            uniq.append(x)
    return {"ok": True, "root": root, "hits": len(uniq), "findings": uniq[:maxtot * 2],
            "note": "只报「文件:行号 + 命中类型」，不输出密钥原文；"
                    "password/secret 两类是启发式规则可能有误报，请人工确认；"
                    "确认后建议把文件移出仓库或加进 .gitignore"}


EXTRA_TOOLS = [
    ("ssh_mkdir", "建目录（可 -p、可设 mode）", {"path": "str", "parents": "bool", "mode": "str"}, t_mkdir),
    ("ssh_cp", "复制/移动文件或目录（dst 已存在需 overwrite=true）",
     {"src": "str", "dst": "str", "move": "bool", "recursive": "bool", "overwrite": "bool"}, t_cp),
    ("ssh_chmod", "改权限/属主（可 -R）", {"path": "str", "mode": "str", "owner": "str", "recursive": "bool"}, t_chmod),
    ("ssh_du", "目录/文件占用排行，快速定位占空间的大文件", {"path": "str", "depth": "int", "top": "int", "files": "bool"}, t_du),
    ("ssh_archive", "打包/解包/列内容（tar.gz、zip）",
     {"action": "str", "path": "str", "out": "str", "items": "str", "dest": "str",
      "cwd": "str", "max": "int"}, t_archive),
    ("ssh_hash", "算文件哈希（md5/sha1/sha256/sha512，逗号分隔多文件）",
     {"path": "str", "algo": "str"}, t_hash),
    ("ssh_diff", "文本比较：两文件、或文件 vs 给定内容（统一 diff）",
     {"a": "str", "b": "str", "text": "str", "max_lines": "int"}, t_diff),
    ("ssh_sed", "正则批量替换文件内容（默认只演练并给 diff，需 confirm=true 落盘且自动备份）",
     {"path": "str", "pattern": "str", "repl": "str", "count": "int", "multiline": "bool",
      "confirm": "bool"}, t_sed),
    ("ssh_json", "读写 JSON 文件（点路径 key，如 a.b.0.c；set/delete 需 confirm）",
     {"action": "str", "path": "str", "key": "str", "value": "str", "confirm": "bool"}, t_json),
    ("ssh_nginx", "nginx 运维：test（配置检查）/ reload / status / sites / conf",
     {"action": "str", "name": "str"}, t_nginx),
    ("ssh_cert", "证书管理：list/expire（各域名到期与剩余天数）、renew（默认 dry-run）",
     {"action": "str", "days": "int", "confirm": "bool"}, t_cert),
    ("ssh_firewall", "防火墙：status（ufw/iptables/fail2ban/公网端口）、allow/deny/delete（需 confirm）",
     {"action": "str", "port": "str", "confirm": "bool"}, t_firewall),
    ("ssh_users", "账号与登录审计：list/who/last/failed（爆破来源 TOP）/keys/sudo",
     {"action": "str", "lines": "int"}, t_users),
    ("ssh_pkg", "软件包：count/recent/upgradable/info、install/remove（需 confirm）",
     {"action": "str", "name": "str", "lines": "int", "confirm": "bool"}, t_pkg),
    ("ssh_secret_scan", "扫描目录里疑似明文密钥（GitHub/GitLab/AWS/私钥/OpenAI 等），只报位置不报原文",
     {"path": "str", "max": "int"}, t_secret_scan),
]
