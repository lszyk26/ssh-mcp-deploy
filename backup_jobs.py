# -*- coding: utf-8 -*-
"""服务器备份作业（供 ssh-mcp 的 MCP 工具与 systemd 定时器调用）

1) secrets_backup()   加密备份密钥与数据库 → 私有仓 lszyk26/server-secrets-backup
2) snapshot_release() 源码 + 加密包的快照发布（Release + assets）→ 私有仓 lszyk26/server-snapshots
3) status()           查看两个备份库的状态
"""
import os, json, time, glob, shlex, base64, sqlite3, shutil, subprocess, tempfile, hashlib
from urllib.request import Request, urlopen
from urllib.error import HTTPError

NL = chr(10)
CFG = "/opt/ssh-mcp/git_sync.json"
KEY_FILE = "/opt/ssh-mcp/.secrets_key"
WORK = "/var/lib/ssh-backup"
LOG = "/var/log/ssh-backup-jobs.log"
SECRETS_REPO = os.environ.get("SSH_SECRETS_REPO", "server-secrets-backup")
SNAPSHOT_REPO = os.environ.get("SSH_SNAPSHOT_REPO", "server-snapshots")
SYS_ITEMS = ["/etc/zsapi/app.php", "/etc/nginx/conf.d/*.conf",
             "/etc/nginx/.ghweb.htpasswd",
             "/etc/systemd/system/student-api.service", "/etc/systemd/system/zsapi-go.service",
             "/etc/systemd/system/memory-hub.service", "/etc/systemd/system/ssh-mcp.service",
             "/etc/systemd/system/gh-mcp.service", "/etc/systemd/system/ssh-git-autosync.*",
             "/etc/systemd/system/ssh-secrets-backup.*", "/etc/systemd/system/ssh-snapshot-release.*",
             "/opt/ssh-mcp/git_sync.json",
             "/var/lib/ssh-backup/dbdumps/*",
             "/etc/systemd/system/xhsp-dbdump.*",
             "/etc/php/8.3/fpm/pool.d/xhsp.conf"]


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg, NL))
    except Exception:
        pass


def token():
    for p in ("/opt/gh-mcp/gh_token", "/opt/ssh-mcp/gh_token"):
        try:
            v = open(p, encoding="utf-8").read().strip()
            if v:
                return v
        except Exception:
            pass
    return ""


def api(method, path, body=None, accept=None, timeout=180, raw_body=None, ctype=None):
    tok = token()
    url = path if str(path).startswith("http") else "https://api.github.com" + path
    if raw_body is not None:
        data = raw_body
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
    else:
        data = None
    req = Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + tok)
    req.add_header("Accept", accept or "application/vnd.github+json")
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
        return {"ok": False, "status": e.code, "error": d.get("message") or str(e.code)}
    except Exception as e:
        return {"ok": False, "status": 0, "error": str(e)}


def me():
    r = api("GET", "/user")
    return (r.get("data") or {}).get("login") if r.get("ok") else None


def ensure_repo(name, private=True, desc=""):
    login = me()
    if not login:
        return None, "github token 不可用（可能触发限流）"
    full = "%s/%s" % (login, name)
    chk = api("GET", "/repos/" + full)
    if chk["ok"]:
        return full, None
    cr = api("POST", "/user/repos", {"name": name, "private": private,
                                     "description": desc or name, "has_issues": False,
                                     "has_wiki": False, "auto_init": True})
    if not cr["ok"] and cr.get("status") != 422:
        return None, "建仓失败: %s" % cr.get("error")
    return full, None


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
    return run("git -c safe.directory=* -C %s %s" % (shlex.quote(path), args), timeout=timeout)


# ---------------------------------------------------------------- 关键数据全量收集
NOISE_PARTS = ("/node_modules/", "/vendor/", "/.git/", "/__pycache__/", "/site-packages/",
               "/dist-packages/", "/android-sdk/", "/cargo/", "/.cargo/", "/.cache/",
               "/.npm/", "/go/pkg/", "/.venv/", "/venv/", "/flutter/", "/.nuget/",
               "/.gradle/", "/.rustup/", "/.pyenv/", "/.nvm/", "/chrome-profile/",
               "/GPUCache/", "/nssdb/", "/.trash-", "/Default/", "/.local/share/",
               "/.config/", "/.pki/", "/cache2/", "/Singleton", "/Crashpad/")
SKIP_PARTS = ("/var/lib/docker/", "/var/lib/containerd/", "/var/lib/apt/", "/var/lib/dpkg/",
              "/var/cache/", "/proc/", "/sys/", "/dev/", "/usr/", "/snap/", "/tmp/",
              "/var/lib/systemd/", "/var/lib/command-not-found/", "/var/lib/fail2ban/",
              "/var/lib/php/", "/var/lib/PackageKit/", "/var/lib/mysql/", "/var/lib/postgresql/", "/var/log/")
