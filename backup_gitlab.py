# -*- coding: utf-8 -*-
"""GitLab 侧备份实现（第二异地目的地）
- GL_TOKEN / gl_api / gl_ensure_project
- gl_mirror_push(): 把本地项目仓额外推到 GitLab（与 GitHub 同源同历史）
- secrets_push_gitlab(): 加密密钥包的 GitLab 副本
- snapshot_release_gitlab(): 快照 Release（上传附件 + 发布 asset links）
"""
import os, json, time, glob, base64, shlex, shutil, subprocess, tempfile
from urllib.request import Request, urlopen
from urllib.error import HTTPError

NL = chr(10)
CRLF = chr(13) + chr(10)
GL_API = "https://gitlab.com/api/v4"
GL_TOKEN_FILE = "/opt/ssh-mcp/gitlab_token"
GL_WORK = "/var/lib/ssh-backup"
GL_LOG = "/var/log/ssh-backup-jobs.log"
GL_SECRETS_PROJECT = "server-secrets-backup"
GL_SNAPSHOT_PROJECT = "server-snapshots"
_NS = {"value": None}


def log(msg):
    try:
        with open(GL_LOG, "a", encoding="utf-8") as f:
            f.write("[gl %s] %s%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg, NL))
    except Exception:
        pass


def shq(s):
    return shlex.quote(str(s))


def gl_token():
    try:
        v = open(GL_TOKEN_FILE, encoding="utf-8").read().strip()
        return v or ""
    except Exception:
        return ""


def gl_api(method, path, body=None, timeout=180, raw_body=None, ctype=None, query=None):
    tok = gl_token()
    if not tok:
        return {"ok": False, "error": "no gitlab token"}
    url = path if str(path).startswith("http") else GL_API + path
    if query:
        pairs = []
        for k, v in query.items():
            if v is None:
                continue
            pairs.append("%s=%s" % (k, v))
        url += ("&" if "?" in url else "?") + "&".join(pairs)
    if raw_body is not None:
        data = raw_body
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
    else:
        data = None
    req = Request(url, data=data, method=method)
    req.add_header("PRIVATE-TOKEN", tok)
    req.add_header("User-Agent", "ssh-mcp-backup")
    if ctype:
        req.add_header("Content-Type", ctype)
    elif data is not None and raw_body is None:
        req.add_header("Content-Type", "application/json")
    try:
        with urlopen(req, timeout=timeout) as r:
            b = r.read()
            try:
                return {"ok": True, "status": r.status, "data": json.loads(b.decode("utf-8") or "{}")}
            except Exception:
                return {"ok": True, "status": r.status, "data": {}}
    except HTTPError as e:
        try:
            d = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            d = {}
        msg = d.get("message") if isinstance(d, dict) else None
        if isinstance(msg, dict):
            msg = json.dumps(msg, ensure_ascii=False)
        return {"ok": False, "status": e.code, "error": msg or ("HTTP %s" % e.code)}
    except Exception as e:
        return {"ok": False, "status": 0, "error": str(e)}


def gl_namespace():
    if _NS["value"]:
        return _NS["value"]
    r = gl_api("GET", "/user")
    if r["ok"]:
        _NS["value"] = (r.get("data") or {}).get("username")
    return _NS["value"]


def gl_ensure_project(name, desc="", visibility="private", known=None, init_readme=False):
    """先查后建：已存在则直接返回，避免依赖错误文案"""
    from urllib.parse import quote
    if not gl_token():
        return None, None, "gitlab token 不可用"
    ns = gl_namespace()
    if not ns:
        return None, None, "gitlab token 不可用"
    full = known or ("%s/%s" % (ns, name))
    g = gl_api("GET", "/projects/" + quote(full, safe=""))
    if g["ok"]:
        d = g.get("data") or {}
        return d.get("path_with_namespace") or full, d.get("http_url_to_repo"), None
    _body = {"name": name, "path": name, "visibility": visibility,
             "description": desc or name}
    if init_readme:
        _body["initialize_with_readme"] = True
    cr = gl_api("POST", "/projects", _body)
    if cr["ok"]:
        d = cr.get("data") or {}
        return d.get("path_with_namespace") or full, d.get("http_url_to_repo"), None
    g2 = gl_api("GET", "/projects/" + quote(full, safe=""))
    if g2["ok"]:
        d = g2.get("data") or {}
        return d.get("path_with_namespace") or full, d.get("http_url_to_repo"), None
    return None, None, "建项目失败: %s" % cr.get("error")


def gl_auth_url(full):
    return "https://oauth2:%s@gitlab.com/%s.git" % (gl_token(), full)


def run(cmd, cwd=None, timeout=1800):
    env = dict(os.environ)
    env["HOME"] = env.get("HOME") or "/root"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/bin/true"
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout, cwd=cwd, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as e:
        return 1, "", str(e)


def git(path, args, timeout=900):
    return run("git -c safe.directory=* -C %s %s" % (shq(path), args), timeout=timeout)


def gl_init_branch(pid, branch="main"):
    """若项目为空，先用 API 建一个初始文件，保证分支存在"""
    r = gl_api("GET", "/projects/%s/repository/branches" % pid)
    if r["ok"] and isinstance(r.get("data"), list) and r["data"]:
        return True
    c = gl_api("POST", "/projects/%s/repository/files/README.md" % pid,
               {"branch": branch, "commit_message": "init",
                "content": "# server backup" + chr(10)})
    return bool(c["ok"])


def gl_mirror_push(repo_path, name, branch="main", desc=""):
    """把本地仓额外推一份到 GitLab（幂等，无改动时几乎零开销）"""
    if not gl_token():
        return {"ok": False, "error": "未配置 gitlab token"}
    full, url, err = gl_ensure_project(name, desc or ("server backup: " + name))
    if err:
        return {"ok": False, "error": err}
    out = {"ok": False, "project": full, "url": "https://gitlab.com/" + full}
    r0, o0, e0 = git(repo_path, "rev-parse --abbrev-ref HEAD")
    br = (o0 or "").strip() or branch
    c0, o0_, e0_ = git(repo_path, "remote get-url gitlab")
    if not (c0 == 0 and (o0_ or "").strip() == gl_auth_url(full)):
        git(repo_path, "remote remove gitlab")
        git(repo_path, "remote add gitlab %s" % shq(gl_auth_url(full)))
    c, o, e = git(repo_path, "push -u gitlab %s" % br, timeout=900)
    if c != 0:
        git(repo_path, "fetch gitlab", timeout=600)
        git(repo_path, "pull --rebase --autostash gitlab %s" % br, timeout=600)
        c, o, e = git(repo_path, "push -u gitlab %s" % br, timeout=900)
    out["ok"] = (c == 0)
    if c != 0:
        out["error"] = (e or o)[:300]
    return out


def gl_push_archive(enc_path, enc_name, file_count, retention=21, write_readme=True, readme_text=None, ts=""):
    """把加密包推到 GitLab 的 server-secrets-backup 项目"""
    full, url, err = gl_ensure_project(GL_SECRETS_PROJECT, "服务器密钥与数据库加密备份（AES-256）", init_readme=True)
    if err:
        return {"ok": False, "error": err}
    res = {"ok": False, "project": full, "url": "https://gitlab.com/" + full}
    repo_dir = os.path.join(GL_WORK, "gl-secrets-repo")
    os.makedirs(GL_WORK, exist_ok=True)
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        shutil.rmtree(repo_dir, ignore_errors=True)
        c, o, e = run("git clone --quiet %s %s" % (shq(gl_auth_url(full)), shq(repo_dir)))
        if c != 0:
            res["error"] = "clone 失败: " + (e or o)[:300]
            return res
    git(repo_dir, "config user.name " + shq("server-autobackup"))
    git(repo_dir, "config user.email " + shq("autobackup@local"))
    git(repo_dir, "remote set-url origin " + shq(gl_auth_url(full)))
    git(repo_dir, "pull --rebase --autostash origin main", timeout=300)
    dst_dir = os.path.join(repo_dir, "vault")
    os.makedirs(dst_dir, exist_ok=True)
    shutil.copy2(enc_path, os.path.join(dst_dir, enc_name))
    if write_readme and readme_text:
        with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as f:
            f.write(readme_text)
    olds = sorted([x for x in os.listdir(dst_dir) if x.endswith(".enc")])
    removed = []
    if retention and len(olds) > int(retention):
        for x in olds[:len(olds) - int(retention)]:
            os.remove(os.path.join(dst_dir, x))
            removed.append(x)
    res["removed"] = removed
    git(repo_dir, "add -f -A")
    git(repo_dir, "commit -q -m " + shq("secrets backup %s (%d files)" % (ts or enc_name, file_count)))
    c, o, e = git(repo_dir, "push -u origin main", timeout=900)
    if c != 0:
        c, o, e = git(repo_dir, "push -u origin master", timeout=900)
    if c != 0:
        res["error"] = "push 失败: " + (e or o)[:300]
        return res
    res["ok"] = True
    res["archive"] = enc_name
    log("secrets push ok %s" % enc_name)
    return res


def _multipart(parts):
    boundary = "----sshmcp" + base64.b16encode(os.urandom(8)).decode()
    chunks = []
    for part in parts:
        if len(part) == 2:
            k, v = part
            chunks.append(("--" + boundary + CRLF + "Content-Disposition: form-data; name=" + json.dumps(k)
                           + CRLF + CRLF + str(v) + CRLF).encode("utf-8"))
        else:
            k, fn, content = part
            chunks.append(("--" + boundary + CRLF + "Content-Disposition: form-data; name=" + json.dumps(k)
                           + "; filename=" + json.dumps(fn) + CRLF
                           + "Content-Type: application/octet-stream" + CRLF + CRLF).encode("utf-8"))
            chunks.append(content)
            chunks.append(CRLF.encode())
    chunks.append(("--" + boundary + "--" + CRLF).encode("utf-8"))
    return b"".join(chunks), "multipart/form-data; boundary=" + boundary


def gl_upload(project_id, file_path):
    """上传文件到项目，返回可访问的绝对 URL"""
    from urllib.parse import quote
    try:
        content = open(file_path, "rb").read()
    except Exception as e:
        return None, str(e)
    body, ctype = _multipart([("file", os.path.basename(file_path), content)])
    r = gl_api("POST", "/projects/%s/uploads" % project_id, raw_body=body, ctype=ctype, timeout=600)
    if not r["ok"]:
        return None, r.get("error")
    u = (r.get("data") or {}).get("url")
    if not u:
        return None, "上传返回无 url"
    return "https://gitlab.com" + u, None


def snapshot_release_gitlab(assets, body_text, tag, retention=8):
    """上传附件 + 建 GitLab Release + 挂 asset links"""
    full, url, err = gl_ensure_project(GL_SNAPSHOT_PROJECT, "服务器项目快照发布（源码 + 加密密钥包）", init_readme=True)
    if err:
        return {"ok": False, "error": err}
    res = {"ok": False, "project": full, "url": "https://gitlab.com/" + full}
    g = gl_api("GET", "/projects/%s" % full.replace("/", "%2F"))
    if not g["ok"]:
        res["error"] = "取项目信息失败: %s" % g.get("error")
        return res
    pid = (g.get("data") or {}).get("id")
    exist = gl_api("GET", "/projects/%s/releases/%s" % (pid, tag))
    if exist["ok"]:
        res.update({"ok": True, "skipped": "tag 已存在",
                    "release_url": (exist.get("data") or {}).get("_links", {}).get("self")})
        return res
    links = []
    for a in assets:
        u, e = gl_upload(pid, a)
        if u:
            links.append((os.path.basename(a), u))
        else:
            res.setdefault("upload_errors", []).append("%s: %s" % (os.path.basename(a), e))
    _rel = {"tag_name": tag, "name": tag, "description": body_text,
            "ref": "main"}
    cr = gl_api("POST", "/projects/%s/releases" % pid, _rel)
    if not cr["ok"] and "invalid" in str(cr.get("error")):
        gl_init_branch(pid)
        cr = gl_api("POST", "/projects/%s/releases" % pid, _rel)
    if not cr["ok"]:
        res["error"] = "建 release 失败: %s" % cr.get("error")
        return res
    res["release_url"] = "https://gitlab.com/%s/-/releases/%s" % (full, tag)
    ok_links = []
    for nm, u in links:
        lr = gl_api("POST", "/projects/%s/releases/%s/assets/links" % (pid, tag),
                    query={"name": nm, "url": u, "link_type": "package"})
        if lr["ok"]:
            ok_links.append(nm)
        else:
            res.setdefault("link_errors", []).append("%s: %s" % (nm, lr.get("error")))
    res["uploaded"] = ok_links
    rl = gl_api("GET", "/projects/%s/releases" % pid, timeout=180)
    if rl["ok"] and isinstance(rl.get("data"), list):
        snaps = [x for x in rl["data"] if str(x.get("tag_name") or "").startswith("snapshot-")]
        snaps.sort(key=lambda x: str(x.get("released_at") or x.get("created_at") or ""), reverse=True)
        for old in snaps[int(retention):]:
            gl_api("DELETE", "/projects/%s/releases/%s" % (pid, old["tag_name"]))
            gl_api("DELETE", "/projects/%s/repository/tags/%s" % (pid, old["tag_name"]))
            res.setdefault("pruned", []).append(old["tag_name"])
    res["ok"] = True
    log("snapshot release ok tag=%s links=%d" % (tag, len(ok_links)))
    return res


def gl_status(secrets_project=None, snapshot_project=None):
    sp = secrets_project or GL_SECRETS_PROJECT
    np_ = snapshot_project or GL_SNAPSHOT_PROJECT
    from urllib.parse import quote
    out = {"ok": True, "user": gl_namespace(), "token_set": bool(gl_token())}
    r = gl_api("GET", "/projects/%s/repository/tree" % quote("%s/vault" % gl_namespace() if gl_namespace() else "x", safe=""), query={"per_page": "100"})
    if r["ok"] and isinstance(r.get("data"), list):
        files = [x for x in r["data"] if str(x.get("name", "")).endswith(".enc")]
        out["secrets"] = {"project": sp, "count": len(files),
                          "latest": sorted([x["name"] for x in files])[-1] if files else None}
    else:
        out["secrets"] = {"project": sp, "count": 0, "note": r.get("error")}
    pj = gl_api("GET", "/projects/%s/releases" % quote("%s/%s" % (gl_namespace(), np_), safe=""), timeout=180)
    if pj["ok"] and isinstance(pj.get("data"), list):
        snaps = [x for x in pj["data"] if str(x.get("tag_name") or "").startswith("snapshot-")]
        out["snapshots"] = {"project": np_, "count": len(snaps),
                            "tags": [x["tag_name"] for x in snaps[:10]]}
    else:
        out["snapshots"] = {"project": np_, "count": 0, "note": pj.get("error")}
    return out
