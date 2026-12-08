# -*- coding: utf-8 -*-
"""临时 git 仓库模式（ephemeral git）

目标：服务器上不留 .git，历史只存在 GitHub。

工作流：
  1. git clone --depth 1 <远端> /tmp/gsgit/<name>-<ts>   （只取最新一次提交）
  2. GIT_DIR=<临时目录>/.git   GIT_WORK_TREE=<项目真实路径>
  3. add -A → 过滤超大文件 → commit → push
  4. 删除 /tmp/gsgit/<name>-<ts>

只要项目目录下没有 .git，且配置 ephemeral_git=true，就自动走这里。
如果项目目录下已经有 .git（还没迁移的项目），调用方会退回原来的本地仓库逻辑。

注意：clone --depth 1 之后 HEAD 就等于远端 HEAD，push 天然是 fast-forward；
只有「clone 之后远端又被别人推了」才会分叉，这时用 merge -s ours 保住现网内容。
"""
import os
import shlex
import shutil
import subprocess
import time

GS_EPHEMERAL_ROOT = "/tmp/gsgit"


def _sh(s):
    return shlex.quote(s)


def _clean_name(nm):
    nm = (nm or "").strip().replace(" ", "-")
    out = "".join([c if (c.isalnum() or c in "._-") else "-" for c in nm])
    return out.strip("-.") or "server-project"