DB_EXTS = (".db", ".sqlite", ".sqlite3", ".db3", ".realm")
CONF_NAMES = {"env", ".env", "config.json", "config.php", "config.yaml", "config.yml",
              "config.toml", "config.ini", "app.php", "credentials.json",
              "service-account.json", ".secrets_key", "gh_token", "gitlab_token",
              "id_rsa", "id_ed25519", "authorized_keys", "known_hosts"}
EXTRA_DIRS = ["/opt/workbuddy2api-hub/accounts", "/root/workbuddy2api/runtime/wb2api",
              "/opt/wbbot/sandbox/keys", "/srv/flarum/public/assets/avatars"]
EXTRA_FILES = ["/srv/flarum/config.php", "/srv/flarum/composer.json", "/srv/flarum/site.php",
               "/etc/mysql/my.cnf", "/root/.ssh/config", "/root/.gitconfig"]
EXTRA_GLOBS = ["/etc/mysql/conf.d/*.cnf", "/etc/mysql/mariadb.conf.d/*.cnf",
               "/var/spool/cron/crontabs/*", "/etc/nginx/sites-available/*"]
CONF_GLOBS = [
    "/opt/*/data/env", "/opt/*/data/*.env", "/opt/*/data/.env", "/opt/*/server/data/env",
    "/opt/*/server/.env", "/opt/*/.env", "/opt/*/*.env", "/opt/*/.ai.env",
    "/opt/*/token", "/opt/*/app_token.txt", "/opt/*/accounts/*.json",
    "/opt/*/state/accounts/*.json", "/opt/*/conf/*.json",
    "/opt/ssh-mcp/git_sync.json", "/opt/ssh-mcp/.secrets_key", "/opt/ssh-mcp/oauth_state.json",
    "/opt/gh-mcp/gh_token", "/opt/gh-mcp/.env", "/opt/gh-web/.env", "/opt/cf2dns/.env",
    "/etc/nginx/nginx.conf", "/etc/nginx/conf.d/*.conf", "/etc/nginx/sites-enabled/*",
    "/etc/nginx/.ghweb.htpasswd", "/etc/systemd/system/*.service", "/etc/systemd/system/*.timer",
    "/etc/php/*/fpm/pool.d/*.conf", "/etc/*/env", "/etc/*/fwd.env", "/etc/zsapi/app.php",
    "/etc/letsencrypt/renewal/*.conf", "/root/.ssh/authorized_keys", "/etc/crontab",
]


def _skip_path(p):
    for s in NOISE_PARTS + SKIP_PARTS:
        if s in p:
            return True
    return False


def _copy_db(src, tgt):
    """SQLite 用 backup API 取一致性快照；非 SQLite 直接复制。"""
    try:
        with open(src, "rb") as f:
            head = f.read(16)
    except Exception:
        return False
    os.makedirs(os.path.dirname(tgt), exist_ok=True)
    if head.startswith(b"SQLite format 3"):
        try:
            con = sqlite3.connect("file:" + src + "?mode=ro", uri=True, timeout=60)
            try:
                out = sqlite3.connect(tgt)
                try:
                    con.backup(out)
                    if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise RuntimeError("quick_check failed")
                finally:
                    out.close()
            finally:
                con.close()
            return True
        except Exception:
            try:
                os.remove(tgt)
            except Exception:
                pass
    try:
        shutil.copy2(src, tgt)
        return True
    except Exception:
        return False


