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
    result = subprocess.run([python, '-B', str(Path(plugin) / 'scripts/qianxing.py'), 'native', command, str(path)],
                            capture_output=True, text=True, timeout=300, cwd=plugin)
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def inspect_native(plugin, python, name, content, work):
    path = Path(work) / Path(name).name
    path.write_bytes(content)
    row = {'name': Path(name).name, 'size': len(content), 'sha256': sha(content), 'readable': False}
    data = run_plugin(plugin, python, 'inspect', path)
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
    audit = run_plugin(plugin, python, 'audit', path)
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
    archive = f'{number}.zip'
    (item / archive).write_bytes(data)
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
        'archive': archive, 'archive_sha256': reviewed_sha, 'archive_size': len(data),
        'files': report['files'], 'screenshots': shots, 'verified': 'checked',
    }
    (item / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return meta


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

CSS = '''
:root{color-scheme:light dark;--night:linear-gradient(135deg,#102C5A 0%,#181D46 46%,#381F56 100%);--teal:#2CE0C2;--gold:#FFC341;--bg:light-dark(#fff,#0f1530);--ink:light-dark(#181D46,#eceef8);--mut:light-dark(#4f5478,#aab0cf);--line:light-dark(#e1e4f0,#2b3360);--soft:light-dark(#f4f5fb,#19203f);--acc:light-dark(#00806F,#2CE0C2);--card:light-dark(#fff,#141b3a)}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.65 "PingFang SC","Microsoft YaHei","Noto Sans SC",system-ui,sans-serif;overflow-x:clip}
a{color:var(--acc)}
.w{max-width:1120px;margin:0 auto;padding:0 20px}
.nav{background:#181D46;color:#fff}.nav .w{display:flex;align-items:center;gap:6px 20px;flex-wrap:wrap;padding-top:10px;padding-bottom:10px}
.nav a{color:#fff;text-decoration:none;font-size:15px}.nav .brand{font-weight:700;margin-right:auto}.nav [aria-current]{border-bottom:2px solid var(--gold)}
.hero{background:var(--night);color:#fff;padding:40px 0 32px}.hero h1{font-size:clamp(28px,5vw,42px);line-height:1.15;margin:0 0 10px}.hero p{color:#dfe3f6;max-width:720px;margin:0}
.btn{display:inline-block;background:var(--gold);color:#181D46;font-weight:700;border-radius:10px;padding:10px 20px;text-decoration:none;margin-top:16px}
main{padding:28px 0 48px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
.chips button{font:inherit;font-size:14px;border:1px solid var(--line);background:var(--bg);color:var(--ink);border-radius:999px;padding:6px 14px;min-height:36px;cursor:pointer}
.chips button[aria-pressed=true]{background:#181D46;color:#fff;border-color:#181D46}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:14px}
.card{border:1px solid var(--line);border-radius:12px;overflow:hidden;background:var(--card);text-decoration:none;color:inherit;display:flex;flex-direction:column}
.card:hover{border-color:var(--acc)}
.thumb{aspect-ratio:16/9;background:var(--night);display:grid;place-items:center;color:#fff;font-weight:700;font-size:14px;overflow:hidden}
.thumb img{width:100%;height:100%;object-fit:cover;display:block}
.card .in{padding:12px 14px}.card b{display:block;font-size:16px}
.meta{color:var(--mut);font-size:13px}
.badge{display:inline-block;border-radius:999px;padding:1px 10px;font-size:12px;font-weight:700;border:1px solid currentColor;color:var(--acc);margin-top:6px}
.empty{border:2px dashed var(--line);border-radius:12px;padding:28px;text-align:center;color:var(--mut)}
.doc{max-width:780px}
.shots{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px;margin:16px 0}
.shots img{width:100%;border-radius:10px;border:1px solid var(--line);display:block}
table{border-collapse:collapse;width:100%;font-size:15px}th,td{border-bottom:1px solid var(--line);padding:8px 10px;text-align:left;vertical-align:top}th{color:var(--mut);font-weight:600;font-size:14px}
.scroll{overflow-x:auto}
code{font-family:ui-monospace,Consolas,monospace;font-size:.9em;background:var(--soft);padding:1px 5px;border-radius:4px;overflow-wrap:anywhere}
.box{background:var(--soft);border-radius:12px;padding:14px 16px;margin:16px 0}
label{display:block;font-weight:600;font-size:14px;margin:14px 0 6px}
input,textarea,select{width:100%;font:inherit;font-size:16px;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:9px 10px}
textarea{min-height:90px}
button.go{font:inherit;font-weight:700;background:var(--gold);color:#181D46;border:0;border-radius:10px;padding:11px 22px;min-height:44px;margin-top:16px;cursor:pointer}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
footer{border-top:1px solid var(--line);color:var(--mut);font-size:14px;padding:20px 0}
'''


def e(text):
    return html.escape(str(text), quote=True)


def page(title, body, current, depth=0, description=''):
    up = '../' * depth
    links = [('', '资产中心'), ('share.html', '分享作品')]
    mark = ' aria-current="page"'
    nav = ''.join(f'<a href="{up}{h or "./"}"{mark if h == current else ""}>{l}</a>' for h, l in links)
    return f'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title><meta name="description" content="{e(description or title)}">
<link rel="stylesheet" href="{up}style.css"></head><body>
<header class="nav"><div class="w"><a class="brand" href="{up}./">千星奇域资产中心</a>{nav}<a href="{PLUGIN_SITE}">插件首页</a></div></header>
{body}
<footer><div class="w">作品由开发者分享，版权归各自作者。下载即表示你会按作者同意的范围使用和修改。插件和资产中心都不是米哈游官方项目。</div></footer>
</body></html>
'''


def card(meta, depth=0):
    up = '../' * depth
    thumb = (f'<img src="{up}assets/{meta["id"]}/{e(meta["screenshots"][0])}" alt="" loading="lazy">'
             if meta['screenshots'] else e(meta['kind']))
    version = f'千星 {e(meta["version"])} · ' if meta['version'] else ''
    return (f'<a class="card" href="{up}item/{meta["id"]}.html" data-kind="{e(meta["kind"])}">'
            f'<div class="thumb">{thumb}</div><div class="in"><b>{e(meta["name"])}</b>'
            f'<div class="meta">{e(meta["kind"])} · {version}{e(meta["author"])}</div>'
            f'<span class="badge">自动检查通过</span></div></a>')


def item_page(meta):
    shots = ''.join(f'<img src="../assets/{meta["id"]}/{e(s)}" alt="{e(meta["name"])} 截图 {i}">'
                    for i, s in enumerate(meta['screenshots'], 1))
    rows = []
    for f in meta['files']:
        if f.get('extra'):
            continue
        if not f['readable']:
            rows.append(f'<tr><td><code>{e(f["name"])}</code></td><td colspan="4">插件暂时读不出，未检查</td></tr>')
            continue
        rows.append(f'<tr><td><code>{e(f["name"])}</code></td><td>{f["graph_count"]}</td><td>{f["signal_count"]}</td>'
                    f'<td>{f["structure_count"]}</td><td>{f["mount_count"]}</td></tr>')
    usage = f'<h2>用法</h2><p>{e(meta["usage"])}</p>' if meta['usage'] else ''
    version = f' · 千星 {e(meta["version"])}' if meta['version'] else ''
    body = f'''<section class="hero"><div class="w"><h1>{e(meta["name"])}</h1>
<p>{e(meta["kind"])}{version} · {e(meta["author"])} · {e(meta["published"])} 上架</p>
<a class="btn" href="../assets/{meta["id"]}/{e(meta["archive"])}">下载（{mb(meta["archive_size"])}）</a></div></section>
<main><div class="w doc">
<p>{e(meta["description"])}</p>
{f'<div class="shots">{shots}</div>' if shots else ''}
{usage}
<h2>怎么用</h2>
<p>解压后把 GIL 或 GIA 导入千星编辑器。装了<a href="{PLUGIN_SITE}">千星奇域开发插件</a>的话，也可以把文件放进工程目录，对 AI 说「参考这个关卡做……」或「检查一下这个节点图」。</p>
<h2>自动检查</h2>
<div class="scroll"><table><thead><tr><th>文件</th><th>节点图</th><th>信号</th><th>结构体</th><th>脚本挂载</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table></div>
<div class="box">「自动检查通过」只说明插件读得出文件、结构正常，没有在千星里试玩过。使用前请在编辑器里确认。<br>
压缩包 SHA-256：<code>{e(meta["archive_sha256"])}</code><br>
有问题可以到<a href="{e(meta["issue"])}">原始分享帖</a>留言。</div>
</div></main>'''
    return page(f'{meta["name"]} · 千星奇域资产中心', body, None, 1, meta['description'][:120])


def index_page(items):
    kinds = [k for k in KINDS if any(m['kind'] == k for m in items)]
    chips = ''.join(f'<button type="button" data-k="{e(k)}" aria-pressed="false">{e(k)}</button>' for k in kinds)
    grid = (f'<div class="cards" id="cards">{"".join(card(m) for m in items)}</div>' if items else
            '<div class="empty">还没有作品。第一个分享的人会出现在这里。</div>')
    body = f'''<section class="hero"><div class="w"><h1>千星奇域资产中心</h1>
<p>开发者分享的关卡和节点图。下载后导入千星编辑器，或者交给装了插件的 AI 参考和改造。</p>
<a class="btn" href="share.html">分享你的作品</a></div></section>
<main><div class="w">
{f'<div class="chips"><button type="button" data-k="" aria-pressed="true">全部 {len(items)}</button>{chips}</div>' if items else ''}
{grid}
</div></main>
<script>{{const bs=[...document.querySelectorAll('.chips button')];bs.forEach(b=>b.addEventListener('click',()=>{{bs.forEach(x=>x.setAttribute('aria-pressed',x===b));for(const c of document.querySelectorAll('.card'))c.hidden=!!b.dataset.k&&c.dataset.kind!==b.dataset.k}}))}}</script>'''
    return page('千星奇域资产中心', body, '', 0, '千星奇域开发者分享的关卡和节点图，可以下载导入编辑器，或交给 AI 参考。')


def share_page():
    options = ''.join(f'<option>{e(k)}</option>' for k in KINDS)
    body = f'''<section class="hero"><div class="w"><h1>分享你的作品</h1>
<p>分享的作品会公开在资产中心，其他开发者可以下载、使用和修改。分享需要一个 GitHub 账号。</p></div></section>
<main><div class="w doc">
<div class="box"><b>三步：</b>在下面填好信息，点「去上传」会打开 GitHub 的分享表单并自动填好；把 GIL 或 GIA 打成 .zip 拖进去，提交即可。<br>
提交后会自动检查文件，维护者看过后就会上架。上架前可以随时编辑或关闭。</div>
<form id="f">
<label for="name">作品名称</label><input id="name" maxlength="40" required>
<label for="kind">类型</label><select id="kind">{options}</select>
<label for="version">千星版本（可选）</label><input id="version" placeholder="例如 7.2">
<label for="description">简介</label><textarea id="description" required placeholder="这是什么玩法、有什么特别的地方"></textarea>
<label for="usage">用法（可选）</label><textarea id="usage" placeholder="例如：把节点图挂到玩家实体上"></textarea>
<label for="author">署名（可选，不填就用 GitHub 用户名）</label><input id="author" maxlength="40">
<button class="go" type="submit">去上传</button>
</form>
<p class="meta">也可以直接<a href="{e(FORM)}">打开分享表单</a>。不想公开、只想帮插件改进的分享方式还在准备中。</p>
</div></main>
<script>{{const f=document.getElementById('f');f.addEventListener('submit',ev=>{{ev.preventDefault();const p=new URLSearchParams({{template:'share.yml',title:'分享：'+f.name.value.trim()}});for(const k of ['name','version','description','usage','author']){{const v=f[k].value.trim();if(v)p.set(k,v)}}p.set('kind',f.kind.value);location.href='https://github.com/{REPO}/issues/new?'+p.toString()}})}}</script>'''
    return page('分享作品 · 千星奇域资产中心', body, 'share.html', 0, '把你的千星奇域关卡或节点图分享到资产中心。')


def build(out):
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    (out / 'item').mkdir(parents=True)
    items = []
    for meta_file in sorted((ROOT / 'assets').glob('*/meta.json')):
        meta = json.loads(meta_file.read_text(encoding='utf-8'))
        items.append(meta)
        shutil.copytree(meta_file.parent, out / 'assets' / str(meta['id']))
        (out / 'item' / f'{meta["id"]}.html').write_text(item_page(meta), encoding='utf-8')
    items.sort(key=lambda m: (m['published'], m['id']), reverse=True)
    (out / 'index.html').write_text(index_page(items), encoding='utf-8')
    (out / 'share.html').write_text(share_page(), encoding='utf-8')
    (out / 'style.css').write_text(CSS.strip() + '\n', encoding='utf-8')
    (out / '.nojekyll').write_text('', encoding='utf-8')
    (out / 'index.json').write_text(json.dumps(
        [{k: m[k] for k in ('id', 'name', 'kind', 'version', 'author', 'published', 'archive_sha256')} for m in items],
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
    args = parser.parse_args(argv)
    if args.command == 'build':
        print(f'built {build(args.out)} items into {args.out}')
        return 0
    body, login = os.environ.get('ISSUE_BODY', ''), os.environ.get('ISSUE_USER', '')
    out = Path(args.out)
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