def _run(cmd, gitdir=None, worktree=None, timeout=600):
    env = dict(os.environ)
    env["HOME"] = env.get("HOME") or "/root"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "/bin/true"
    env.setdefault("GIT_HTTP_LOW_SPEED_LIMIT", "1000")
    env.setdefault("GIT_HTTP_LOW_SPEED_TIME", "30")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")
    if gitdir:
        env["GIT_DIR"] = gitdir
    if worktree:
        env["GIT_WORK_TREE"] = worktree
    try:
        p = subprocess.Popen(cmd, shell=True, env=env, stdout=subprocess.PIPE,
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


def _git(worktree, gitdir, args, timeout=600):
    cmd = "git -c safe.directory=* -C %s %s" % (_sh(worktree), args)
    return _run(cmd, gitdir=gitdir, worktree=worktree, timeout=timeout)


def _mk_tmp(name):
    os.makedirs(GS_EPHEMERAL_ROOT, exist_ok=True)
    tag = "%s-%d-%d" % (_clean_name(name), os.getpid(), int(time.time() * 1000) % 1000000)
    d = os.path.join(GS_EPHEMERAL_ROOT, tag)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    return d


def _prune_tmp(max_age_min=15):
    """清理跑崩后残留的临时仓库"""
    try:
        now = time.time()
        for n in os.listdir(GS_EPHEMERAL_ROOT):
            p = os.path.join(GS_EPHEMERAL_ROOT, n)
            try:
                if now - os.path.getmtime(p) > max_age_min * 60:
                    shutil.rmtree(p, ignore_errors=True)
            except Exception:
                pass
    except Exception:
        pass


def eg_sync(worktree, full_repo, entry, cfg, name, message=None, force=False, dry=False):
    """用临时仓库把 worktree 推到 full_repo。返回结果字典。"""
    res = {"ephemeral": True}
    worktree = os.path.abspath(worktree)
    branch = (entry.get("branch") or cfg.get("branch") or "main").strip()
    url = "https://github.com/%s.git" % full_repo
    maxmb = float(entry.get("max_file_mb") or cfg.get("max_file_mb") or 10)

    _prune_tmp()
    tmp = _mk_tmp(name)
    gitdir = os.path.join(tmp, ".git")

    try:
        # 1) 浅克隆远端最新一次提交
        c, o, e = _run("git clone -q --depth 1 --branch %s %s %s"
                       % (_sh(branch), _sh(url), _sh(tmp)), timeout=600)
        if c != 0:
            # 分支名不对或空仓库 → 退回默认分支再试
            c2, o2, e2 = _run("git clone -q --depth 1 %s %s" % (_sh(url), _sh(tmp)), timeout=600)
            if c2 != 0:
                # 远端是空仓库 / 全新仓库：本地初始化
                shutil.rmtree(tmp, ignore_errors=True)
                os.makedirs(tmp, exist_ok=True)
                gitdir = os.path.join(tmp, ".git")
                c3, o3, e3 = _run("git init -q -b %s %s" % (_sh(branch), _sh(tmp)), timeout=120)
                if c3 != 0:
                    _run("git init -q %s" % _sh(tmp), timeout=120)
                _run("git -C %s remote add origin %s" % (_sh(tmp), _sh(url)), timeout=60)
                res["inited"] = True

        if not os.path.isdir(gitdir):
            res.update({"ok": False, "error": "临时仓库创建失败: " + (e or o)[:300]})
            return res

        _git(worktree, gitdir, "config user.name %s"
             % _sh(cfg.get("user_name") or "server-autobackup"), timeout=60)
        _git(worktree, gitdir, "config user.email %s"
             % _sh(cfg.get("user_email") or "autobackup@local"), timeout=60)
        _git(worktree, gitdir, "config core.autocrlf false", timeout=60)

        # 2) 暂存工作区全部文件
        c, o, e = _git(worktree, gitdir, "add -A", timeout=900)
        if c != 0:
            res.update({"ok": False, "error": "git add 失败: " + (e or o)[:400]})
            return res

        # 已被 .gitignore 排除、却还留在索引里的文件 → 主动撤出
        c_ig, o_ig, _ = _git(worktree, gitdir, "ls-files -ci --exclude-standard", timeout=120)
        unignored = []
        if c_ig == 0 and o_ig.strip():
            for f in o_ig.splitlines():
                f = f.strip()
                if not f:
                    continue
                if _git(worktree, gitdir, "rm --cached --quiet -- %s" % _sh(f), timeout=60)[0] == 0:
                    unignored.append(f)
        if unignored:
            res["unstaged_ignored"] = unignored[:15]
            res["unstaged_ignored_count"] = len(unignored)

        # 3) 超大文件撤出（GitHub 单文件 100MB 硬上限，这里按配置的 max_file_mb 卡）
        c, o, e = _git(worktree, gitdir, "diff --cached --name-only", timeout=120)
        staged = [x for x in o.splitlines() if x.strip()]
        big = []
        for f in staged:
            try:
                s = os.path.getsize(os.path.join(worktree, f))
            except Exception:
                continue
            if s > maxmb * 1048576:
                big.append(f)
        for f in big:
            _git(worktree, gitdir, "reset -q -- %s" % _sh(f), timeout=60)
        if big:
            res["skipped_large"] = big[:15]
            res["skipped_large_count"] = len(big)

        # 4) 提交
        c, o, e = _git(worktree, gitdir, "diff --cached --quiet", timeout=120)
        if c == 0:
            res["changed"] = 0
            res["commit"] = None
        else:
            msg = message or ("autosync: %s @ %s" % (name, time.strftime("%Y-%m-%d %H:%M:%S")))
            c, o, e = _git(worktree, gitdir, "commit -q -m %s" % _sh(msg), timeout=900)
            if c != 0:
                res.update({"ok": False, "error": "commit 失败: " + (e or o)[:400]})
                return res
            res["changed"] = len(staged)
            res["commit"] = _git(worktree, gitdir, "rev-parse --short HEAD", timeout=60)[1].strip()

        if dry:
            res.update({"ok": True, "dry_run": True})
            return res

        # 5) 推送
        pushcmd = "push -q -u origin %s%s" % (branch, " --force" if (force or entry.get("force")) else "")
        c, o, e = _git(worktree, gitdir, pushcmd, timeout=300)
        if c != 0 and "src refspec" in (e or "") and "does not match any" in (e or ""):
            _cur = _git(worktree, gitdir, "branch --show-current", timeout=60)[1].strip()
            if _cur and _cur != branch:
                branch = _cur
                pushcmd = "push -q -u origin %s%s" % (branch, " --force" if (force or entry.get("force")) else "")
                c, o, e = _git(worktree, gitdir, pushcmd, timeout=300)
                if c == 0:
                    res["branch_used"] = branch

        if c != 0:
            # clone 之后远端又被推过 → 并历史，内容以现网为准
            c2, o2, e2 = _git(worktree, gitdir, "fetch -q --depth 1 origin %s" % branch, timeout=180)
            if c2 == 0:
                c2, o2, e2 = _git(worktree, gitdir,
                                  "merge -s ours --no-edit --allow-unrelated-histories "
                                  "-m autosync-merge origin/%s" % branch, timeout=180)
            if c2 == 0:
                c3, o3, e3 = _git(worktree, gitdir, pushcmd, timeout=300)
                if c3 == 0:
                    res["rebase_recovered"] = True
                    c = 0
                else:
                    res.update({"ok": False, "pushed": False, "error": "push 失败: " + (e3 or o3)[:400]})
                    return res
            else:
                res.update({"ok": False, "pushed": False, "error": "push 失败: " + (e or o)[:400]})
                return res

        if res.get("changed") == 0 and res.get("commit") is None:
            res["pushed"] = False
            res["up_to_date"] = True
        else:
            res["pushed"] = True
        res["ok"] = True
        return res

    finally:
        # 6) 临时仓库立刻销毁 —— 服务器上不留 .git
        shutil.rmtree(tmp, ignore_errors=True)