def _collect_extra(root, skip=None):
    """收集：所有 sqlite 库、MySQL 全库 dump、全部 env/config/证书/凭据。"""
    added = []
    skip = skip or set()

    def put(src, rel=None):
        rel = rel or src.lstrip("/")
        tgt = os.path.join(root, "_system", rel)
        os.makedirs(os.path.dirname(tgt), exist_ok=True)
        if _copy_db(src, tgt):
            added.append(rel)

    # 1) 所有 SQLite 数据库（/opt /srv /var/lib，跳过噪音目录）
    seen = set()
    for base in ("/opt", "/srv", "/var/lib"):
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            dns[:] = [d for d in dns if not _skip_path(os.path.join(dp, d) + "/")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                if _skip_path(fp) or fp in seen or fp in skip:
                    continue
                if not fn.lower().endswith(DB_EXTS) or "*" in fn or "?" in fn or fn.lower() == "cache.db":
                    continue
                try:
                    if os.path.getsize(fp) > 400 * 1048576:
                        continue
                except Exception:
                    continue
                seen.add(fp)
                put(fp)

    # 2) MySQL / MariaDB 全库逻辑备份
    dd = os.path.join(root, "_system", "dbdumps")
    os.makedirs(dd, exist_ok=True)
    c, o, e = run("mysql -N -B -e 'show databases'")
    dbs = [x.strip() for x in (o or "").splitlines() if x.strip()]
    dbs = [d for d in dbs if d not in ("information_schema", "performance_schema", "sys")]
    for d in dbs:
        gz = os.path.join(dd, "%s.sql.gz" % d)
        cmd = ("mysqldump --single-transaction --quick --routines --events --triggers "
               "--default-character-set=utf8mb4 --databases %s | gzip -6 > %s"
               % (shlex.quote(d), shlex.quote(gz)))
        c, o, e = run(cmd, timeout=1800)
        if c == 0 and os.path.getsize(gz) > 0:
            added.append("_system/dbdumps/%s.sql.gz" % d)
        else:
            try:
                os.remove(gz)
            except Exception:
                pass

    # 3) env / 配置 / 凭据 / nginx / systemd / 证书
    cands = []
    for pat in CONF_GLOBS:
        cands += glob.glob(pat)
    for base in ("/opt", "/srv"):
        if not os.path.isdir(base):
            continue
        for dp, dns, fns in os.walk(base):
            depth = dp.count("/") - base.count("/")
            if depth > 3:
                dns[:] = []
                continue
            dns[:] = [d for d in dns if not _skip_path(os.path.join(dp, d) + "/")]
            for fn in fns:
                if fn in CONF_NAMES or fn.endswith(".env"):
                    cands.append(os.path.join(dp, fn))
    for src in sorted(set(cands)):
        try:
            if not os.path.isfile(src) or os.path.islink(src):
                continue
            if os.path.getsize(src) > 4 * 1048576:
                continue
        except Exception:
            continue
        if _skip_path(src):
            continue
        put(src)

    # 3b) 容器挂载的业务目录（账号池 / 运行时凭据 / 论坛上传文件）
    for d in EXTRA_DIRS:
        if not os.path.isdir(d):
            continue
        for dp, dns, fns in os.walk(d):
            dns[:] = [x for x in dns if not _skip_path(os.path.join(dp, x) + "/")]
            for fn in fns:
                fp = os.path.join(dp, fn)
                if _skip_path(fp) or fp in skip or os.path.islink(fp):
                    continue
                try:
                    if os.path.getsize(fp) > 50 * 1048576:
                        continue
                except Exception:
                    continue
                put(fp)
    for pat in EXTRA_FILES + EXTRA_GLOBS:
        for src in glob.glob(pat):
            if os.path.isfile(src) and not os.path.islink(src) and src not in skip:
                put(src)

    # 4) 证书目录本体（archive/accounts，体积小但重建证书链必需）
    if os.path.isdir("/etc/letsencrypt/archive"):
        c, o, e = run("tar -czf %s -C /etc/letsencrypt archive accounts 2>/dev/null"
                      % shlex.quote(os.path.join(root, "_system", "letsencrypt-archive.tar.gz")))
        if c == 0:
            added.append("_system/letsencrypt-archive.tar.gz")

    # 5) 清单 + 还原说明
    man = []
    for dp, dns, fns in os.walk(root):
        for fn in fns:
            fp = os.path.join(dp, fn)
            rel = os.path.relpath(fp, root)
            if rel in ("_manifest.json", "RESTORE.md"):
                continue
            h = hashlib.sha256()
            try:
                with open(fp, "rb") as f:
                    for chunk in iter(lambda: f.read(1048576), b""):
                        h.update(chunk)
                man.append({"path": rel, "size": os.path.getsize(fp), "sha256": h.hexdigest()})
            except Exception:
                pass
    with open(os.path.join(root, "_manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"generated": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "host": os.uname().nodename, "count": len(man), "files": man},
                  f, ensure_ascii=False, indent=1)
    with open(os.path.join(root, "RESTORE.md"), "w", encoding="utf-8") as f:
        f.write(NL.join([
            "# 还原说明", "",
            "解密：", "",
            "```",
            "openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \\",
            "  -in srv-YYYYMMDD-HHMM.tar.gz.enc -out srv.tar.gz \\",
            "  -pass file:.secrets_key",
            "tar -xzf srv.tar.gz",
            "```", "",
            "- `_system/dbdumps/*.sql.gz`：MySQL 全库逻辑备份，`zcat x.sql.gz | mysql` 还原",
            "- `_system/opt/...`、`_system/etc/...`：按原路径放回",
            "- `_manifest.json`：每个文件的 sha256，可校验完整性",
            "- 加密口令在 `/opt/ssh-mcp/.secrets_key`（另存一份离线副本）",
        ]) + NL)
    return added


def github_git(args, cwd=None, timeout=900):
    # Pass the GitHub token via process environment, not URL or git config.
    tok = token()
    if not tok:
        return 1, "", "GitHub token unavailable"
    auth = base64.b64encode(("x-access-token:" + tok).encode()).decode()
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/true",
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": "AUTHORIZATION: basic " + auth})
    try:
        p = subprocess.run(["git", "-c", "safe.directory=*"] + args, cwd=cwd,
                           env=env, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return 124, "", "GitHub git operation timed out"
    except Exception as ex:
        return 1, "", str(ex)


def load_projects():
    try:
        cfg = json.load(open(CFG, encoding="utf-8"))
    except Exception:
        cfg = {}
    return [e for e in (cfg.get("projects") or []) if e.get("path")]


def passphrase():
    if os.path.exists(KEY_FILE):
        v = open(KEY_FILE, encoding="utf-8").read().strip()
        if v:
            return v
    v = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, v.encode())
    os.close(fd)
    return v


def sqlite_snapshot(src, dst):
    con = sqlite3.connect("file:" + src + "?mode=ro", uri=True, timeout=30)
    try:
        out = sqlite3.connect(dst)
        try:
            con.backup(out)
            if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Database integrity check failed: " + src)
        finally:
            out.close()
    finally:
        con.close()
    return True


def secrets_readme(extra=None):
    lines = [
        "# server-secrets-backup — 服务器密钥与数据库加密备份",
        "",
        "这个仓库里存放的是服务器各项目的**密钥文件与数据库**，全部用 AES-256 加密后再上传。",
        "仓库是私有的，但即使泄露也无法直接读取：需要解密口令。",
        "",
        "## 内容",
        "- `vault/srv-<时间戳>.tar.gz.enc`：加密包（约 18 MB，500+ 文件），内含：",
        "",
        "**1. 全部数据库**",
        "  - 所有 SQLite / sqlite3 库（wb2.db、zsapi、memory-hub、tmpmail、zxmail、gptreg、wbbot2、video-site、lightdisk、ai-work …），",
        "    统一用 SQLite backup 接口导出，含 WAL 中未落盘的数据，并做 quick_check 完整性校验",
        "  - `_system/dbdumps/*.sql.gz`：MySQL/MariaDB 全库逻辑备份（xhsp / flarum / paygate / mysql 授权表）",
        "",
        "**2. 全部凭据与环境变量**",
        "  - 各项目 `data/env`、`.env`、`config.json`、`config.php`、`app.php`、`overrides.json`",
        "  - `/etc/{tmpmail,zxmail,zsapi,gptfarm,paygate,cardforge}/env`、`/opt/cf2dns/.env`、`/opt/gh-web/.env`",
        "  - `/opt/gh-mcp/gh_token`、`/opt/ssh-mcp/.secrets_key`、`/opt/ssh-mcp/git_sync.json`（项目同步登记表）",
        "  - 容器挂载的账号池与运行时凭据：`workbuddy2api-hub/accounts/*.json`、`workbuddy2api/runtime/wb2api/{auths,data,keys}`",
        "",
        "**3. 系统与站点配置**",
        "  - `/etc/nginx/nginx.conf`、`conf.d/*.conf`（55 个站点）、`sites-available/*`、`.ghweb.htpasswd`",
        "  - `/etc/systemd/system/*.service|*.timer`（129 个服务单元）、`/etc/php/*/fpm/pool.d/*`",
        "  - `/etc/letsencrypt/renewal/*.conf` + `_system/letsencrypt-archive.tar.gz`（证书本体）、`/etc/mysql/*`、crontab",
        "  - Flarum：`/srv/flarum/config.php` + 用户头像",
        "",
        "**4. 校验清单**",
        "  - `_manifest.json`：每个文件的 size + sha256，可逐项校验",
        "  - `RESTORE.md`：解密与还原步骤",
        "",
        "## 解密方法",
        "",
        "```bash",
        "# 口令保存在服务器 /opt/ssh-mcp/.secrets_key，同时应另行你自己留一份",
        "openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in srv-XXXX.tar.gz.enc -out srv.tar.gz -pass pass:<你的口令>",
        "tar -xzf srv.tar.gz",
        "```",
        "",
        "## 重要警告",
        "- **解密口令不在这里**（写在仓库里就等于没加密）。默认存在服务器 `/opt/ssh-mcp/.secrets_key`，请务必自己再存一份（密码管理器/笔记本）。",
        "- 服务器挂掉后，从本仓库拉到加密包，用你手上那份口令就能还原全部密钥与数据库。",
        "",
        "由服务器的自动备份作业自动维护。",
    ]
    if extra:
        lines += ["", extra]
    return NL.join(lines) + NL


def _secrets_backup_github(retention=21, dry=False, include_system=True, note=None, force=False, min_interval_hours=20, write_readme=True, keep_tmp=False, collect_only=False):
    if not force and not dry and min_interval_hours:
        try:
            _l = me()
            _r = api("GET", "/repos/%s/%s/contents/vault" % (_l, SECRETS_REPO)) if _l else {"ok": False}
            if _r.get("ok") and isinstance(_r.get("data"), list):
                _f = sorted([x["name"] for x in _r["data"] if x.get("name", "").endswith(".enc")])
                if _f:
                    _ts = _f[-1].replace("srv-", "").replace(".tar.gz.enc", "")
                    _t = time.mktime(time.strptime(_ts, "%Y%m%d-%H%M"))
                    _age = (time.time() - _t) / 3600.0
                    if _age < float(min_interval_hours):
                        return {"ok": True, "skipped": "距上次备份 %.1f 小时，未到 %s 小时间隔" % (_age, min_interval_hours),
                                "repo": "%s/%s" % (_l, SECRETS_REPO), "latest": _f[-1]}
        except Exception:
            pass

    res = {"ok": False, "files": [], "repo": None}
    tmp = tempfile.mkdtemp(prefix="secbak-")
    root = os.path.join(tmp, "server-secrets")
    os.makedirs(root)
    try:
        have = set()
        for e in load_projects():
            p = e.get("path")
            nm = e.get("name") or os.path.basename(p.rstrip("/"))
            ddir = os.path.join(p, "data")
            if not os.path.isdir(ddir):
                continue
            dst = os.path.join(root, nm)
            for f in sorted(os.listdir(ddir)):
                fp = os.path.join(ddir, f)
                if not os.path.isfile(fp):
                    continue
                low = f.lower()
                take = (low.startswith("env") or low.endswith(".db") or low.endswith(".sqlite")
                        or low.endswith(".sqlite3") or low in ("config.json", "overrides.json", "google_env"))
                if not take or ".bak" in low:
                    continue
                os.makedirs(dst, exist_ok=True)
                tgt = os.path.join(dst, f)
                if low.endswith(".db") or low.endswith(".sqlite") or low.endswith(".sqlite3"):
                    if not sqlite_snapshot(fp, tgt):
                        continue
                else:
                    try:
                        shutil.copy2(fp, tgt)
                    except Exception:
                        continue
                have.add(fp)
                res["files"].append("%s/data/%s" % (nm, f))
        # Additional application databases outside registered project data/ roots.
        extra_databases = [
            "/opt/gptfree/data/nimbus.db", "/opt/video-site/data.db",
            "/opt/relaybox/data.db", "/opt/wb2api-v2/server/data/wb2.db",
            "/opt/wbbot/data/bot.db", "/opt/pentest-web/data/probe.db",
        ]
        for src in extra_databases:
            if not os.path.isfile(src):
                raise RuntimeError("Required database missing: " + src)
            tgt = os.path.join(root, "_system", src.lstrip("/"))
            os.makedirs(os.path.dirname(tgt), exist_ok=True)
            # Never fall back to copying a live WAL-mode database.
            con = sqlite3.connect("file:" + src + "?mode=ro", uri=True, timeout=30)
            try:
                out = sqlite3.connect(tgt)
                try:
                    con.backup(out)
                    if out.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise RuntimeError("Database integrity check failed: " + src)
                finally:
                    out.close()
            finally:
                con.close()
            res["files"].append(src.lstrip("/"))
        res["files"] += _collect_extra(root, skip=have)
        if include_system:
            for pat in SYS_ITEMS:
                for src in glob.glob(pat):
                    if not os.path.isfile(src):
                        continue
                    rel = src.lstrip("/")
                    tgt = os.path.join(root, "_system", rel)
                    os.makedirs(os.path.dirname(tgt), exist_ok=True)
                    try:
                        shutil.copy2(src, tgt)
                        res["files"].append(rel)
                    except Exception:
                        pass
        res["file_count"] = len(res["files"])
        if len(res["files"]) > 60:
            res["files"] = res["files"][:60] + ["…共 %d 项，完整清单见包内 _manifest.json" % res["file_count"]]
        ts = time.strftime("%Y%m%d-%H%M")
        tar_path = os.path.join(tmp, "secrets-%s.tar.gz" % ts)
        c, o, err = run("tar -czf %s -C %s server-secrets" % (shlex.quote(tar_path), shlex.quote(tmp)))
        if c != 0:
            res["error"] = "打包失败: " + (err or o)[:300]
            return res
        enc_name = "srv-%s.tar.gz.enc" % ts
        enc_path = os.path.join(tmp, enc_name)
        passphrase()
        c, o, err = run("openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -in %s -out %s -pass file:%s"
                        % (shlex.quote(tar_path), shlex.quote(enc_path), shlex.quote(KEY_FILE)))
        if c != 0:
            res["error"] = "加密失败: " + (err or o)[:300]
            return res
        res["_tmp"] = tmp
        res["_enc"] = enc_path
        res["archive"] = enc_name
        res["size_kb"] = round(os.path.getsize(enc_path) / 1024.0, 1)
        res["file_count"] = res.get("file_count") or len(res["files"])
        if dry:
            res["ok"] = True
            res["dry_run"] = True
            return res
        if collect_only:
            res["collect_only"] = True
            res["ok"] = True
            return res
        full, err = ensure_repo(SECRETS_REPO, True, "服务器密钥与数据库加密备份（AES-256）")
        if err:
            res["error"] = err
            return res
        res["repo"] = full
        repo_dir = os.path.join(WORK, "secrets-repo")
        os.makedirs(WORK, exist_ok=True)
        if not os.path.isdir(os.path.join(repo_dir, ".git")):
            shutil.rmtree(repo_dir, ignore_errors=True)
            c, o, err = github_git(["clone", "--quiet", "https://github.com/%s.git" % full, repo_dir])
            if c != 0:
                res["error"] = "clone 失败: " + (err or o)[:300]
                return res
        git(repo_dir, "config user.name " + shlex.quote("server-autobackup"))
        git(repo_dir, "config user.email " + shlex.quote("autobackup@local"))
        git(repo_dir, "remote set-url origin " + shlex.quote(
            "https://github.com/%s.git" % full))
        c, o, err = github_git(["pull", "--rebase", "--autostash", "origin", "main"], cwd=repo_dir, timeout=300)
        if c != 0:
            res["error"] = "pull failed: " + (err or o)[:300]
            return res
        dst_dir = os.path.join(repo_dir, "vault")
        os.makedirs(dst_dir, exist_ok=True)
        shutil.copy2(enc_path, os.path.join(dst_dir, enc_name))
        if write_readme:
            with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as f:
                f.write(secrets_readme(note))
        olds = sorted([x for x in os.listdir(dst_dir) if x.endswith(".enc")])
        removed = []
        if retention and len(olds) > int(retention):
            for x in olds[:len(olds) - int(retention)]:
                os.remove(os.path.join(dst_dir, x))
                removed.append(x)
        res["removed"] = removed
        msg = "secrets backup %s (%d files)" % (ts, res.get("file_count") or len(res["files"]))
        # 单提交历史：每次用孤儿分支重建再强推。仓库里只留最近 N 个包，
        # 不会被"每天一个 18MB 全量包"的历史撑爆（否则一个月就 500MB+）。
        br = "squash-%s" % ts
        git(repo_dir, "checkout -q --orphan " + shlex.quote(br))
        git(repo_dir, "add -f -A")  # 强制添加：这些文件本来就在各类 .gitignore 里
        c, o, err = git(repo_dir, "commit -q -m " + shlex.quote(msg))
        if c != 0:
            res["commit_note"] = (err or o)[:200]
        c, o, err = github_git(["push", "-f", "-u", "origin", "HEAD:main"], cwd=repo_dir, timeout=900)
        if c == 0:
            git(repo_dir, "branch -q -D main")
            git(repo_dir, "branch -q -m main")
            git(repo_dir, "branch -q --set-upstream-to=origin/main main")
            res["history"] = "squashed"
        if c != 0:
            res["error"] = "push failed: " + (err or o)[:300]
            return res
        res["ok"] = True
        res["url"] = "https://github.com/" + full
        log("secrets-backup ok files=%d size=%sKB removed=%s" % (len(res["files"]), res.get("size_kb"), removed))
        return res
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def _build_snapshot_assets(tag, with_sources=True, include_secrets=True):
    """生成快照附件（源码 tar.gz + 最新加密包）"""
    tmp = tempfile.mkdtemp(prefix="snaprel-")
    assets = []
    body = ["# 服务器快照 " + tag, "", "生成时间：" + time.strftime("%Y-%m-%d %H:%M:%S"), ""]
    if with_sources:
        body.append("## 源码包（git archive，只含已备份的受管文件）")
        for e in load_projects():
            pp = e.get("path")
            nm = e.get("name") or os.path.basename((pp or "").rstrip("/"))
            if not pp or not os.path.exists(os.path.join(pp, ".git")):
                continue
            out = os.path.join(tmp, "%s-%s.tar.gz" % (nm, tag))
            c, o, err2 = git(pp, "archive --format=tar.gz -o %s HEAD" % shlex.quote(out), timeout=900)
            if c == 0 and os.path.exists(out):
                assets.append(out)
                sha = git(pp, "rev-parse --short HEAD")[1].strip()
                body.append("- %s（%s，%d KB）" % (nm, sha, os.path.getsize(out) // 1024))
            else:
                body.append("- %s: 打包失败" % nm)
    if include_secrets:
        for cand in (os.path.join(WORK, "secrets-repo", "vault"), os.path.join(WORK, "gl-secrets-repo", "vault")):
            if os.path.isdir(cand):
                encs = sorted(glob.glob(os.path.join(cand, "*.enc")))
                if encs:
                    assets.append(encs[-1])
                    body.append("")
                    body.append("## 加密密钥包")
                    body.append("- `%s`（openssl 解密，口令不在任何仓库里）" % os.path.basename(encs[-1]))
                    break
    body += ["", "由服务器自动生成。"]
    return tmp, assets, body

def _snapshot_release_github(retention=8, tag=None, dry=False, include_secrets=True, with_sources=True, keep_tmp=False, collect_only=False):
    res = {"ok": False, "assets": []}
    tag = tag or ("snapshot-" + time.strftime("%G-W%V"))
    res["tag"] = tag
    tmp, assets, body = _build_snapshot_assets(tag, with_sources, include_secrets)
    res["_tmp"] = tmp
    res["_assets"] = assets
    res["_body"] = NL.join(body)
    try:
        if dry:
            res["ok"] = True
            res["dry_run"] = True
            res["would_upload"] = [os.path.basename(a) for a in assets]
            return res
        if collect_only:
            res["ok"] = True
            res["collect_only"] = True
            return res
        full, err = ensure_repo(SNAPSHOT_REPO, True, "服务器项目快照发布（源码 + 加密密钥包）")
        if err:
            res["error"] = err
            return res
        res["repo"] = full
        ex = api("GET", "/repos/%s/releases/tags/%s" % (full, tag))
        if ex["ok"]:
            res["ok"] = True
            res["skipped"] = "tag 已存在"
            res["release_url"] = (ex.get("data") or {}).get("html_url")
            return res
        cr = api("POST", "/repos/%s/releases" % full, {"tag_name": tag, "name": tag, "body": NL.join(body), "draft": False, "prerelease": True, "target_commitish": "main"})
        if not cr["ok"]:
            res["error"] = "建 release 失败: %s" % cr.get("error")
            return res
        rid = (cr.get("data") or {}).get("id")
        res["release_url"] = (cr.get("data") or {}).get("html_url")
        for a in assets:
            nm = os.path.basename(a)
            try:
                data = open(a, "rb").read()
            except Exception as e:
                res.setdefault("upload_errors", []).append("%s: %s" % (nm, e))
                continue
            up = api("POST", "https://uploads.github.com/repos/%s/releases/%s/assets?name=%s" % (full, rid, nm), raw_body=data, ctype="application/gzip", timeout=900)
            if not up["ok"]:
                res.setdefault("upload_errors", []).append("%s: %s" % (nm, up.get("error")))
        res["uploaded"] = [os.path.basename(a) for a in assets]
        rl = api("GET", "/repos/%s/releases" % full, timeout=180)
        if rl["ok"] and isinstance(rl.get("data"), list):
            snaps = [x for x in rl["data"] if str(x.get("tag_name") or "").startswith("snapshot-")]
            snaps.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
            for old in snaps[int(retention):]:
                api("DELETE", "/repos/%s/releases/%s" % (full, old["id"]))
                api("DELETE", "/repos/%s/git/refs/tags/%s" % (full, old["tag_name"]))
                res.setdefault("pruned", []).append(old["tag_name"])
        res["ok"] = True
        log("snapshot-release(github) ok tag=%s assets=%d" % (tag, len(res["uploaded"])))
        return res
    finally:
        if not keep_tmp:
            shutil.rmtree(tmp, ignore_errors=True)

def status():
    out = {"ok": True, "secrets": {}, "snapshots": {}, "passphrase_file": KEY_FILE,
           "passphrase_exists": os.path.exists(KEY_FILE)}
    login = me()
    if not login:
        out["ok"] = False
        out["error"] = "github token 不可用（可能限流）"
        return out
    sf = "%s/%s" % (login, SECRETS_REPO)
    r = api("GET", "/repos/%s/contents/vault" % sf)
    if r["ok"] and isinstance(r.get("data"), list):
        files = [x for x in r["data"] if x.get("name", "").endswith(".enc")]
        out["secrets"] = {"repo": sf, "count": len(files),
                          "latest": max([x["name"] for x in files], default=None),
                          "total_kb": round(sum([x.get("size") or 0 for x in files]) / 1024.0, 1)}
    else:
        out["secrets"] = {"repo": sf, "count": 0, "note": r.get("error") or "尚未初始化"}
    pf = "%s/%s" % (login, SNAPSHOT_REPO)
    r2 = api("GET", "/repos/%s/releases" % pf, timeout=180)
    if r2["ok"] and isinstance(r2.get("data"), list):
        snaps = [x for x in r2["data"] if str(x.get("tag_name") or "").startswith("snapshot-")]
        snaps.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        out["snapshots"] = {"repo": pf, "count": len(snaps),
                            "latest": snaps[0]["tag_name"] if snaps else None,
                            "latest_url": snaps[0]["html_url"] if snaps else None,
                            "tags": [x["tag_name"] for x in snaps[:10]]}
    else:
        out["snapshots"] = {"repo": pf, "count": 0, "note": r2.get("error") or "尚未初始化"}
    return out


def main(argv):
    cmd = (argv[0] if argv else "status").lower()
    if cmd in ("secrets", "secrets-backup"):
        r = secrets_backup(retention=int(argv[1]) if len(argv) > 1 else 21, force=("--force" in argv))
    elif cmd in ("snapshot", "snapshot-release", "release"):
        r = snapshot_release(retention=int(argv[1]) if len(argv) > 1 else 8)
    elif cmd == "status":
        r = status()
    else:
        print("usage: backup_jobs.py [secrets|snapshot|status] [retention]")
        return 2
    print(json.dumps(r, ensure_ascii=False))
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    import sys
    sys.exit(main(sys.argv[1:]))


def _archive_age(names):
    stamps = []
    for nm in names:
        try:
            ts = nm.replace("srv-", "").replace(".tar.gz.enc", "")
            stamps.append(time.mktime(time.strptime(ts, "%Y%m%d-%H%M")))
        except Exception:
            continue
    if not stamps:
        return None
    return (time.time() - max(stamps)) / 3600.0

def _gh_latest_age():
    try:
        login = me()
        if not login:
            return None
        r = api("GET", "/repos/%s/%s/contents/vault" % (login, SECRETS_REPO))
        if not (r.get("ok") and isinstance(r.get("data"), list)):
            return None
        return _archive_age([x["name"] for x in r["data"] if str(x.get("name", "")).endswith(".enc")])
    except Exception:
        return None

def _gl_latest_age():
    try:
        import backup_gitlab as bg
        from urllib.parse import quote
        ns = bg.gl_namespace()
        if not ns:
            return None
        r = bg.gl_api("GET", "/projects/%s/repository/tree" % quote("%s/%s" % (ns, SECRETS_REPO), safe=""), query={"path": "vault", "per_page": "100"})
        if not (r.get("ok") and isinstance(r.get("data"), list)):
            return None
        return _archive_age([x["name"] for x in r["data"] if str(x.get("name", "")).endswith(".enc")])
    except Exception:
        return None

def secrets_backup(retention=3, dry=False, include_system=True, note=None, force=False, min_interval_hours=20, write_readme=True, remotes=("github", "gitlab")):
    """双目的地：先本机采集+加密一次，再分别推到 GitHub 与 GitLab"""
    want_gh = "github" in remotes
    want_gl = "gitlab" in remotes
    if not force and not dry and min_interval_hours:
        a = _gh_latest_age() if want_gh else None
        b = _gl_latest_age() if want_gl else None
        need = (int(want_gh) + int(want_gl)) > len([x for x in (a, b) if x is not None])
        if not need and a is not None and b is not None:
            need = max(a, b) >= float(min_interval_hours)
        if not need:
            return {"ok": True, "skipped": "两侧备份都未到 %s 小时间隔" % min_interval_hours,
                    "github_age_h": a, "gitlab_age_h": b}
    gh = _secrets_backup_github(retention=retention, dry=dry, include_system=include_system, note=note, force=True,
                                min_interval_hours=0, write_readme=write_readme,
                                keep_tmp=(want_gl and not dry), collect_only=(not want_gh)) if (want_gh or want_gl) else None
    out = {"ok": False, "github": gh, "gitlab": None}
    enc = (gh or {}).get("_enc") or ""
    tmp = (gh or {}).get("_tmp") or ""
    if want_gl and enc and os.path.isfile(enc) and not dry:
        try:
            import backup_gitlab as bg
            rt = secrets_readme(note) if write_readme else None
            out["gitlab"] = bg.gl_push_archive(enc, os.path.basename(enc), (gh or {}).get("file_count") or 0,
                                            retention=retention, write_readme=write_readme, readme_text=rt,
                                            ts=(gh or {}).get("archive") or "")
        except Exception as ex:
            out["gitlab"] = {"ok": False, "error": str(ex)}
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    if gh is not None:
        gh.pop("_tmp", None)
        gh.pop("_enc", None)
    out["ok"] = bool((gh or {}).get("ok")) or bool((out.get("gitlab") or {}).get("ok"))
    return out

def snapshot_release(retention=8, tag=None, dry=False, include_secrets=True, with_sources=True, remotes=("github", "gitlab")):
    """双目的地快照发布"""
    want_gh = "github" in remotes
    want_gl = "gitlab" in remotes
    gh = _snapshot_release_github(retention=retention, tag=tag, dry=dry, include_secrets=include_secrets,
                                  with_sources=with_sources, keep_tmp=(want_gl and not dry),
                                  collect_only=(not want_gh)) if (want_gh or want_gl) else None
    out = {"ok": False, "github": gh, "gitlab": None, "tag": (gh or {}).get("tag") or tag}
    tmp = (gh or {}).get("_tmp") or ""
    if want_gl and (gh or {}).get("_assets") and not dry:
        try:
            import backup_gitlab as bg
            out["gitlab"] = bg.snapshot_release_gitlab((gh or {}).get("_assets") or [], (gh or {}).get("_body") or "", out["tag"], retention=retention)
        except Exception as ex:
            out["gitlab"] = {"ok": False, "error": str(ex)}
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)
    if gh is not None:
        gh.pop("_tmp", None)
        gh.pop("_assets", None)
        gh.pop("_body", None)
    out["ok"] = bool((gh or {}).get("ok")) or bool((out.get("gitlab") or {}).get("ok"))
    return out
