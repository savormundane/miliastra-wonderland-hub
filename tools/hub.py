"""Check shared files, stage approved ones and build the asset hub site.

Everything that comes from an issue (text, attachments) is untrusted data. This script only reads it,
never executes it, and the jobs that run it have no write access to the repository.
"""
import argparse
import hashlib
import html
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = 'savormundane/miliastra-wonderland-hub'
PLUGIN_SITE = 'https://savormundane.github.io/miliastra-wonderland-plugin/'
HUB_SITE = 'https://savormundane.github.io/miliastra-wonderland-hub/'
FORM = f'https://github.com/{REPO}/issues/new?template=share.yml'

KINDS = ('GIL 关卡', 'GIA 节点图或资源')
NATIVE = ('.gil', '.gia')
EXTRA = ('.md', '.txt', '.png', '.jpg', '.jpeg')
MAX_ZIP = 25 * 1024 * 1024          # GitHub's attachment limit
MAX_UNPACKED = 200 * 1024 * 1024
MAX_MEMBERS = 20
MAX_IMAGE = 10 * 1024 * 1024
MAX_IMAGES = 4
ZIP_URL = re.compile(r'https://github\.com/user-attachments/files/\d+/[^\s)\]"\'<>]+?\.zip', re.I)
IMAGE_URL = re.compile(r'https://github\.com/user-attachments/assets/[0-9a-f-]{36}', re.I)
MARKER = 'hub-report'
OFFICIAL = 'official-'               # assets/official-<n>/: official templates added by a maintainer, not shared through issues


class Refused(Exception):
    """A problem the sharer can fix by editing the issue."""


def sha(data):
    return hashlib.sha256(data).hexdigest()


# ---------- issue form ----------

def parse_form(body):
    """Split an issue-form body into {heading: value}. Empty answers become ''."""
    fields, current, lines = {}, None, []
    for line in (body or '').replace('\r\n', '\n').split('\n'):
        heading = re.match(r'^###\s+(.+?)\s*$', line)
        if heading:
            if current is not None:
                fields[current] = '\n'.join(lines).strip()
            current, lines = heading.group(1), []
        elif current is not None:
            lines.append(line)
    if current is not None:
        fields[current] = '\n'.join(lines).strip()
    return {k: ('' if v == '_No response_' else v) for k, v in fields.items()}


def read_submission(body, login):
    form = parse_form(body)
    problems = []
    name = form.get('作品名称', '').strip()
    kind = form.get('类型', '').strip()
    if not name:
        problems.append('请填写作品名称。')
    elif len(name) > 40:
        problems.append('作品名称请控制在 40 字以内。')
    if kind not in KINDS:
        problems.append('请在「类型」里选择 GIL 关卡或 GIA 节点图或资源。')
    if not form.get('简介', '').strip():
        problems.append('请用一两句话介绍这个作品。')
    zips = sorted(set(ZIP_URL.findall(form.get('文件', ''))))
    if len(zips) != 1:
        problems.append('请在「文件」里上传且只上传一个 .zip 压缩包（GitHub 不接受直接上传 .gil、.gia）。')
    confirm = form.get('确认', '')
    if len(re.findall(r'^- \[[xX]\]', confirm, re.M)) < 2:
        problems.append('请勾选「确认」里的两项。')
    images = list(dict.fromkeys(IMAGE_URL.findall(form.get('截图', ''))))[:MAX_IMAGES]
    author = form.get('署名', '').strip()[:40] or login
    return {
        'name': name, 'kind': kind, 'version': form.get('千星版本', '').strip()[:20],
        'description': form.get('简介', '').strip()[:2000], 'usage': form.get('用法', '').strip()[:2000],
        'author': author, 'login': login, 'zip_url': zips[0] if len(zips) == 1 else None, 'images': images,
    }, problems


# ---------- files ----------

def download(url, limit):
    request = urllib.request.Request(url, headers={'User-Agent': 'miliastra-wonderland-hub'})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise Refused(f'文件超过 {limit // 1024 // 1024} MB。')
    return data


