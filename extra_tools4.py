'''ssh-mcp 扩展工具集 · 第四批（2026-10-11）

补齐备份闭环缺的另一半——此前只能备份，不能还原：
  - ssh_rollback  文件级回滚：list / restore / prune
  - ssh_restore   项目级恢复：list / inspect / extract

安全约定：还原类动作默认只演练，需 confirm=true；
还原前自动给被覆盖的对象留一份 .pre-rollback-<ts> 快照。
纯标准库实现，可独立加载。
'''

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.request
import urllib.error

MAX_OUT = 120000
SECRETS_KEY = '/opt/ssh-mcp/.secrets_key'
GH_TOKEN_FILE = '/opt/gh-mcp/gh_token'
BACKUP_REPO = 'lszyk26/server-secrets-backup'
LOCAL_BACKUP_DIR = '/opt/backup'


def _cut(s, n=MAX_OUT):
    s = s or ''
    return s if len(s) <= n else s[:n] + '\n...[truncated %d bytes]' % (len(s) - n)


def _q(s):
    return shlex.quote('' if s is None else str(s))


def _run(cmd, timeout=120, cwd=None):
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, timeout=timeout, cwd=cwd)
        return (p.returncode,
                _cut(p.stdout.decode('utf-8', 'replace')),
                _cut(p.stderr.decode('utf-8', 'replace')))
    except subprocess.TimeoutExpired as e:
        o = e.stdout.decode('utf-8', 'replace') if isinstance(e.stdout, bytes) else (e.stdout or '')
        return 124, _cut(o), 'TIMEOUT after %ss' % timeout
    except Exception as e:
        return 1, '', str(e)


def _flag(a, key, default=False):
    v = a.get(key, default)
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on', 'y', 't')


def _int(a, key, default, lo=None, hi=None):
    try:
        v = int(a.get(key, default))
    except Exception:
        v = default
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


def _str(a, key, default=''):
    v = a.get(key, default)
    return default if v is None else str(v).strip()


def _ts():
    return time.strftime('%Y%m%d%H%M%S')


def _fmt(ts):
    try:
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(float(ts)))
    except Exception:
        return None


def _human(n):
    try:
        n = float(n)
    except Exception:
        return str(n)
    if n < 1024:
        return '%d B' % int(n)
    n = n / 1024.0
    if n < 1024:
        return '%.1f KB' % n
    n = n / 1024.0
    if n < 1024:
        return '%.1f MB' % n
    return '%.2f GB' % (n / 1024.0)


def _gh_token():
    try:
        t = open(GH_TOKEN_FILE, encoding='utf-8').read().strip()
        return t or None
    except Exception:
        return None


