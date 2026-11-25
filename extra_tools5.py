"""ssh-mcp 扩展工具集 · 第五批（2026-10-11）

补齐「配置态」编辑与 systemd unit 管理：
  - ssh_yaml    YAML 读写：get/set/delete/dump/validate
  - ssh_env     .env 读写：list/get/set/unset（保留注释与顺序）
  - ssh_ini     INI 读写：sections/options/get/set/delete/dump（行内编辑，保留注释）
  - ssh_unit    systemd unit 管理：list/cat/show/create/dropin/remove/enable/disable/mask/unmask/daemon-reload

安全约定：写操作默认只演练，需 confirm=true；写入前自动留 .bak-<tag>-<ts> 快照。
纯标准库 + PyYAML（服务器已装 6.0.1）。
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import time

MAX_OUT = 120000
UNIT_DIR = "/etc/systemd/system"

try:
    import yaml
except Exception:
    yaml = None


def _cut(s, n=MAX_OUT):
    s = s or ""
    return s if len(s) <= n else s[:n] + "\n...[truncated %d bytes]" % (len(s) - n)


def _q(s):
    return shlex.quote("" if s is None else str(s))


def _run(cmd, timeout=120, cwd=None):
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
    return str(v).strip().lower() in ("1", "true", "yes", "on", "y", "t")


def _str(a, key, default=""):
    v = a.get(key, default)
    return default if v is None else str(v).strip()


def _raw(a, key, default=""):
    v = a.get(key, default)
    return default if v is None else str(v)


def _ts():
    return time.strftime("%Y%m%d%H%M%S")


def _backup(path, tag):
    if not os.path.exists(path):
        return None
    bak = "%s.bak-%s-%s" % (path, tag, _ts())
    shutil.copy2(path, bak)
    return bak


def _read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _write_text(path, text, mode=None):
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    if mode:
        os.chmod(path, int(mode, 8))


# ---------- 通用：点路径 ----------

def _parts(key):
    return [p for p in str(key).split(".") if p != ""]


def _dget(doc, ps):
    cur = doc
    for p in ps:
        if isinstance(cur, list):
            cur = cur[int(p)]
        elif isinstance(cur, dict):
            cur = cur[p]
        else:
            raise KeyError(p)
    return cur


def _dset(doc, ps, val, create=True):
    cur = doc
    for i, p in enumerate(ps[:-1]):
        nxt = ps[i + 1]
        if isinstance(cur, list):
            j = int(p)
            while len(cur) <= j:
                cur.append(None)
            if cur[j] is None:
                cur[j] = [] if nxt.isdigit() else {}
            cur = cur[j]
        else:
            if p not in cur or cur[p] is None:
                if not create:
                    raise KeyError(p)
                cur[p] = [] if nxt.isdigit() else {}
            cur = cur[p]
    last = ps[-1]
    if isinstance(cur, list):
        j = int(last)
        while len(cur) <= j:
            cur.append(None)
        cur[j] = val
    else:
        if last not in cur and not create:
            raise KeyError(last)
        cur[last] = val


def _ddel(doc, ps):
    cur = doc
    for p in ps[:-1]:
        cur = cur[int(p)] if isinstance(cur, list) else cur[p]
    last = ps[-1]
    if isinstance(cur, list):
        cur.pop(int(last))
    else:
        del cur[last]


def _val(s):
    if s is None:
        return None
    if isinstance(s, (dict, list, int, float, bool)):
        return s
    s = str(s)
    try:
        return json.loads(s)
    except Exception:
        pass
    if yaml is not None:
        try:
            return yaml.safe_load(s)
        except Exception:
            pass
    return s


def _dump_yaml(doc):
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)


def t_yaml(a):
    action = (_str(a, "action", "get") or "get").lower()
    path = _str(a, "path")
    if not path:
        return {"ok": False, "error": "需要 path"}
    path = os.path.abspath(path)
    key = _str(a, "key")
    confirm = _flag(a, "confirm", False)

    if yaml is None:
        return {"ok": False, "error": "PyYAML 未安装"}

    if not os.path.exists(path):
        if action in ("set", "dump"):
            doc = {}
        else:
            return {"ok": False, "error": "文件不存在：%s" % path, "exists": False}
    else:
        try:
            doc = yaml.safe_load(_read_text(path))
        except Exception as e:
            if action == "validate":
                return {"ok": False, "path": path, "valid": False, "error": str(e)[:300]}
            return {"ok": False, "error": "YAML 解析失败：%s" % str(e)[:300]}

    if action == "validate":
        return {"ok": True, "path": path, "valid": True,
                "type": type(doc).__name__,
                "keys": list(doc.keys())[:50] if isinstance(doc, dict) else None}

    if action in ("get", "set", "delete") and not key:
        return {"ok": False, "error": "需要 key（点路径，如 server.port / a.b.0.c）"}
    ps = _parts(key)

    if action == "get":
        try:
            v = _dget(doc, ps)
        except Exception:
            return {"ok": True, "path": path, "key": key, "found": False}
        return {"ok": True, "path": path, "key": key, "found": True, "value": v,
                "type": type(v).__name__}

    if action == "dump":
        return {"ok": True, "path": path, "text": _cut(_dump_yaml(doc))}

    if action == "set":
        val = _val(a.get("value"))
        plan = {"path": path, "key": key, "value": val}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "set", "plan": plan,
                    "note": "确认后加 confirm=true；PyYAML 序列化会重排格式、注释可能丢失"}
        try:
            newdoc = doc if doc is not None else {}
            _dset(newdoc, ps, val)
            text = _dump_yaml(newdoc)
        except Exception as e:
            return {"ok": False, "error": "设置失败：%s" % e}
        bak = _backup(path, "yamlset")
        _write_text(path, text)
        return {"ok": True, "action": "set", "path": path, "key": key, "value": val, "backup": bak}

    if action == "delete":
        plan = {"path": path, "key": key}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "delete", "plan": plan,
                    "note": "确认后加 confirm=true"}
        try:
            _ddel(doc, ps)
            text = _dump_yaml(doc)
        except Exception as e:
            return {"ok": False, "error": "删除失败：%s" % e}
        bak = _backup(path, "yamldel")
        _write_text(path, text)
        return {"ok": True, "action": "delete", "path": path, "key": key, "backup": bak}

    return {"ok": False, "error": "不支持的 action：%s" % action,
            "actions": ["get", "set", "delete", "dump", "validate"]}

# ---------- .env ----------

_ENV_RE = re.compile(r"^(\s*)(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_SECRET_RE = re.compile(r"(TOKEN|KEY|SECRET|PASS|PWD|CRED)", re.I)


def _envfmt(v):
    v = "" if v is None else str(v)
    if v == "":
        return ""
    if re.search(r"[\s#\"'`$\\]", v):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return v


def _env_unquote(v):
    v = (v or "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("\"", "'"):
        inner = v[1:-1]
        if v[0] == "\"":
            inner = inner.replace('\\"', '"').replace("\\\\", "\\")
        return inner
    return v


def t_env(a):
    action = (_str(a, "action", "list") or "list").lower()
    path = _str(a, "path")
    if not path:
        return {"ok": False, "error": "需要 path（.env 文件路径）"}
    path = os.path.abspath(path)
    confirm = _flag(a, "confirm", False)
    mask = _flag(a, "mask", False)
    key = _str(a, "key")

    if action in ("list", "get"):
        if not os.path.exists(path):
            return {"ok": False, "error": "文件不存在：%s" % path, "exists": False}
        items = []
        for ln in _read_text(path).splitlines():
            m = _ENV_RE.match(ln)
            if m:
                k = m.group(2)
                v = _env_unquote(m.group(3))
                if mask and _SECRET_RE.search(k):
                    v = "***"
                items.append({"key": k, "value": v})
        if action == "list":
            return {"ok": True, "path": path, "count": len(items), "vars": items}
        if not key:
            return {"ok": False, "error": "需要 key"}
        for it in items:
            if it["key"] == key:
                return {"ok": True, "path": path, "key": key, "found": True, "value": it["value"]}
        return {"ok": True, "path": path, "key": key, "found": False}

    if not key:
        return {"ok": False, "error": "需要 key"}

    lines = _read_text(path).splitlines() if os.path.exists(path) else []

    if action == "set":
        value = _raw(a, "value")
        newline = "%s=%s" % (key, _envfmt(value))
        idx = None
        for i, ln in enumerate(lines):
            m = _ENV_RE.match(ln)
            if m and m.group(2) == key:
                idx = i
                break
        if idx is not None:
            lines[idx] = newline
            how = "updated"
        else:
            if lines and lines[-1].strip() != "":
                lines.append("")
            lines.append(newline)
            how = "added"
        plan = {"path": path, "key": key, "how": how, "line": newline}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "set", "plan": plan,
                    "note": "确认后加 confirm=true"}
        bak = _backup(path, "envset")
        _write_text(path, "\n".join(lines) + "\n")
        return {"ok": True, "action": "set", "path": path, "key": key, "how": how, "backup": bak}

    if action == "unset":
        kept = []
        removed = 0
        for ln in lines:
            m = _ENV_RE.match(ln)
            if m and m.group(2) == key:
                removed += 1
                continue
            kept.append(ln)
        if removed == 0:
            return {"ok": False, "error": "未找到 key：%s" % key}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "unset",
                    "plan": {"path": path, "key": key, "remove_lines": removed},
                    "note": "确认后加 confirm=true"}
        bak = _backup(path, "envunset")
        _write_text(path, "\n".join(kept) + ("\n" if kept else ""))
        return {"ok": True, "action": "unset", "path": path, "key": key, "removed": removed, "backup": bak}

    return {"ok": False, "error": "不支持的 action：%s" % action,
            "actions": ["list", "get", "set", "unset"]}

# ---------- INI ----------

def _ini_sections(lines):
    secs = []
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            secs.append(s[1:-1].strip())
    return secs


def _sec_bounds(lines, section):
    hdr = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]") and s[1:-1].strip() == section:
            hdr = i
            break
    if hdr is None:
        return (None, None)
    end = len(lines)
    for j in range(hdr + 1, len(lines)):
        s = lines[j].strip()
        if s.startswith("[") and s.endswith("]"):
            end = j
            break
    return (hdr, end)


def _ini_set(lines, section, key, value):
    hdr, end = _sec_bounds(lines, section)
    if hdr is None:
        out = list(lines)
        if out and out[-1].strip() != "":
            out.append("")
        out.append("[" + section + "]")
        out.append("%s = %s" % (key, value))
        return (out, "section_added")
    for j in range(hdr + 1, end):
        s = lines[j].strip()
        if s == "" or s.startswith(";") or s.startswith("#"):
            continue
        if "=" in s:
            k = s.split("=", 1)[0].strip()
            if k.lower() == key.lower():
                out = list(lines)
                out[j] = "%s = %s" % (key, value)
                return (out, "updated")
    out = list(lines)
    out.insert(end, "%s = %s" % (key, value))
    return (out, "inserted")


def _ini_del(lines, section, key):
    hdr, end = _sec_bounds(lines, section)
    if hdr is None:
        return (lines, None)
    if not key:
        out = list(lines)
        del out[hdr:end]
        return (out, "section_removed")
    out = list(lines)
    for j in range(hdr + 1, end):
        s = out[j].strip()
        if s == "" or s.startswith(";") or s.startswith("#"):
            continue
        if "=" in s:
            k = s.split("=", 1)[0].strip()
            if k.lower() == key.lower():
                del out[j]
                return (out, "key_removed")
    return (lines, None)


def t_ini(a):
    action = (_str(a, "action", "sections") or "sections").lower()
    path = _str(a, "path")
    if not path:
        return {"ok": False, "error": "需要 path"}
    path = os.path.abspath(path)
    section = _str(a, "section")
    key = _str(a, "key")
    confirm = _flag(a, "confirm", False)
    if not os.path.exists(path):
        return {"ok": False, "error": "文件不存在：%s" % path, "exists": False}
    lines = _read_text(path).splitlines()

    if action == "sections":
        return {"ok": True, "path": path, "sections": _ini_sections(lines)}

    if action == "dump":
        return {"ok": True, "path": path, "text": _cut("\n".join(lines))}

    if action in ("get", "options"):
        if not section:
            return {"ok": False, "error": "需要 section"}
        inside = False
        opts = []
        for ln in lines:
            s = ln.strip()
            if s.startswith("[") and s.endswith("]"):
                inside = (s[1:-1].strip() == section)
                continue
            if not inside or s == "" or s.startswith(";") or s.startswith("#"):
                continue
            if "=" in s:
                k, v = s.split("=", 1)
                opts.append({"key": k.strip(), "value": v.strip()})
        if action == "options":
            return {"ok": True, "path": path, "section": section, "count": len(opts), "options": opts}
        if not key:
            return {"ok": False, "error": "需要 key"}
        for o in opts:
            if o["key"].lower() == key.lower():
                return {"ok": True, "path": path, "section": section, "key": o["key"],
                        "found": True, "value": o["value"]}
        return {"ok": True, "path": path, "section": section, "key": key, "found": False}

    if action == "set":
        if not section or not key:
            return {"ok": False, "error": "需要 section 和 key"}
        value = _raw(a, "value")
        newlines, how = _ini_set(lines, section, key, value)
        plan = {"path": path, "section": section, "key": key, "value": value, "how": how}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "set", "plan": plan,
                    "note": "确认后加 confirm=true"}
        bak = _backup(path, "initset")
        _write_text(path, "\n".join(newlines) + "\n")
        return {"ok": True, "action": "set", "path": path, "section": section, "key": key,
                "how": how, "backup": bak}

    if action == "delete":
        if not section:
            return {"ok": False, "error": "需要 section（留空 key 则删整个 section）"}
        newlines, how = _ini_del(lines, section, key)
        if how is None:
            return {"ok": False, "error": "未找到 section/key"}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "delete",
                    "plan": {"path": path, "section": section, "key": key, "how": how},
                    "note": "确认后加 confirm=true"}
        bak = _backup(path, "inidel")
        _write_text(path, "\n".join(newlines) + "\n")
        return {"ok": True, "action": "delete", "path": path, "section": section, "key": key,
                "how": how, "backup": bak}

    return {"ok": False, "error": "不支持的 action：%s" % action,
            "actions": ["sections", "options", "get", "set", "delete", "dump"]}

# ---------- systemd unit ----------

_UNIT_EXT_RE = re.compile(r"\.(service|socket|timer|target|mount|path|slice|scope|device|swap|automount)$")


def t_unit(a):
    action = (_str(a, "action", "list") or "list").lower()
    name = _str(a, "name")
    confirm = _flag(a, "confirm", False)

    if action == "list":
        flt = _str(a, "filter")
        code, out, err = _run("systemctl list-unit-files --no-pager --no-legend "
                              "--type=service,socket,timer,target,mount,path 2>/dev/null", 30)
        rows = []
        for ln in (out or "").splitlines():
            parts = ln.split()
            if len(parts) >= 2:
                if flt and flt not in parts[0]:
                    continue
                rows.append({"unit": parts[0], "state": parts[1]})
        return {"ok": True, "count": len(rows), "units": rows[:300]}

    if action == "daemon-reload":
        code, out, err = _run("systemctl daemon-reload 2>&1", 60)
        return {"ok": code == 0, "action": "daemon-reload", "output": (out or err).strip()}

    if not name:
        return {"ok": False, "error": "需要 name"}
    unit = name if _UNIT_EXT_RE.search(name) else name + ".service"

    if action == "cat":
        code, out, err = _run("systemctl cat %s 2>&1" % _q(unit), 30)
        return {"ok": code == 0, "unit": unit, "text": out or err}

    if action == "show":
        props = _str(a, "props") or ("Id,Description,LoadState,ActiveState,SubState,UnitFileState,"
                                     "ExecStart,MainPID,Restart,FragmentPath")
        code, out, err = _run("systemctl show %s -p %s 2>&1" % (_q(unit), props), 30)
        return {"ok": code == 0, "unit": unit, "props": out or err}

    if action in ("enable", "disable", "mask", "unmask"):
        now = " --now" if _flag(a, "now", False) else ""
        plan = {"unit": unit, "op": action, "now": bool(now)}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": action, "plan": plan,
                    "note": "确认后加 confirm=true"}
        code, out, err = _run("systemctl %s%s %s 2>&1" % (action, now, _q(unit)), 60)
        return {"ok": code == 0, "action": action, "unit": unit, "output": (out or err).strip()}

    if action == "create":
        content = a.get("content")
        if not content:
            return {"ok": False, "error": "需要 content（unit 文件内容）"}
        target = _str(a, "target") or os.path.join(UNIT_DIR, unit)
        target = os.path.abspath(target)
        if not target.startswith(UNIT_DIR + "/"):
            return {"ok": False, "error": "只允许写到 %s 下" % UNIT_DIR}
        plan = {"path": target, "bytes": len(str(content))}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "create", "plan": plan,
                    "preview": str(content)[:800], "note": "确认后加 confirm=true"}
        bak = _backup(target, "unitcreate")
        _write_text(target, str(content), _str(a, "mode") or None)
        code, out, err = _run("systemctl daemon-reload 2>&1", 60)
        return {"ok": True, "action": "create", "path": target, "backup": bak,
                "daemon_reload": (out or err).strip()}

    if action == "dropin":
        content = a.get("content")
        if not content:
            return {"ok": False, "error": "需要 content"}
        fn = _str(a, "file") or "override.conf"
        if not fn.endswith(".conf"):
            fn += ".conf"
        target = os.path.join(UNIT_DIR, unit + ".d", fn)
        plan = {"path": target, "bytes": len(str(content))}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "dropin", "plan": plan,
                    "preview": str(content)[:800], "note": "确认后加 confirm=true"}
        bak = _backup(target, "dropin")
        _write_text(target, str(content))
        code, out, err = _run("systemctl daemon-reload 2>&1", 60)
        return {"ok": True, "action": "dropin", "path": target, "backup": bak,
                "daemon_reload": (out or err).strip()}

    if action == "remove":
        target = _str(a, "target") or (name if os.path.isabs(name) else os.path.join(UNIT_DIR, unit))
        target = os.path.abspath(target)
        if not target.startswith(UNIT_DIR + "/"):
            return {"ok": False, "error": "只允许删除 %s 下的文件" % UNIT_DIR}
        if not os.path.exists(target):
            return {"ok": False, "error": "不存在：%s" % target}
        plan = {"path": target}
        if not confirm:
            return {"ok": True, "dry_run": True, "action": "remove", "plan": plan,
                    "note": "确认后加 confirm=true（先 disable 再删文件）"}
        code, out, err = _run("systemctl disable %s 2>&1; rm -f %s; systemctl daemon-reload 2>&1"
                              % (_q(unit), _q(target)), 60)
        return {"ok": True, "action": "remove", "path": target, "output": (out or err).strip()}

    return {"ok": False, "error": "不支持的 action：%s" % action,
            "actions": ["list", "cat", "show", "create", "dropin", "remove",
                        "enable", "disable", "mask", "unmask", "daemon-reload"]}


EXTRA_TOOLS = [
    ("ssh_yaml", "YAML 读写：get/set/delete/dump/validate（key 用点路径，如 server.port / a.b.0.c）；"
                 "set/delete 需 confirm=true，写前自动备份",
     {"action": "str", "path": "str", "key": "str", "value": "str", "confirm": "bool"}, t_yaml),
    ("ssh_env", ".env 读写：list/get/set/unset（保留注释与顺序，写前自动备份）；set/unset 需 confirm=true",
     {"action": "str", "path": "str", "key": "str", "value": "str", "mask": "bool",
      "confirm": "bool"}, t_env),
    ("ssh_ini", "INI 读写：sections/options/get/set/delete/dump（行内编辑保留注释，写前自动备份）；"
                "set/delete 需 confirm=true",
     {"action": "str", "path": "str", "section": "str", "key": "str", "value": "str",
      "confirm": "bool"}, t_ini),
    ("ssh_unit", "systemd unit 管理：list/cat/show/create/dropin/remove/enable/disable/mask/unmask/"
                 "daemon-reload（写与启停类需 confirm=true；运行时状态仍用 ssh_service）",
     {"action": "str", "name": "str", "filter": "str", "props": "str", "content": "str",
      "target": "str", "file": "str", "mode": "str", "now": "bool", "confirm": "bool"}, t_unit),
]