def safe_members(data):
    """Return [(name, bytes)] for the files in a zip, refusing anything unsafe or unexpected."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Refused('压缩包打不开，请重新打包成 .zip。')
    members, total = [], 0
    infos = [i for i in archive.infolist() if not i.is_dir()]
    if len(infos) > MAX_MEMBERS:
        raise Refused(f'压缩包里文件太多，最多 {MAX_MEMBERS} 个。')
    for info in infos:
        name = info.filename.replace('\\', '/')
        parts = [p for p in name.split('/') if p]
        if name.startswith('/') or '..' in parts or ':' in name or not parts:
            raise Refused(f'压缩包里有不安全的路径：{name}')
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise Refused(f'压缩包里不能有链接文件：{name}')
        if parts[0] == '__MACOSX' or parts[-1].startswith('.'):
            continue
        suffix = Path(parts[-1]).suffix.lower()
        if suffix not in NATIVE + EXTRA:
            raise Refused(f'不支持的文件类型：{parts[-1]}。只收 .gil、.gia，以及说明用的 .md、.txt 和图片。')
        total += info.file_size
        if total > MAX_UNPACKED:
            raise Refused('解压后超过 200 MB。')
        content = archive.read(info)
        if len(content) != info.file_size:
            raise Refused(f'压缩包里的 {name} 大小不一致。')
        members.append(('/'.join(parts), content))
    if not any(Path(n).suffix.lower() in NATIVE for n, _ in members):
        raise Refused('压缩包里没有 .gil 或 .gia 文件。')
    names = [Path(n).name.lower() for n, _ in members]
    if len(names) != len(set(names)):
        raise Refused('压缩包里有重名文件，请改名后再打包。')
    return members


def run_plugin(plugin, python, command, path):
    """Run one read-only plugin command. Returns (report or None, short reason when it failed)."""
    plugin, path = Path(plugin).resolve(), Path(path).resolve()   # the plugin runs in its own folder
    result = subprocess.run([python, '-B', str(plugin / 'scripts/qianxing.py'), 'native', command, str(path)],
                            capture_output=True, text=True, timeout=300, cwd=plugin)
    # audit exits 2 when it finds issues but still prints its full report; that is a result, not a crash
    if result.returncode in (0, 2):
        try:
            report = json.loads(result.stdout)
        except json.JSONDecodeError:
            report = None
        if isinstance(report, dict) and (result.returncode == 0 or report.get('status') == 'failed'):
            return report, None
    lines = [l.strip() for l in (result.stderr or result.stdout or '').splitlines() if l.strip()]
    return None, (lines[-1] if lines else f'exit {result.returncode}')[:300].replace(str(path.parent), '')


def inspect_native(plugin, python, name, content, work):
    path = Path(work) / Path(name).name
    path.write_bytes(content)
    row = {'name': Path(name).name, 'size': len(content), 'sha256': sha(content), 'readable': False}
    data, reason = run_plugin(plugin, python, 'inspect', path)
    if reason:
        row['reason'] = reason          # report.json only, for maintainers
    if data:
        graphs = data.get('graphs', [])
        row.update({
            'readable': True,
            'graphs': [{'name': str(g.get('name', ''))[:60], 'nodes': g.get('stored_nodes', 0)} for g in graphs][:50],
            'graph_count': len(graphs),
            'composite_count': len(data.get('composite_graphs', [])),
            'signal_count': data.get('signal_count', 0),
            'structure_count': data.get('structure_count', 0),
            'entity_count': len(data.get('entities', [])),
            'mount_count': len(data.get('mounts', [])),
        })
    audit, _ = run_plugin(plugin, python, 'audit', path)
    if audit:
        largest = (audit.get('limits', {}).get('graph_nodes') or {})
        top = max((g.get('effective_nodes', 0) for g in largest.get('largest', []) if isinstance(g, dict)), default=0)
        row['audit'] = {'status': audit.get('status'), 'issues': len(audit.get('issues', [])),
                        'advisories': len(audit.get('advisories', [])), 'largest_graph': top,
                        'graph_limit': largest.get('max')}
    path.unlink()
    return row


def check(body, login, plugin, python, work):
    submission, problems = read_submission(body, login)
    report = {'status': 'needs_changes', 'problems': problems, 'submission': submission, 'files': []}
    if submission['zip_url']:
        try:
            data = download(submission['zip_url'], MAX_ZIP)
            report['zip'] = {'name': submission['zip_url'].rsplit('/', 1)[-1], 'size': len(data), 'sha256': sha(data)}
            members = safe_members(data)
            Path(work).mkdir(parents=True, exist_ok=True)
            for name, content in members:
                if Path(name).suffix.lower() in NATIVE:
                    report['files'].append(inspect_native(plugin, python, name, content, work))
                else:
                    report['files'].append({'name': Path(name).name, 'size': len(content), 'sha256': sha(content),
                                            'extra': True})
        except Refused as error:
            problems.append(str(error))
        except OSError as error:
            problems.append(f'下载压缩包失败，请稍后编辑一下 Issue 重新检查。（{type(error).__name__}）')
    if not problems:
        report['status'] = 'ok'
    return report


# ---------- report comment ----------

def mb(size):
    return f'{size / 1024 / 1024:.1f} MB' if size >= 1024 * 1024 else f'{max(size, 1) / 1024:.0f} KB'


def cell(text):
    return str(text).replace('|', '\\|').replace('\n', ' ')


def comment(report):
    lines = []
    if report['status'] == 'ok':
        lines += ['## 自动检查：通过', '', '文件读取正常。维护者审核后会打上「通过」标签，作品随后自动上架。']
    else:
        lines += ['## 自动检查：需要修改', '', '请编辑这个 Issue 修正下面的问题，保存后会自动重新检查：', '']
        lines += [f'- {cell(p)}' for p in report['problems']]
    if 'zip' in report:
        z = report['zip']
        lines += ['', f"**压缩包** `{cell(z['name'])}` · {mb(z['size'])} · SHA-256 `{z['sha256'][:12]}…`"]
    native = [f for f in report['files'] if not f.get('extra')]
    if native:
        lines += ['', '| 文件 | 节点图 | 复合节点 | 信号 | 结构体 | 实体 | 脚本挂载 | 结构审计 |',
                  '| --- | --- | --- | --- | --- | --- | --- | --- |']
        for f in native:
            if not f['readable']:
                lines.append(f"| `{cell(f['name'])}` | 插件暂时读不出 | | | | | | |")
                continue
            audit = f.get('audit')
            state = '未运行' if not audit else ('通过' if audit['status'] == 'passed' else f"{audit['issues']} 处问题")
            lines.append(f"| `{cell(f['name'])}` | {f['graph_count']} | {f['composite_count']} | {f['signal_count']} | "
                         f"{f['structure_count']} | {f['entity_count']} | {f['mount_count']} | {state} |")
        graphs = [(f['name'], g) for f in native if f.get('readable') for g in f['graphs']]
        if graphs:
            shown = '、'.join(f"{cell(g['name']) or '未命名'}（{g['nodes']}）" for _, g in graphs[:20])
            more = f' 等 {len(graphs)} 张' if len(graphs) > 20 else ''
            lines += ['', f'**节点图与节点数**：{shown}{more}']
        unread = [f['name'] for f in native if not f['readable']]
        if unread:
            lines += ['', '插件暂时读不出 ' + '、'.join(f'`{cell(n)}`' for n in unread)
                      + '。可能是新版本或插件还不认识的结构，不影响上架，但详情页会注明「未检查」。']
    extras = [f['name'] for f in report['files'] if f.get('extra')]
    if extras:
        lines += ['', '附带文件：' + '、'.join(f'`{cell(n)}`' for n in extras)]
    if report['status'] == 'ok':
        lines += ['', '维护者审核时请重点看节点图和脚本挂载。']
    marker = {'status': report['status'], 'zip_sha256': report.get('zip', {}).get('sha256')}
    lines += ['', f'<!-- {MARKER} {json.dumps(marker)} -->']
    return '\n'.join(lines) + '\n'


# ---------- staging an approved item ----------

def image_type(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    return None


def stage(body, login, number, reviewed_sha, plugin, python, out):
    """Re-check the issue and write assets/<number>/ into out. Refuse if the file changed after review."""
    work = Path(out) / '.work'
    report = check(body, login, plugin, python, work)
    shutil.rmtree(work, ignore_errors=True)
    if report['status'] != 'ok':
        raise Refused('重新检查没有通过：' + ' '.join(report['problems']))
    if not reviewed_sha or report['zip']['sha256'] != reviewed_sha:
        raise Refused('压缩包和最近一次检查的不一致，可能在审核后被替换。请重新检查后再审核。')
    submission = report['submission']
    item = Path(out) / 'assets' / str(number)
    item.mkdir(parents=True)
    data = download(submission['zip_url'], MAX_ZIP)
    if sha(data) != reviewed_sha:
        raise Refused('下载到的压缩包和检查时不一致。')
    # 只放解出来的文件，不留压缩包：网站和仓库里直接是 .gil / .gia，方便下载和批量读取。
    for name, content in safe_members(data):
        (item / Path(name).name).write_bytes(content)
    shots = []
    for index, url in enumerate(submission['images'], 1):
        try:
            image = download(url, MAX_IMAGE)
        except (Refused, OSError):
            continue
        suffix = image_type(image)
        if suffix:
            (item / f'shot{index}{suffix}').write_bytes(image)
            shots.append(f'shot{index}{suffix}')
    meta = {
        'id': number, 'name': submission['name'], 'kind': submission['kind'], 'version': submission['version'],
        'description': submission['description'], 'usage': submission['usage'], 'author': submission['author'],
        'login': login, 'issue': f'https://github.com/{REPO}/issues/{number}',
        'published': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
        'upload_sha256': reviewed_sha,
        'files': [{**f, 'path': f'assets/{number}/{f["name"]}'} for f in report['files']], 'screenshots': shots, 'verified': 'checked',
    }
    (item / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return meta


def add_official(paths, plugin, python, root=ROOT):
    """Add official level templates from local files as assets/official-<n>/, one item per file, in the given order."""
    assets = Path(root) / 'assets'
    taken = [int(p.name[len(OFFICIAL):]) for p in assets.glob(OFFICIAL + '*') if p.name[len(OFFICIAL):].isdigit()]
    number = max(taken, default=0)
    work = assets.parent / '.work'
    added = []
    for path in map(Path, paths):
        if path.suffix.lower() not in NATIVE:
            raise Refused(f'{path.name} 不是 .gil 或 .gia')
        number += 1
        key = f'{OFFICIAL}{number}'
        work.mkdir(parents=True, exist_ok=True)
        row = inspect_native(plugin, python, path.name, path.read_bytes(), work)
        row.pop('reason', None)
        item = assets / key
        item.mkdir(parents=True)
        shutil.copyfile(path, item / path.name)
        meta = {
            'id': key, 'category': 'official', 'name': path.stem,
            'kind': 'GIL 关卡' if path.suffix.lower() == '.gil' else 'GIA 节点图或资源', 'version': '',
            'description': T['zh']['official_desc'].format(path.stem), 'usage': '', 'author': T['zh']['official_author'],
            'login': '', 'issue': '', 'published': datetime.now(timezone.utc).strftime('%Y-%m-%d'),
            'files': [{**row, 'path': f'assets/{key}/{path.name}'}], 'screenshots': [], 'verified': 'checked',
        }
        (item / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        added.append(meta)
    shutil.rmtree(work, ignore_errors=True)
    return added


def official(meta):
    return meta.get('category') == 'official'


def reviewed_digest(comments):
    """The zip digest from the newest check comment written by the workflow bot."""
    for c in reversed(comments):
        if (c.get('user') or {}).get('login') != 'github-actions[bot]':
            continue
        found = re.search(rf'<!-- {MARKER} (\{{.*?\}}) -->', c.get('body') or '')
        if found:
            marker = json.loads(found.group(1))
            return marker.get('zip_sha256') if marker.get('status') == 'ok' else None
    return None


# ---------- site ----------
# 页头、页脚和配色跟插件网站一致，看起来是插件网站的「资产中心」一栏。中文在根目录，英文在 en/ 下。

CSS = '''
:root{color-scheme:dark;--navy:#181D46;--night:linear-gradient(135deg,#102C5A 0%,#181D46 46%,#381F56 100%);--teal:#2CE0C2;--gold:#FFC341;--bg:light-dark(#ffffff,#0f1530);--ink:light-dark(#181D46,#eceef8);--mut:light-dark(#4f5478,#aab0cf);--line:light-dark(#e1e4f0,#2b3360);--soft:light-dark(#f4f5fb,#19203f);--acc:light-dark(#00806F,var(--teal))}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.75 -apple-system,"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif;overflow-x:clip}
a{color:inherit;text-decoration-color:var(--teal);text-decoration-thickness:2px;text-underline-offset:3px}
a:hover{color:var(--acc)}
a:focus-visible,button:focus-visible,input:focus-visible,textarea:focus-visible,select:focus-visible{outline:3px solid var(--teal);outline-offset:2px}
.w{max-width:1100px;margin:0 auto;padding:0 20px}
.nav{background:var(--navy);color:#fff;border-bottom:1px solid #2b3360}
.nav .w{display:flex;flex-wrap:wrap;column-gap:24px;align-items:center;min-height:60px}
.nav a{text-decoration:none;font-size:15px}.nav .brand{display:flex;gap:10px;align-items:center;font-weight:700;font-size:17px;margin-right:auto;padding:12px 0}
.nav img{width:30px;height:30px}
.links{display:flex;gap:22px;overflow-x:auto;scrollbar-width:none}
.links a{white-space:nowrap;color:#d9dcf0;padding:4px 0;border-bottom:2px solid transparent}
.links a:hover{color:#fff}.links a[aria-current]{color:#fff;border-bottom-color:var(--gold)}
.tools{display:flex;gap:8px;align-items:center}
.tools a,.tools button{display:inline-flex;align-items:center;justify-content:center;min-width:36px;height:32px;padding:0 9px;border-radius:8px;border:1px solid #3a4374;background:none;color:#d9dcf0;font:600 13px/1 inherit;font-family:inherit;cursor:pointer;text-decoration:none}
.tools a:hover,.tools button:hover{color:#fff;border-color:var(--teal)}
.tools .menu{display:none}
.tools svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.btns{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.btn{display:inline-flex;align-items:center;min-height:46px;padding:0 22px;border-radius:10px;background:var(--gold);color:var(--navy);font-weight:700;text-decoration:none;border:0;font-family:inherit;font-size:17px;cursor:pointer}
.btn.ghost{background:transparent;color:#fff;border:1.5px solid var(--teal)}
.btn:hover{color:var(--navy);filter:brightness(1.05)}.btn.ghost:hover{color:#fff;background:rgba(44,224,194,.12)}
main{padding:40px 0 72px}
.doc>*,.intro{max-width:786px}.intro{margin-bottom:28px}.intro .lead{margin-bottom:22px}
.btn.sub{flex-direction:column;justify-content:center;gap:2px;line-height:1.3;padding:7px 22px;text-align:center}.btn small{font-size:12px;font-weight:500;text-wrap:balance}
.page h1{font-size:clamp(28px,4.4vw,42px);line-height:1.2;margin:0 0 14px;text-wrap:balance}
.lead{font-size:18px;color:var(--mut);margin:0 0 20px}
h2{font-size:26px;line-height:1.3;margin:44px 0 14px;text-wrap:balance}
.crumbs{font-size:14px;color:var(--mut);margin-bottom:10px}.crumbs a{color:var(--mut);text-decoration:none}.crumbs a:hover{color:var(--ink);text-decoration:underline}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 22px}
.filters button{font:inherit;font-size:14px;border:1px solid var(--line);background:var(--bg);color:var(--ink);border-radius:999px;padding:4px 14px;min-height:36px;cursor:pointer}
.filters button:hover{border-color:var(--teal)}
.filters button[aria-pressed=true]{background:light-dark(var(--navy),#2b3360);color:#fff;border-color:transparent}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,250px),1fr));gap:18px}
.card{display:flex;flex-direction:column;border:1px solid var(--line);border-radius:14px;overflow:hidden;background:var(--soft);text-decoration:none;color:inherit;transition:transform .15s,border-color .15s}
.card:hover{border-color:var(--gold);transform:translateY(-2px);color:inherit}
.thumb{aspect-ratio:16/9;background:var(--night);display:grid;place-items:center;color:#fff;font-weight:700;font-size:14px;overflow:hidden;padding:0 12px;text-align:center}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.card .in{display:flex;flex-direction:column;gap:4px;padding:14px 16px 16px}.card b{font-size:17px;line-height:1.4;overflow-wrap:anywhere}
.meta{color:var(--mut);font-size:14px;line-height:1.6}
.tag{align-self:flex-start;display:inline-block;font-size:12px;font-weight:700;line-height:1.5;padding:1px 8px;border-radius:999px;background:light-dark(#e3f7f2,#173a3a);color:var(--acc);white-space:nowrap;margin-top:4px}
.group+.group{margin-top:8px}.group h2{margin-top:0}.group .lead{margin:-6px 0 18px;color:var(--mut);font-size:15px}
.empty{border:2px dashed var(--line);border-radius:14px;padding:32px 20px;text-align:center;color:var(--mut)}
.shots{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,240px),1fr));gap:12px;margin:20px 0}
.shots img{width:100%;border-radius:10px;border:1px solid var(--line);display:block}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:12px;margin:16px 0}
table{border-collapse:collapse;width:100%;font-size:15px}
th,td{border-bottom:1px solid var(--line);padding:11px 14px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600;background:var(--soft);white-space:nowrap}tr:last-child td{border-bottom:0}
td:first-child{min-width:8em}
code{font-family:ui-monospace,Consolas,monospace;font-size:.9em;background:var(--soft);padding:1px 5px;border-radius:5px;overflow-wrap:anywhere}
.box{margin:20px 0;padding:16px 20px;border-radius:12px;background:var(--soft);border:1px solid var(--line);font-size:15px}
.box p{margin:0}.box p+p{margin-top:8px}
.steps{margin:8px 0 0;padding-left:1.3em}.steps li{margin:4px 0}
label{display:block;font-weight:600;font-size:15px;margin:18px 0 6px}
label small{font-weight:400;color:var(--mut)}
input,textarea,select{width:100%;font:inherit;font-size:16px;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
textarea{min-height:96px;resize:vertical}
form .btn{margin-top:22px}
.note{font-size:15px;color:var(--mut);border-left:3px solid var(--gold);padding:2px 0 2px 14px;margin:22px 0}
footer{background:var(--navy);color:#c4c8e3;font-size:14px;padding:28px 0}
footer .w{display:flex;flex-wrap:wrap;gap:12px 24px;justify-content:space-between;align-items:baseline}
footer .cols{display:flex;flex-wrap:wrap;gap:10px 28px}footer nav{display:flex;flex-wrap:wrap;gap:4px 8px;color:#7d84b0}footer a{color:#fff}
@media(max-width:700px){.nav .w{column-gap:8px;padding:0 16px}.nav .brand{font-size:15px;gap:8px}.nav img{width:26px;height:26px}.tools{gap:4px}.tools a,.tools button{min-width:32px;padding:0 6px}.tools{order:1}.js .tools .menu{display:inline-flex}.links{order:2;flex-basis:100%;flex-direction:column;gap:0;padding:0 0 10px;overflow:visible}.js .links{display:none}.js .nav.open .links{display:flex}.links a{font-size:15px;padding:11px 2px;border-bottom:0;border-top:1px solid #2b3360}.links a[aria-current]{color:var(--gold)}.intro .btns{display:grid;grid-template-columns:minmax(0,1fr)}.intro .btn{justify-content:center;text-align:center}main{padding:28px 0 56px}h2{font-size:23px}th,td{padding:10px 12px}.box{padding:14px 16px}form .btn{width:100%;justify-content:center}.files thead{display:none}.files tr{display:grid;grid-template-columns:1fr 1fr;padding:12px 14px;border-bottom:1px solid var(--line)}.files tr:last-child{border-bottom:0}.files td{border:0;padding:3px 0;min-width:0}.files td:first-child,.files td.na{grid-column:1/-1}.files td[data-label]::before{content:attr(data-label) ' ';color:var(--mut);font-size:14px}}
@media(max-width:420px){.bx{display:none}}
@media(max-width:340px){.nav .brand img{display:none}}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
'''

JS = '''
// 手机上的菜单按钮：展开或收起导航。没有脚本时导航直接列出来。
(function () {
  var b = document.querySelector('.menu'), nav = document.querySelector('header.nav');
  if (!b || !nav) return;
  b.addEventListener('click', function () {
    var open = !nav.classList.contains('open');
    nav.classList.toggle('open', open); b.setAttribute('aria-expanded', open);
  });
})();
// 首页按类型或类别筛选，筛完没剩作品的类别整栏收起。
(function () {
  var bs = [].slice.call(document.querySelectorAll('.filters button'));
  bs.forEach(function (b) {
    b.addEventListener('click', function () {
      bs.forEach(function (x) { x.setAttribute('aria-pressed', x === b); });
      var k = b.dataset.k;
      document.querySelectorAll('.card').forEach(function (c) { c.hidden = !!k && c.dataset.kind !== k && c.dataset.cat !== k; });
      document.querySelectorAll('.group').forEach(function (g) { g.hidden = !g.querySelector('.card:not([hidden])'); });
    });
  });
})();
// 分享页：把填好的信息带进 GitHub 的分享表单。
(function () {
  var f = document.getElementById('share');
  if (!f) return;
  f.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var p = new URLSearchParams({template: 'share.yml', title: '分享：' + f.elements.name.value.trim()});
    ['name', 'version', 'description', 'usage', 'author'].forEach(function (k) {
      var v = f.elements[k].value.trim(); if (v) p.set(k, v);
    });
    p.set('kind', f.elements.kind.value);
    location.href = f.action + '?' + p.toString();
  });
})();
'''

# 页面绘制前标记脚本可用，手机菜单按钮据此显示。
JS_BOOT = "<script>document.documentElement.classList.add('js');</script>"
MENU_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M4 12h16M4 17h16"/></svg>'
PLUGIN_GH = 'https://github.com/savormundane/miliastra-wonderland-plugin'

# 页头的导航和插件网站完全一样，资产中心是其中一栏。插件网站改导航时，这里也要跟着改。
UI = {
    'zh': dict(
        html_lang='zh-CN', dir='', brand='千星奇域开发插件', site='千星奇域资产中心',
        nav=[('install.html', '安装'), ('tutorials/', '教程'), ('glossary.html', '名词解释'), ('faq.html', '常见问题')],
        hub='资产中心', home='首页', nav_label='主导航', crumbs_label='位置', switch='EN', switch_name='English', switch_lang='en',
        menu='菜单',
        footer='作品由开发者分享，版权归各自作者。下载即表示你会按作者同意的范围使用和修改。插件和资产中心都不是米哈游官方项目。',
        f_hub=('资产中心', '全部作品', '分享作品', '源码'), f_plugin=('插件', '插件网站', '安装', '教程'),
        kinds={k: k for k in KINDS}),
    'en': dict(
        html_lang='en', dir='en/', brand='Miliastra Wonderland<span class="bx"> Plugin</span>', site='Miliastra Wonderland Asset Hub',
        nav=[('install.html', 'Install'), ('tutorials/', 'Tutorials'), ('glossary.html', 'Glossary'), ('faq.html', 'FAQ')],
        hub='Asset Hub', home='Home', nav_label='Main', crumbs_label='Breadcrumb', switch='中文', switch_name='简体中文', switch_lang='zh-CN',
        menu='Menu',
        footer='Works are shared by their developers, who keep the copyright. By downloading, you agree to use and modify them '
               'only as the author allows. Neither the plugin nor the Asset Hub is an official HoYoverse project.',
        f_hub=('Asset Hub', 'All works', 'Share your work', 'Source'), f_plugin=('Plugin', 'Plugin site', 'Install', 'Tutorials'),
        kinds=dict(zip(KINDS, ('GIL level', 'GIA node graph or resource')))),
}


def e(text):
    return html.escape(str(text), quote=True)


def page(lang, path, title, body, description='', current=True):
    """path is relative to the language root, e.g. 'share.html' or 'item/7.html'."""
    u = UI[lang]
    full = u['dir'] + path
    up = '../' * full.count('/')
    home = '../' * path.count('/') or './'
    plugin = PLUGIN_SITE + u['dir']
    other = UI['en' if lang == 'zh' else 'zh']
    switch = up + other['dir'] + (path if path != 'index.html' else '') or './'
    bare = path if path != 'index.html' else ''
    nav = ''.join(f'<a href="{plugin}{h}">{l}</a>' for h, l in u['nav'])
    mark = ' aria-current="page"' if current else ''
    fh, fp = u['f_hub'], u['f_plugin']
    return f'''<!DOCTYPE html>
<html lang="{u['html_lang']}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
{JS_BOOT}
<title>{e(title)}</title><meta name="description" content="{e(description or title)}">
<link rel="canonical" href="{HUB_SITE}{u['dir']}{bare}">
<link rel="alternate" hreflang="zh-CN" href="{HUB_SITE}{bare}"><link rel="alternate" hreflang="en" href="{HUB_SITE}en/{bare}"><link rel="alternate" hreflang="x-default" href="{HUB_SITE}{bare}">
<meta name="theme-color" content="#181D46">
<link rel="icon" href="{PLUGIN_SITE}img/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="{up}style.css"></head><body>
<header class="nav"><div class="w"><a class="brand" href="{plugin}"><img src="{PLUGIN_SITE}img/icon.svg" alt="" width="30" height="30"><span>{u['brand']}</span></a><nav class="links" id="nav-links" aria-label="{u['nav_label']}">{nav}<a href="{home}"{mark}>{u['hub']}</a><a href="{PLUGIN_GH}">GitHub</a></nav><div class="tools"><a class="lang" href="{switch}" hreflang="{u['switch_lang']}" lang="{u['switch_lang']}" title="{u['switch_name']}" aria-label="{u['switch_name']}">{u['switch']}</a><button class="menu" type="button" aria-expanded="false" aria-controls="nav-links" aria-label="{u['menu']}" title="{u['menu']}">{MENU_ICON}</button></div></div></header>
{body}
<footer><div class="w"><span>{u['footer']}</span><div class="cols"><nav aria-label="{fh[0]}"><a href="{home}">{fh[1]}</a> · <a href="{home}share.html">{fh[2]}</a> · <a href="https://github.com/{REPO}">{fh[3]}</a></nav><nav aria-label="{fp[0]}"><a href="{plugin}">{fp[1]}</a> · <a href="{plugin}install.html">{fp[2]}</a> · <a href="{plugin}tutorials/">{fp[3]}</a></nav></div></div></footer>
<script src="{up}site.js" defer></script>
</body></html>
'''


def crumbs(lang, depth, last):
    u = UI[lang]
    up = '../' * depth or './'
    return (f'<nav class="crumbs" aria-label="{u["crumbs_label"]}"><a href="{PLUGIN_SITE}{u["dir"]}">{u["home"]}</a> / '
            f'<a href="{up}">{u["hub"]}</a> / {last}</nav>')


T = {
    'zh': dict(
        checked='自动检查通过', game_version='千星 {}', published='{} 上架', download='下载 {}（{}）', extras='附带文件：',
        unreadable='插件暂时读不出，未检查', usage='用法', how='怎么用',
        how_text='下载后把 GIL 或 GIA 导入千星编辑器。装了<a href="{plugin}">千星奇域开发插件</a>的话，也可以把文件放进工程目录，对 AI 说「参考这个关卡做……」或「检查一下这个节点图」。',
        check='自动检查', cols=('文件', '节点图', '信号', '结构体', '脚本挂载'),
        note='「自动检查通过」只说明插件读得出文件、结构正常，没有在千星里试玩过。使用前请在编辑器里确认。',
        sha='SHA-256：', issue='有问题可以到<a href="{}">原始分享帖</a>留言。', shot='{} 截图 {}',
        all='全部 {}', empty='还没有作品。第一个分享的人会出现在这里。',
        index_title='千星奇域资产中心',
        index_lead='开发者分享的关卡、资产和节点图（GIL、GIA文件）。下载后导入千星编辑器，或者交给装了插件的 AI 参考和改造。',
        index_desc='千星奇域开发者分享的关卡、资产和节点图，可以下载导入编辑器，或交给 AI 参考。', share_btn='分享 GIL、GIA', share_sub='帮插件改进，也帮其他创作者',
        share_h1='分享你的作品', share_title='分享作品',
        share_lead='分享的作品会公开在资产中心，其他开发者可以下载、使用和修改。分享需要一个 GitHub 账号。',
        share_desc='把你的千星奇域关卡、资产和节点图（GIL、GIA文件）分享到资产中心。',
        share_steps=('在下面填好信息，点「去上传」，会打开 GitHub 的分享表单并自动填好。',
                     '把 GIL 或 GIA 打成 .zip，拖进表单，提交。GitHub 只收压缩包，上架后资产中心会直接放出 .gil、.gia。',
                     '提交后会自动检查文件，维护者看过后就会上架。上架前可以随时编辑或关闭。'),
        steps_title='三步分享：', form_note='',
        f_name='作品名称', f_kind='类型', f_version='千星版本', f_version_hint='例如 7.2', f_desc='简介',
        f_desc_hint='这是什么玩法、有什么特别的地方', f_usage='用法', f_usage_hint='例如：把节点图挂到玩家实体上',
        f_author='署名', f_author_note='不填就用 GitHub 用户名', optional='可选', go='去上传',
        direct='也可以直接<a href="{}">打开分享表单</a>。不想公开、只想帮插件改进的分享方式还在准备中。',
        official_h2='原神官方关卡模板', community_h2='社区作品', official_chip='官方',
        official_author='原神官方', official_desc='原神官方关卡模板「{}」。',
        rights='版权归米哈游，千星奇域开发插件和资产中心不拥有版权。'),
    'en': dict(
        checked='Passed automatic check', game_version='Wonderland {}', published='Published {}', download='Download {} ({})', extras='Also included: ',
        unreadable='The plugin cannot read this file yet, so it was not checked', usage='Usage', how='How to use it',
        how_text='Download the GIL or GIA file and import it into the Miliastra Wonderland editor. If you have the <a href="{plugin}">Miliastra Wonderland plugin</a>, you can also put the file in your project folder and ask the AI to "build something based on this level" or "check this node graph".',
        check='Automatic check', cols=('File', 'Node graphs', 'Signals', 'Structs', 'Script mounts'),
        note='"Passed automatic check" only means the plugin can read the file and its structure looks right. Nobody has played it in the game. Check it in the editor before you use it.',
        sha='SHA-256: ', issue='Questions or problems? Comment on the <a href="{}">original share post</a>.', shot='{} screenshot {}',
        all='All {}', empty='Nothing here yet. The first person to share will show up here.',
        index_title='Miliastra Wonderland Asset Hub',
        index_lead='Levels, assets and node graphs (GIL and GIA files) shared by developers. Download them into the Miliastra Wonderland editor, or give them to an AI with the plugin to learn from and adapt.',
        index_desc='Levels, assets and node graphs shared by Miliastra Wonderland developers. Import them into the editor or give them to an AI as a reference.',
        share_btn='Share GIL / GIA', share_sub='Help improve the plugin and other creators',
        share_h1='Share your work', share_title='Share your work',
        share_lead='Shared works are public on the Asset Hub, and other developers can download, use and modify them. You need a GitHub account to share.',
        share_desc='Share your Miliastra Wonderland levels, assets and node graphs (GIL and GIA files) on the Asset Hub.',
        share_steps=('Fill in the details below and select "Go to upload". The GitHub share form opens with your details filled in.',
                     'Zip your GIL or GIA file, drag the .zip into the form and submit it. GitHub only takes archives; once published, the hub serves the .gil or .gia file itself.',
                     'The files are checked automatically, and a maintainer publishes your work after a look. You can edit or close your post at any time before then.'),
        steps_title='Three steps:', form_note='The GitHub form is in Chinese. The details you enter here fill it in for you, in any language.',
        f_name='Title', f_kind='Type', f_version='Miliastra Wonderland version', f_version_hint='For example 7.2', f_desc='Description',
        f_desc_hint='What kind of gameplay it is and what makes it special', f_usage='Usage', f_usage_hint='For example: attach the node graph to the player entity',
        f_author='Credit as', f_author_note='leave empty to use your GitHub username', optional='optional', go='Go to upload',
        direct='You can also <a href="{}">open the share form</a> directly. A private way to share, only to help improve the plugin, is still in the works.',
        official_h2='Official Genshin Impact level templates', community_h2='Community works', official_chip='Official',
        official_author='Genshin Impact (official)', official_desc='The official Genshin Impact level template "{}".',
        rights='Copyright HoYoverse. Neither the Miliastra Wonderland plugin nor the Asset Hub holds any rights.'),
}


def card(meta, lang, depth=0):
    t, u = T[lang], UI[lang]
    up = '../' * depth
    root = '../' * (depth + (lang == 'en'))
    kind = u['kinds'].get(meta['kind'], meta['kind'])
    thumb = (f'<img src="{root}assets/{meta["id"]}/{e(meta["screenshots"][0])}" alt="" loading="lazy">'
             if meta['screenshots'] else e(kind))
    version = t['game_version'].format(e(meta['version'])) + ' · ' if meta['version'] else ''
    cat = 'official' if official(meta) else 'community'
    return (f'<a class="card" href="{up}item/{meta["id"]}.html" data-kind="{e(meta["kind"])}" data-cat="{cat}">'
            f'<div class="thumb">{thumb}</div><div class="in"><b>{e(meta["name"])}</b>'
            f'<span class="meta">{e(kind)} · {version}{e(author(meta, lang))}</span>'
            f'<span class="tag">{t["checked"]}</span></div></a>')


def author(meta, lang):
    return T[lang]['official_author'] if official(meta) else meta['author']


def item_page(meta, lang='zh'):
    t, u = T[lang], UI[lang]
    root = '../' * (1 + (lang == 'en'))
    kind = u['kinds'].get(meta['kind'], meta['kind'])
    shots = ''.join(f'<img src="{root}assets/{meta["id"]}/{e(s)}" alt="{e(t["shot"].format(meta["name"], i))}">'
                    for i, s in enumerate(meta['screenshots'], 1))
    rows = []
    for f in meta['files']:
        if f.get('extra'):
            continue
        if not f['readable']:
            rows.append(f'<tr><td><code>{e(f["name"])}</code></td><td colspan="4" class="na">{t["unreadable"]}</td></tr>')
            continue
        counts = (f['graph_count'], f['signal_count'], f['structure_count'], f['mount_count'])
        rows.append(f'<tr><td><code>{e(f["name"])}</code></td>'
                    + ''.join(f'<td data-label="{c}">{n}</td>' for c, n in zip(t['cols'][1:], counts)) + '</tr>')
    usage = f'<h2>{t["usage"]}</h2><p>{e(meta["usage"])}</p>' if meta['usage'] else ''
    native = [f for f in meta['files'] if not f.get('extra')]
    buttons = ''.join(f'<a class="btn" href="{root}{e(f["path"])}" download>{t["download"].format(e(f["name"]), mb(f["size"]))}</a>'
                      for f in native)
    extras = [f for f in meta['files'] if f.get('extra')]
    sep = '、' if lang == 'zh' else ', '
    also = (f'<p class="meta">{t["extras"]}' + sep.join(f'<a href="{root}{e(f["path"])}">{e(f["name"])}</a>' for f in extras)
            + '</p>' if extras else '')
    digests = ''.join(f'<p>{t["sha"]}<code>{e(f["name"])}</code> <code>{e(f["sha256"])}</code></p>' for f in native)
    version = ' · ' + t['game_version'].format(e(meta['version'])) if meta['version'] else ''
    head = ''.join(f'<th>{c}</th>' for c in t['cols'])
    description = '' if official(meta) else f'<p>{e(meta["description"])}</p>'
    rights = f'<p class="meta">{t["rights"]}</p>' if official(meta) else ''
    issue = f'<p>{t["issue"].format(e(meta["issue"]))}</p>' if meta.get('issue') else ''
    body = f'''<main class="page"><div class="w doc">
{crumbs(lang, 1, e(meta["name"]))}
<h1>{e(meta["name"])}</h1>
<p class="meta">{e(kind)}{version} · {e(author(meta, lang))} · {t["published"].format(e(meta["published"]))}</p>
{description}{rights}
<div class="btns">{buttons}</div>{also}
{f'<div class="shots">{shots}</div>' if shots else ''}
{usage}
<h2>{t["how"]}</h2>
<p>{t["how_text"].format(plugin=PLUGIN_SITE + u["dir"])}</p>
<h2>{t["check"]}</h2>
<div class="scroll"><table class="files"><thead><tr>{head}</tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<div class="box"><p>{t["note"]}</p>{digests}{issue}</div>
</div></main>'''
    summary = t['official_desc'].format(meta['name']) if official(meta) else meta['description']
    return page(lang, f'item/{meta["id"]}.html', f'{meta["name"]} · {u["site"]}', body, summary[:120])


def index_page(items, lang='zh'):
    t, u = T[lang], UI[lang]
    kinds = [k for k in KINDS if any(m['kind'] == k for m in items)]
    chips = ''.join(f'<button type="button" data-k="{e(k)}" aria-pressed="false">{e(u["kinds"][k])}</button>' for k in kinds)
    shipped = [m for m in items if official(m)]
    shared = [m for m in items if not official(m)]
    if shipped:
        chips = f'<button type="button" data-k="official" aria-pressed="false">{t["official_chip"]}</button>' + chips
    cards = lambda group: f'<div class="cards">{"".join(card(m, lang) for m in group)}</div>'
    if shipped:
        grid = (f'<section class="group"><h2>{t["official_h2"]}</h2><p class="lead">{t["rights"]}</p>{cards(shipped)}</section>'
                + (f'<section class="group"><h2>{t["community_h2"]}</h2>{cards(shared)}</section>' if shared else ''))
    else:
        grid = cards(shared) if shared else f'<div class="empty">{t["empty"]}</div>'
    filters = (f'<div class="filters"><button type="button" data-k="" aria-pressed="true">{t["all"].format(len(items))}</button>{chips}</div>'
               if items else '')
    body = f'''<main class="page"><div class="w"><div class="intro">
<nav class="crumbs" aria-label="{u["crumbs_label"]}"><a href="{PLUGIN_SITE}{u["dir"]}">{u["home"]}</a></nav>
<h1>{t["index_title"]}</h1>
<p class="lead">{t["index_lead"]}</p>
<div class="btns"><a class="btn sub" href="share.html"><span>{t["share_btn"]}</span><small>{t["share_sub"]}</small></a></div></div>
{filters}
{grid}
</div></main>'''
    return page(lang, 'index.html', t['index_title'], body, t['index_desc'])


def share_page(lang='zh'):
    t, u = T[lang], UI[lang]
    options = ''.join(f'<option value="{e(k)}">{e(u["kinds"][k])}</option>' for k in KINDS)
    opt = f' <small>（{t["optional"]}）</small>' if lang == 'zh' else f' <small>({t["optional"]})</small>'
    steps = ''.join(f'<li>{s}</li>' for s in t['share_steps'])
    note = f'<p>{t["form_note"]}</p>' if t['form_note'] else ''
    author_note = f' <small>（{t["optional"]}，{t["f_author_note"]}）</small>' if lang == 'zh' else f' <small>({t["optional"]}, {t["f_author_note"]})</small>'
    body = f'''<main class="page"><div class="w doc">
{crumbs(lang, 0, t["share_title"])}
<h1>{t["share_h1"]}</h1>
<p class="lead">{t["share_lead"]}</p>
<div class="box"><p><b>{t["steps_title"]}</b></p><ol class="steps">{steps}</ol>{note}</div>
<form id="share" action="https://github.com/{REPO}/issues/new"><input type="hidden" name="template" value="share.yml">
<label for="name">{t["f_name"]}</label><input id="name" name="name" maxlength="40" required>
<label for="kind">{t["f_kind"]}</label><select id="kind" name="kind">{options}</select>
<label for="version">{t["f_version"]}{opt}</label><input id="version" name="version" placeholder="{e(t["f_version_hint"])}">
<label for="description">{t["f_desc"]}</label><textarea id="description" name="description" required placeholder="{e(t["f_desc_hint"])}"></textarea>
<label for="usage">{t["f_usage"]}{opt}</label><textarea id="usage" name="usage" placeholder="{e(t["f_usage_hint"])}"></textarea>
<label for="author">{t["f_author"]}{author_note}</label><input id="author" name="author" maxlength="40">
<button class="btn" type="submit">{t["go"]}</button>
</form>
<p class="note">{t["direct"].format(e(FORM))}</p>
</div></main>'''
    return page(lang, 'share.html', f'{t["share_title"]} · {u["site"]}', body, t['share_desc'])


def build(out):
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    for d in ('item', 'en/item'):
        (out / d).mkdir(parents=True)
    items = []
    for meta_file in sorted((ROOT / 'assets').glob('*/meta.json')):
        meta = json.loads(meta_file.read_text(encoding='utf-8'))
        items.append(meta)
        shutil.copytree(meta_file.parent, out / 'assets' / str(meta['id']))
        for lang in UI:
            (out / UI[lang]['dir'] / 'item' / f'{meta["id"]}.html').write_text(item_page(meta, lang), encoding='utf-8')
    shared = sorted((m for m in items if not official(m)), key=lambda m: (m['published'], m['id']), reverse=True)
    shipped = sorted((m for m in items if official(m)), key=lambda m: int(m['id'][len(OFFICIAL):]))
    items = shipped + shared
    for lang in UI:
        (out / UI[lang]['dir'] / 'index.html').write_text(index_page(items, lang), encoding='utf-8')
        (out / UI[lang]['dir'] / 'share.html').write_text(share_page(lang), encoding='utf-8')
    (out / 'style.css').write_text(CSS.strip() + '\n', encoding='utf-8')
    (out / 'site.js').write_text(JS.strip() + '\n', encoding='utf-8')
    (out / '.nojekyll').write_text('', encoding='utf-8')
    (out / 'index.json').write_text(json.dumps(
        [{**{k: m[k] for k in ('id', 'name', 'kind', 'version', 'author', 'published')},
          'category': 'official' if official(m) else 'community',
          'files': [{k: f[k] for k in ('name', 'path', 'size', 'sha256', 'readable') if k in f}
                    for f in m['files'] if not f.get('extra')]} for m in items],
        ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return len(items)


# ---------- command line ----------

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('check', 'stage'):
        c = commands.add_parser(name)
        c.add_argument('--plugin', required=True, help='插件源码目录')
        c.add_argument('--python', default=sys.executable)
        c.add_argument('--out', required=True)
    commands.add_parser('build').add_argument('--out', default=str(ROOT / '_site'))
    o = commands.add_parser('official', help='维护者在本地加入官方关卡模板，每个文件一项')
    o.add_argument('--plugin', required=True, help='插件源码目录')
    o.add_argument('--python', default=sys.executable)
    o.add_argument('files', nargs='+')
    args = parser.parse_args(argv)
    if args.command == 'official':
        for meta in add_official(args.files, str(Path(args.plugin).resolve()), args.python):
            print(f'added {meta["id"]} {meta["name"]}')
        return 0
    if args.command == 'build':
        print(f'built {build(args.out)} items into {args.out}')
        return 0
    body, login = os.environ.get('ISSUE_BODY', ''), os.environ.get('ISSUE_USER', '')
    args.plugin = str(Path(args.plugin).resolve())
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    if args.command == 'check':
        report = check(body, login, args.plugin, args.python, out / '.work')
        shutil.rmtree(out / '.work', ignore_errors=True)
        (out / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        (out / 'comment.md').write_text(comment(report), encoding='utf-8')
        print(report['status'])
        return 0
    comments = json.loads(os.environ.get('ISSUE_COMMENTS') or '[]')
    try:
        meta = stage(body, login, int(os.environ['ISSUE_NUMBER']), reviewed_digest(comments),
                     args.plugin, args.python, out)
    except Refused as error:
        (out / 'refused.md').write_text(f'没有上架：{error}\n', encoding='utf-8')
        print('refused')
        return 0
    print(f'staged {meta["id"]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