def _gh_get(url, token, timeout=120):
    req = urllib.request.Request(url, headers={
        'Authorization': 'token ' + token,
        'User-Agent': 'ssh-mcp',
        'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()
_TS_RE = re.compile(r'^(.+?)-([0-9]{14})$')


def _split_bak(name):
    i = name.find('.bak')
    if i < 0:
        return (name, '', '')
    head = name[:i]
    rest = name[i + 4:].lstrip('-')
    m = _TS_RE.match(rest)
    if m:
        return (head, m.group(1), m.group(2))
    return (head, rest, '')


def _bak_of(path):
    d = os.path.dirname(path) or '.'
    base = os.path.basename(path)
    out = []
    try:
        for fn in os.listdir(d):
            fp = os.path.join(d, fn)
            if fn.startswith(base + '.bak') and os.path.isfile(fp) and fp != path:
                out.append(fp)
    except Exception:
        pass
    out.sort(key=lambda p: os.stat(p).st_mtime)
    return out


def _entry(fp, target):
    st = os.stat(fp)
    _, tag, bts = _split_bak(os.path.basename(fp))
    return {'target': target, 'backup': fp, 'name': os.path.basename(fp),
            'tag': tag or None, 'backup_ts': bts or None,
            'mtime': _fmt(st.st_mtime), 'size': st.st_size, 'size_h': _human(st.st_size)}


def t_rollback(a):
    action = (_str(a, 'action', 'list') or 'list').lower()
    path = _str(a, 'path')
    if not path:
        return {'ok': False, 'error': '需要 path（目标文件或目录）'}
    path = os.path.abspath(os.path.expanduser(path))
    confirm = _flag(a, 'confirm', False)

    if action == 'list':
        items = []
        if os.path.isdir(path):
            depth = _int(a, 'depth', 3, 1, 10)
            bd = path.rstrip('/').count('/')
            for root, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__', 'venv', '.venv')]
                if (root.rstrip('/').count('/') - bd) >= depth:
                    dirs[:] = []
                for fn in files:
                    if '.bak' in fn:
                        fp = os.path.join(root, fn)
                        items.append(_entry(fp, os.path.join(root, fn.split('.bak')[0])))
        elif os.path.isfile(path):
            for fp in _bak_of(path):
                items.append(_entry(fp, path))
        else:
            return {'ok': False, 'error': 'path 不存在：%s' % path}
        items.sort(key=lambda x: x['mtime'] or '')
        return {'ok': True, 'path': path, 'count': len(items), 'backups': items[-80:]}

    if action == 'restore':
        backup = _str(a, 'backup')
        if backup:
            backup = os.path.abspath(os.path.expanduser(backup))
            if not os.path.isfile(backup):
                return {'ok': False, 'error': '备份文件不存在：%s' % backup}
        else:
            cands = _bak_of(path)
            if not cands:
                return {'ok': False, 'error': '未找到 %s 的备份（*.bak*）' % path}
            backup = cands[-1]
        existed = os.path.isfile(path)
        plan = {'target': path, 'backup': backup, 'backup_mtime': _fmt(os.path.getmtime(backup)),
                'target_exists': existed,
                'target_size': os.path.getsize(path) if existed else None,
                'safety_copy': (path + '.pre-rollback-' + _ts()) if existed else None}
        if not confirm:
            return {'ok': True, 'dry_run': True, 'action': 'restore', 'plan': plan,
                    'note': '确认后加 confirm=true 执行'}
        try:
            if existed:
                shutil.copy2(path, plan['safety_copy'])
            shutil.copy2(backup, path)
        except Exception as e:
            return {'ok': False, 'error': str(e), 'plan': plan}
        st = os.stat(path)
        return {'ok': True, 'restored': True, 'plan': plan,
                'result': {'target': path, 'size': st.st_size, 'mtime': _fmt(st.st_mtime)}}

    if action == 'prune':
        keep = _int(a, 'keep', 5, 0, 1000)
        groups = {}
        if os.path.isdir(path):
            for root, dirs, files in os.walk(path):
                dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules', '__pycache__')]
                for fn in files:
                    if '.bak' in fn:
                        fp = os.path.join(root, fn)
                        groups.setdefault(fp.split('.bak')[0], []).append(fp)
        else:
            groups[path] = _bak_of(path)
        victims = []
        for tgt, lst in groups.items():
            lst.sort(key=lambda p: os.stat(p).st_mtime)
            victims.extend(lst[:-keep] if keep > 0 else lst)
        victims = sorted(set(victims))
        if not confirm:
            return {'ok': True, 'dry_run': True, 'action': 'prune', 'keep': keep,
                    'count': len(victims), 'victims': victims,
                    'note': '确认后加 confirm=true 执行'}
        gone, errs = [], []
        for fp in victims:
            try:
                os.unlink(fp)
                gone.append(fp)
            except Exception as e:
                errs.append({'path': fp, 'error': str(e)})
        return {'ok': True, 'action': 'prune', 'deleted': len(gone), 'deleted_files': gone, 'errors': errs}

    return {'ok': False, 'error': '不支持的 action：%s' % action,
            'actions': ['list', 'restore', 'prune']}
def _vault_names(token):
    data = json.loads(_gh_get('https://api.github.com/repos/%s/contents/vault' % BACKUP_REPO, token))
    return sorted(x.get('name') for x in data if x.get('type') == 'file')


def _fetch_decrypt(fname, token, tmp):
    blob = _gh_get('https://raw.githubusercontent.com/%s/main/vault/%s' % (BACKUP_REPO, fname), token, 600)
    enc = os.path.join(tmp, fname)
    with open(enc, 'wb') as f:
        f.write(blob)
    key = open(SECRETS_KEY, encoding='utf-8').read().strip()
    dec = os.path.join(tmp, 'srv.tar.gz')
    code, out, err = _run('openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in %s -out %s -pass pass:%s'
                          % (_q(enc), _q(dec), _q(key)), 900)
    if code != 0 or not os.path.exists(dec) or os.path.getsize(dec) == 0:
        raise RuntimeError('解密失败：' + (err or out or '')[:300])
    return dec


def _tar_cmd(archive, mode):
    if archive.endswith('.zst'):
        return 'tar --zstd -%sf' % mode
    if archive.endswith(('.gz', '.tgz')):
        return 'tar -%szf' % mode
    return 'tar -%sf' % mode


def _pick_local(fname):
    if fname:
        p = fname if os.path.isabs(fname) else os.path.join(LOCAL_BACKUP_DIR, fname)
        return p if os.path.exists(p) else None
    cands = []
    if os.path.isdir(LOCAL_BACKUP_DIR):
        for fn in sorted(os.listdir(LOCAL_BACKUP_DIR)):
            fp = os.path.join(LOCAL_BACKUP_DIR, fn)
            if os.path.isfile(fp):
                cands.append(fp)
    return cands[-1] if cands else None


def t_restore(a):
    action = (_str(a, 'action', 'list') or 'list').lower()
    source = (_str(a, 'source', 'github') or 'github').lower()
    token = _gh_token()

    if action == 'list':
        out = {'ok': True, 'github': None, 'local': None}
        if token:
            try:
                names = _vault_names(token)
                out['github'] = {'repo': BACKUP_REPO, 'count': len(names),
                                 'latest': names[-1] if names else None, 'vault': names}
            except Exception as e:
                out['github'] = {'repo': BACKUP_REPO, 'error': str(e)}
        else:
            out['github'] = {'repo': BACKUP_REPO, 'error': '缺少 GitHub token'}
        items = []
        if os.path.isdir(LOCAL_BACKUP_DIR):
            for fn in sorted(os.listdir(LOCAL_BACKUP_DIR)):
                fp = os.path.join(LOCAL_BACKUP_DIR, fn)
                if os.path.isfile(fp):
                    st = os.stat(fp)
                    items.append({'name': fn, 'size': st.st_size, 'size_h': _human(st.st_size),
                                  'mtime': _fmt(st.st_mtime)})
        out['local'] = {'dir': LOCAL_BACKUP_DIR, 'count': len(items), 'items': items}
        return out

    if action in ('inspect', 'verify'):
        fname = _str(a, 'file')
        only = _str(a, 'only')
        tmp = tempfile.mkdtemp(prefix='rst-')
        try:
            if source == 'local':
                target = _pick_local(fname)
                if not target:
                    return {'ok': False, 'error': '找不到本地备份：%s' % (fname or LOCAL_BACKUP_DIR)}
                code, lst, err = _run(_tar_cmd(target, 't') + ' ' + _q(target) + ' | head -400', 600)
                ent = [x for x in (lst or '').splitlines() if x.strip()]
                if only:
                    ent = [x for x in ent if only in x]
                return {'ok': True, 'source': 'local', 'file': target, 'entries': len(ent), 'listing': ent[:200]}
            if not token:
                return {'ok': False, 'error': '缺少 GitHub token'}
            if not fname:
                names = _vault_names(token)
                if not names:
                    return {'ok': False, 'error': 'vault/ 下没有加密包'}
                fname = names[-1]
            dec = _fetch_decrypt(fname, token, tmp)
            code, lst, err = _run('tar -tzf ' + _q(dec) + ' | head -400', 300)
            ent = [x for x in (lst or '').splitlines() if x.strip()]
            if only:
                ent = [x for x in ent if only in x]
            return {'ok': True, 'source': 'github', 'file': fname, 'decrypt_ok': True,
                    'inner_size': os.path.getsize(dec), 'entries': len(ent), 'listing': ent[:200]}
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    if action == 'extract':
        confirm = _flag(a, 'confirm', False)
        fname = _str(a, 'file')
        only = _str(a, 'only')
        dest = _str(a, 'dest') or ('/tmp/restore-' + _ts())
        dest = os.path.abspath(os.path.expanduser(dest))
        tmp = tempfile.mkdtemp(prefix='rst-')
        archive = None
        try:
            if source == 'local':
                archive = _pick_local(fname)
                if not archive:
                    return {'ok': False, 'error': '找不到本地备份：%s' % (fname or LOCAL_BACKUP_DIR)}
            else:
                if not token:
                    return {'ok': False, 'error': '缺少 GitHub token'}
                if not fname:
                    names = _vault_names(token)
                    if not names:
                        return {'ok': False, 'error': 'vault/ 下没有加密包'}
                    fname = names[-1]
                archive = _fetch_decrypt(fname, token, tmp)
            code, lst, err = _run(_tar_cmd(archive, 't') + ' ' + _q(archive) + ' | head -400', 600)
            ent = [x for x in (lst or '').splitlines() if x.strip()]
            if only:
                ent = [x for x in ent if only in x]
            plan = {'source': source, 'archive': fname or archive, 'dest': dest,
                    'only': only or None, 'will_extract': len(ent)}
            if not confirm:
                return {'ok': True, 'dry_run': True, 'action': 'extract', 'plan': plan,
                        'preview': ent[:80], 'note': '确认后加 confirm=true 执行'}
            if not os.path.isdir(dest):
                os.makedirs(dest, exist_ok=True)
            cmd = _tar_cmd(archive, 'x') + ' ' + _q(archive) + ' -C ' + _q(dest)
            if only:
                cmd += ' ' + _q(only)
            code, out, err = _run(cmd, 1800)
            if code != 0:
                return {'ok': False, 'error': (err or out or 'tar 解包失败')[:500], 'plan': plan}
            got = []
            for root, dirs, files in os.walk(dest):
                for fn in files:
                    got.append(os.path.join(root, fn))
                    if len(got) >= 300:
                        break
            return {'ok': True, 'extracted': True, 'plan': plan, 'files': len(got),
                    'sample': got[:80], 'stdout': (out or '')[:300]}
        except Exception as e:
            return {'ok': False, 'error': str(e)}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return {'ok': False, 'error': '不支持的 action：%s' % action,
            'actions': ['list', 'inspect', 'extract']}

EXTRA_TOOLS = [
    ('ssh_rollback',
     '文件级回滚：list（列出文件/目录下的 .bak* 备份）/ restore（还原到最新或指定备份，需 confirm=true，'
     '还原前自动留 .pre-rollback 快照）/ prune（清理旧备份，保留最近 N 个，需 confirm）',
     {'action': 'str', 'path': 'str', 'backup': 'str', 'keep': 'int', 'depth': 'int',
      'recursive': 'bool', 'confirm': 'bool', 'force': 'bool'}, t_rollback),
    ('ssh_restore',
     '项目级恢复：list（列 GitHub 加密包 + 本地 /opt/backup 冷备）/ inspect（解密列出包内清单，不落地）/ '
     'extract（解出到 dest，默认 /tmp/restore-<ts>，可 only 过滤；需 confirm=true）',
     {'action': 'str', 'source': 'str', 'file': 'str', 'only': 'str', 'dest': 'str',
      'max': 'int', 'confirm': 'bool'}, t_restore),
]
