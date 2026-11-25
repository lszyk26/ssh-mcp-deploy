"""ssh-mcp 扩展工具集 · 第三批（2026-10-11）

补 3 个此前完全缺失的能力：
  - ssh_sqlite        SQLite 数据库：info/integrity/tables/schema/query/exec/backup
  - ssh_cron          crontab 读写：list/add/remove（此前只能读）
  - ssh_backup_verify 加密备份校验：list/verify（能否解密 + 包内清单）

安全约定：有副作用的（写库、改 crontab）默认只演练，需 confirm=true；
exec 前自动做一致性备份。纯读取类无此限制。
纯标准库实现。
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
import urllib.error

MAX_OUT = 120000
SECRETS_KEY = "/opt/ssh-mcp/.secrets_key"
GH_TOKEN_FILE = "/opt/gh-mcp/gh_token"
BACKUP_REPO = "lszyk26/server-secrets-backup"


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


_READ_ONLY_FIRST = ("select", "with", "pragma", "explain", "values")
_TS = lambda: time.strftime("%Y%m%d%H%M%S")


# ---------- ssh_sqlite ----------

def _sqlite(path, sql, readonly=True, timeout=60, json_mode=False):
    """执行一条 sqlite 语句。readonly 时用 -readonly；若因 WAL 等失败则回退（只读语句仍安全）。"""
    opts = "-readonly " if readonly else ""
    jm = "-json " if json_mode else ""
    cmd = "sqlite3 %s%s%s %s" % (opts, jm, _q(path), _q(sql))
    code, out, err = _run(cmd, timeout)
    if code != 0 and readonly and err and ("readonly" in err.lower() or "unable to open" in err.lower()):
        cmd2 = "sqlite3 %s%s %s" % (jm, _q(path), _q(sql))
        code, out, err = _run(cmd2, timeout)
    return code, out, err


def t_sqlite(a):
    path = (a.get("path") or "").strip()
    action = (a.get("action") or "info").strip().lower()
    if not path:
        return {"ok": False, "error": "需要 path，如 /opt/zsapi/data/zsapi.sqlite"}
    if not os.path.exists(path):
        return {"ok": False, "error": "文件不存在: %s" % path}

    if action == "info":
        code, out, err = _sqlite(path, "PRAGMA page_count;", json_mode=False)
        code2, out2, _ = _sqlite(path, "PRAGMA page_size;")
        code3, out3, _ = _sqlite(path, "PRAGMA journal_mode;")
        code4, out4, _ = _sqlite(path, "PRAGMA user_version;")
        try:
            pages = int((out or "0").strip().splitlines()[0])
            psize = int((out2 or "0").strip().splitlines()[0])
            est = pages * psize
        except Exception:
            est = 0
        return {"ok": True, "path": path, "size_bytes": os.path.getsize(path),
                "page_count": (out or "").strip(), "page_size": (out2 or "").strip(),
                "estimated_db_bytes": est, "journal_mode": (out3 or "").strip(),
                "user_version": (out4 or "").strip(),
                "wal_present": os.path.exists(path + "-wal"),
                "shm_present": os.path.exists(path + "-shm")}

    if action == "integrity":
        code, out, err = _sqlite(path, "PRAGMA integrity_check;", timeout=300)
        ok = code == 0 and (out or "").strip().lower().startswith("ok")
        return {"ok": ok, "path": path, "result": (out or err or "").strip()}

    if action in ("tables", "list"):
        code, out, err = _sqlite(
            path, "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;", json_mode=True)
        if code != 0:
            return {"ok": False, "error": err or out}
        try:
            names = [x.get("name") for x in json.loads(out or "[]")]
        except Exception:
            names = [x for x in (out or "").splitlines() if x.strip()]
        if _flag(a, "with_counts", False) and names:
            rows = []
            for n in names[:100]:
                c, o, _ = _sqlite(path, 'SELECT count(*) AS c FROM "%s";' % n.replace('"', '""'))
                rows.append({"table": n, "rows": (o or "").strip()})
            return {"ok": True, "path": path, "count": len(names), "tables": rows}
        return {"ok": True, "path": path, "count": len(names), "tables": names}

    if action == "schema":
        table = (a.get("table") or "").strip()
        sql = (".schema %s" % table) if table else ".schema"
        code, out, err = _sqlite(path, sql)
        return {"ok": code == 0, "path": path, "table": table or "*", "schema": out or err}

    if action == "query":
        sql = (a.get("sql") or "").strip().rstrip(";")
        if not sql:
            return {"ok": False, "error": "需要 sql（只读查询）"}
        first = re.split(r"[\s(]+", sql.lstrip(), 1)[0].lower()
        if first not in _READ_ONLY_FIRST:
            return {"ok": False, "error": "query 只允许只读语句（SELECT/WITH/PRAGMA/EXPLAIN）；写操作请用 action=exec 并传 confirm=true"}
        for bad in ("insert ", "update ", "delete ", "drop ", "alter ", "create ", "replace ", "attach ", "vacuum"):
            if bad in sql.lower():
                return {"ok": False, "error": "query 检测到写关键字（%s）；写操作请用 action=exec" % bad.strip()}
        limit = _int(a, "limit", 200, 1, 5000)
        run_sql = sql
        if first in ("select", "with", "values"):
            run_sql = "SELECT * FROM ( %s ) LIMIT %d;" % (sql, limit)
        code, out, err = _sqlite(path, run_sql, json_mode=True, timeout=120)
        if code != 0:
            return {"ok": False, "error": err or out, "sql": sql}
        rows = None
        try:
            rows = json.loads(out or "[]")
        except Exception:
            pass
        if rows is not None:
            return {"ok": True, "path": path, "limit": limit, "returned": len(rows),
                    "rows": rows[:limit]}
        return {"ok": True, "path": path, "output": out}

    if action == "exec":
        sql = (a.get("sql") or "").strip()
        if not sql:
            return {"ok": False, "error": "需要 sql（写语句）"}
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True, "sql": sql,
                    "hint": "写库需 confirm=true；执行前会自动做一次 .backup 一致性备份"}
        bak = "%s.bak-sqlite-%s" % (path, _TS())
        bc, _, be = _run("sqlite3 %s %s" % (_q(path), _q(".backup '%s'" % bak)), 300)
        code, out, err = _run("sqlite3 %s %s" % (_q(path), _q(sql)), 300)
        return {"ok": code == 0, "path": path, "backup": bak, "backup_ok": bc == 0,
                "exec_output": out or err}

    if action == "backup":
        out = (a.get("out") or "").strip() or "%s.bak-sqlite-%s" % (path, _TS())
        code, o, err = _run("sqlite3 %s %s" % (_q(path), _q(".backup '%s'" % out)), 600)
        size = os.path.getsize(out) if os.path.exists(out) else 0
        return {"ok": code == 0 and size > 0, "path": path, "out": out,
                "size_bytes": size, "output": (o or err)}

    return {"ok": False, "error": "不支持的 action：%s" % action,
            "actions": ["info", "integrity", "tables", "schema", "query", "exec", "backup"]}


# ---------- ssh_cron ----------

CRON_BAK_DIR = "/var/backups/ssh-mcp-cron"


def _crontab_lines(user):
    """返回 (lines列表, 原始文本)。user 为空=当前(root) crontab。"""
    cmd = "crontab -l" + (" -u %s" % _q(user) if user else "")
    code, out, err = _run(cmd + " 2>/dev/null")
    text = out or ""
    lines = [x for x in text.splitlines()]
    return lines, text, (code == 0 or "no crontab" in (err or "").lower())


def _apply_crontab(user, text):
    cmd = "crontab" + (" -u %s" % _q(user) if user else "") + " -"
    try:
        p = subprocess.run(cmd, shell=True, input=text.encode("utf-8"),
                           capture_output=True, timeout=30)
        return p.returncode == 0, (p.stderr.decode("utf-8", "replace") or "").strip()
    except Exception as e:
        return False, str(e)


def t_cron(a):
    action = (a.get("action") or "list").strip().lower()
    user = (a.get("user") or "").strip()

    if action == "list":
        code, out, err = _run("crontab -l 2>&1 | head -80")
        code2, out2, _ = _run("ls -1 /etc/cron.d 2>/dev/null")
        code3, out3, _ = _run("grep -vE '^\\s*(#|$)' /etc/crontab 2>/dev/null | head -30")
        return {"ok": True, "user_crontab": (out or "").strip(),
                "cron_d": (out2 or "").strip(), "system_crontab": (out3 or "").strip()}

    if action == "add":
        schedule = (a.get("schedule") or "").strip()
        command = (a.get("command") or "").strip()
        if not schedule or not command:
            return {"ok": False, "error": "需要 schedule（如 '*/5 * * * *'）与 command"}
        line = "%s %s" % (schedule, command)
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True, "would_add": line, "user": user or "root",
                    "hint": "需 confirm=true；会先备份当前 crontab"}
        lines, text, _ = _crontab_lines(user)
        if any(l.strip() == line for l in lines):
            return {"ok": True, "already_present": True, "line": line}
        os.makedirs(CRON_BAK_DIR, exist_ok=True)
        bak = os.path.join(CRON_BAK_DIR, "crontab-%s-%s.txt" % (user or "root", _TS()))
        open(bak, "w", encoding="utf-8").write(text)
        newtext = (text.rstrip("\n") + "\n" + line + "\n") if text.strip() else (line + "\n")
        ok, e = _apply_crontab(user, newtext)
        return {"ok": ok, "added": line, "user": user or "root", "backup": bak, "error": e or None}

    if action == "remove":
        match = (a.get("match") or "").strip()
        if not match:
            return {"ok": False, "error": "需要 match（要删除的行里包含的子串）"}
        lines, text, _ = _crontab_lines(user)
        hit = [l for l in lines if match in l and not l.strip().startswith("#")]
        if not _flag(a, "confirm", False):
            return {"ok": False, "dry_run": True, "matched": hit, "user": user or "root",
                    "hint": "需 confirm=true；会先备份当前 crontab"}
        if not hit:
            return {"ok": True, "removed": 0, "note": "没有匹配的行"}
        os.makedirs(CRON_BAK_DIR, exist_ok=True)
        bak = os.path.join(CRON_BAK_DIR, "crontab-%s-%s.txt" % (user or "root", _TS()))
        open(bak, "w", encoding="utf-8").write(text)
        kept = [l for l in lines if not (match in l and not l.strip().startswith("#"))]
        ok, e = _apply_crontab(user, "\n".join(kept).rstrip("\n") + "\n")
        return {"ok": ok, "removed": len(hit), "removed_lines": hit,
                "user": user or "root", "backup": bak, "error": e or None}

    return {"ok": False, "error": "不支持的 action：%s" % action, "actions": ["list", "add", "remove"]}


# ---------- ssh_backup_verify ----------

def _gh_token():
    try:
        return open(GH_TOKEN_FILE, encoding="utf-8").read().strip()
    except Exception:
        return ""


def _gh_get(url, token, timeout=60):
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "ssh-mcp-backup-verify")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def t_backup_verify(a):
    action = (a.get("action") or "list").strip().lower()
    repo = (a.get("repo") or BACKUP_REPO).strip()
    token = _gh_token()
    if not token:
        return {"ok": False, "error": "缺少 GitHub token（%s）" % GH_TOKEN_FILE}

    if action == "list":
        try:
            data = json.loads(_gh_get("https://api.github.com/repos/%s/contents/vault" % repo, token))
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": "HTTP %s：%s" % (e.code, e.reason)}
        except Exception as e:
            return {"ok": False, "error": str(e)}
        items = [{"name": x.get("name"), "size": x.get("size")} for x in data if x.get("type") == "file"]
        items.sort(key=lambda x: x["name"] or "")
        return {"ok": True, "repo": repo, "count": len(items),
                "latest": items[-1]["name"] if items else None, "vault": items}

    if action == "verify":
        fname = (a.get("file") or "").strip()
        if not fname:
            # 取最新
            try:
                data = json.loads(_gh_get("https://api.github.com/repos/%s/contents/vault" % repo, token))
            except Exception as e:
                return {"ok": False, "error": str(e)}
            names = sorted(x.get("name") for x in data if x.get("type") == "file")
            if not names:
                return {"ok": False, "error": "vault/ 下没有加密包"}
            fname = names[-1]
        keyfile = (a.get("key_file") or SECRETS_KEY).strip()
        if not os.path.exists(keyfile):
            return {"ok": False, "error": "找不到解密口令文件：%s" % keyfile}
        key = open(keyfile, encoding="utf-8").read().strip()
        tmp = tempfile.mkdtemp(prefix="bkv-")
        enc = os.path.join(tmp, fname)
        try:
            try:
                blob = _gh_get("https://raw.githubusercontent.com/%s/main/vault/%s" % (repo, fname), token)
            except urllib.error.HTTPError as e:
                return {"ok": False, "error": "下载失败 HTTP %s" % e.code}
            open(enc, "wb").write(blob)
            dec = os.path.join(tmp, "srv.tar.gz")
            code, out, err = _run(
                "openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in %s -out %s -pass pass:%s"
                % (_q(enc), _q(dec), _q(key)), 300)
            if code != 0 or not os.path.exists(dec) or os.path.getsize(dec) == 0:
                return {"ok": False, "file": fname, "decrypt_ok": False,
                        "error": (err or "解密失败（口令不对？包损坏？）")[:500]}
            tc, tlist, terr = _run("tar -tzf %s | head -300" % _q(dec), 120)
            entries = [x for x in (tlist or "").splitlines() if x.strip()]
            maxn = _int(a, "max", 200, 1, 500)
            return {"ok": True, "file": fname, "enc_size": len(blob), "decrypt_ok": True,
                    "inner_size": os.path.getsize(dec), "entries": len(entries),
                    "listing": entries[:maxn]}
        finally:
            for root, _, files in os.walk(tmp):
                for fn in files:
                    try:
                        os.unlink(os.path.join(root, fn))
                    except Exception:
                        pass
            shutil.rmtree(tmp, ignore_errors=True)

    return {"ok": False, "error": "不支持的 action：%s" % action, "actions": ["list", "verify"]}


EXTRA_TOOLS = [
    ("ssh_sqlite", "SQLite 数据库操作：info（大小/页数/模式）、integrity（完整性检查）、tables（表清单，可带行数）、"
                   "schema（表结构）、query（只读查询，限行数）、exec（写操作，需 confirm，自动备份）、backup（一致性快照）",
     {"action": "str", "path": "str", "sql": "str", "table": "str", "out": "str",
      "limit": "int", "with_counts": "bool", "confirm": "bool"}, t_sqlite),
    ("ssh_cron", "crontab 读写：list（当前 crontab + /etc/cron.d + /etc/crontab）、"
                 "add（追加一条，需 confirm，自动备份）、remove（按子串删行，需 confirm，自动备份）",
     {"action": "str", "schedule": "str", "command": "str", "match": "str",
      "user": "str", "confirm": "bool"}, t_cron),
    ("ssh_backup_verify", "加密备份校验：list（列出备份仓 vault/ 里的加密包）、"
                          "verify（拉最新或指定包 → 用 .secrets_key 试解密 → 返回包内文件清单，不落地）",
     {"action": "str", "file": "str", "repo": "str", "key_file": "str", "max": "int"}, t_backup_verify),
]
