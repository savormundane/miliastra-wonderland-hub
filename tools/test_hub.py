"""Offline tests: python -B tools/test_hub.py PLUGIN_DIR (the plugin checkout, for its native reader)."""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import hub  # noqa: E402

PLUGIN = Path(os.environ.get('HUB_PLUGIN', '../miliastra-wonderland-plugin')).resolve()
SAMPLE = PLUGIN / 'samples/creator-demos/gil/entrance.gil'
ZIP_URL = 'https://github.com/user-attachments/files/123456/level.zip'
IMAGE_URL = 'https://github.com/user-attachments/assets/0f8fad5b-d9cb-469f-a165-70867728950e'
PNG = b'\x89PNG\r\n\x1a\n' + b'\0' * 32


def body(**changes):
    fields = {
        '作品名称': '宝石消除', '类型': 'GIL 关卡', '千星版本': '7.2', '简介': '三消玩法，带连击计分。',
        '用法': '_No response_', '署名': '_No response_', '文件': f'[level.zip]({ZIP_URL})',
        '截图': f'<img src="{IMAGE_URL}">', '确认': '- [X] 这是我的作品\n- [X] 我同意',
    }
    fields.update(changes)
    return '\n\n'.join(f'### {k}\n\n{v}' for k, v in fields.items())


def archive(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buffer.getvalue()


class HubTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.zip = archive({'宝石消除/level.gil': SAMPLE.read_bytes(), '宝石消除/说明.txt': '先导入'})

    def fake(self, url, limit):
        data = self.zip if url == ZIP_URL else PNG
        if len(data) > limit:
            raise hub.Refused('too big')
        return data

    def run_check(self, text):
        with patch.object(hub, 'download', self.fake):
            return hub.check(text, 'someone', PLUGIN, sys.executable, self.tmp / 'work')

    def test_form_parsing_and_defaults(self):
        submission, problems = hub.read_submission(body(), 'someone')
        self.assertEqual(problems, [])
        self.assertEqual((submission['author'], submission['usage'], submission['zip_url']), ('someone', '', ZIP_URL))
        self.assertEqual(submission['images'], [IMAGE_URL])

    def test_missing_answers_are_reported_together(self):
        _, problems = hub.read_submission(body(作品名称='', 类型='其他', 文件='没传', 确认='- [ ] a\n- [X] b'), 'x')
        self.assertEqual(len(problems), 4)

    def test_good_share_reads_the_native_file(self):
        report = self.run_check(body())
        self.assertEqual(report['status'], 'ok', report['problems'])
        level = next(f for f in report['files'] if f['name'] == 'level.gil')
        self.assertTrue(level['readable'])
        self.assertEqual(level['audit']['status'], 'passed')
        text = hub.comment(report)
        self.assertIn('自动检查：通过', text)
        self.assertEqual(hub.reviewed_digest([{'user': {'login': 'github-actions[bot]'}, 'body': text}]),
                         report['zip']['sha256'])

    def test_unsafe_or_unexpected_archives_are_refused(self):
        for files in ({'../evil.gil': b'x'}, {'a.exe': b'x', 'b.gil': b'x'}, {'readme.txt': b'x'},
                      {'a/x.gil': b'1', 'b/x.gil': b'2'}):
            self.zip = archive(files)
            report = self.run_check(body())
            self.assertEqual(report['status'], 'needs_changes', files)
        self.zip = b'not a zip'
        self.assertIn('打不开', ' '.join(self.run_check(body())['problems']))

    def test_unreadable_native_file_still_passes_but_is_marked(self):
        self.zip = archive({'broken.gia': b'\0' * 64})
        report = self.run_check(body(类型='GIA 节点图或资源'))
        self.assertEqual(report['status'], 'ok')
        self.assertFalse(report['files'][0]['readable'])
        self.assertTrue(report['files'][0]['reason'])
        self.assertNotIn(str(self.tmp), report['files'][0]['reason'])
        self.assertIn('插件暂时读不出', hub.comment(report))

    def test_command_line_with_relative_folders_like_the_workflow(self):
        # check.yml passes --plugin plugin --out out; the plugin runs in its own folder, so both must be resolved.
        (self.tmp / 'plugin').symlink_to(PLUGIN, target_is_directory=True)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with patch.object(hub, 'download', self.fake), patch.dict(os.environ, {'ISSUE_BODY': body(), 'ISSUE_USER': 'x'}):
            self.assertEqual(hub.main(['check', '--plugin', 'plugin', '--out', 'out']), 0)
        report = json.loads((self.tmp / 'out/report.json').read_text(encoding='utf-8'))
        level = next(f for f in report['files'] if f['name'] == 'level.gil')
        self.assertTrue(level['readable'], level)
        self.assertEqual(level['audit']['status'], 'passed')

    def test_audit_that_finds_issues_is_still_reported(self):
        # the plugin's audit exits 2 when it finds issues; the table must show them, not 未运行
        fake = self.tmp / 'fake-plugin'
        (fake / 'scripts').mkdir(parents=True)
        (fake / 'scripts/qianxing.py').write_text(
            'import json, sys\n'
            'if sys.argv[2] == "inspect":\n'
            '    print(json.dumps({"graphs": [{"name": "主逻辑", "stored_nodes": 5}]}))\n'
            'elif open(sys.argv[3], "rb").read() == b"broken":\n'
            '    print("Traceback: boom", file=sys.stderr); sys.exit(2)\n'
            'else:\n'
            '    print(json.dumps({"status": "failed", "issues": [1, 2, 3], "advisories": []})); sys.exit(2)\n')
        row = hub.inspect_native(fake, sys.executable, 'level.gil', b'gil', self.tmp)
        self.assertEqual(row['audit']['status'], 'failed')
        self.assertEqual(row['audit']['issues'], 3)
        self.assertIn('| 3 处问题 |', hub.comment({'status': 'ok', 'problems': [], 'files': [row]}))
        broken = hub.inspect_native(fake, sys.executable, 'level.gil', b'broken', self.tmp)
        self.assertNotIn('audit', broken)

    def test_only_a_bot_comment_counts_as_review(self):
        forged = '<!-- hub-report {"status": "ok", "zip_sha256": "abc"} -->'
        self.assertIsNone(hub.reviewed_digest([{'user': {'login': 'someone'}, 'body': forged}]))

    def test_stage_refuses_a_file_replaced_after_review_and_builds_site(self):
        report = self.run_check(body())
        with patch.object(hub, 'download', self.fake):
            with self.assertRaises(hub.Refused):
                hub.stage(body(), 'someone', 7, 'f' * 64, PLUGIN, sys.executable, self.tmp / 'a')
            meta = hub.stage(body(), 'someone', 7, report['zip']['sha256'], PLUGIN, sys.executable, self.tmp / 'b')
        self.assertEqual(meta['screenshots'], ['shot1.png'])
        item = self.tmp / 'b/assets/7'
        # The hub keeps the .gil itself (and the extra text), never the uploaded zip.
        self.assertEqual(sorted(p.name for p in item.iterdir()), ['level.gil', 'meta.json', 'shot1.png', '说明.txt'])
        self.assertEqual((item / 'level.gil').read_bytes(), SAMPLE.read_bytes())
        self.assertEqual(meta['upload_sha256'], report['zip']['sha256'])
        self.assertEqual(next(f for f in meta['files'] if f['name'] == 'level.gil')['path'], 'assets/7/level.gil')
        hostile = json.loads((item / 'meta.json').read_text(encoding='utf-8'))
        hostile['name'] = '<script>alert(1)</script>'
        (item / 'meta.json').write_text(json.dumps(hostile, ensure_ascii=False), encoding='utf-8')
        with patch.object(hub, 'ROOT', self.tmp / 'b'):
            self.assertEqual(hub.build(self.tmp / 'site'), 1)
        for lang in ('', 'en/'):
            page = (self.tmp / f'site/{lang}item/7.html').read_text(encoding='utf-8')
            self.assertNotIn('<script>alert', page)
            self.assertIn('&lt;script&gt;', (self.tmp / f'site/{lang}index.html').read_text(encoding='utf-8'))
        self.assertIn('href="../../assets/7/level.gil"', (self.tmp / 'site/en/item/7.html').read_text(encoding='utf-8'))
        self.assertIn('href="../assets/7/level.gil"', (self.tmp / 'site/item/7.html').read_text(encoding='utf-8'))
        self.assertTrue((self.tmp / 'site/assets/7/level.gil').is_file())
        listed = json.loads((self.tmp / 'site/index.json').read_text(encoding='utf-8'))
        self.assertEqual([f['path'] for f in listed[0]['files']], ['assets/7/level.gil'])

    def test_official_templates_get_their_own_group_and_rights_notice(self):
        root = self.tmp / 'hub'
        (root / 'assets/1').mkdir(parents=True)
        (root / 'assets/1/meta.json').write_text(json.dumps({
            'id': 1, 'name': '碰碰车', 'kind': 'GIL 关卡', 'version': '', 'description': '社区作品', 'usage': '',
            'author': 'someone', 'login': 'someone', 'issue': 'https://example.invalid/1', 'published': '2026-12-15',
            'files': [], 'screenshots': [], 'verified': 'checked'}, ensure_ascii=False), encoding='utf-8')
        template = self.tmp / '城墙保卫战.gil'
        template.write_bytes(SAMPLE.read_bytes())
        added = hub.add_official([template], PLUGIN, sys.executable, root)
        self.assertEqual([m['id'] for m in added], ['official-1'])
        self.assertEqual(added[0]['files'][0]['path'], 'assets/official-1/城墙保卫战.gil')
        self.assertEqual(added[0]['files'][0]['audit']['status'], 'passed')
        self.assertEqual(hub.add_official([template], PLUGIN, sys.executable, root)[0]['id'], 'official-2')
        self.assertFalse((root / '.work').exists())
        with patch.object(hub, 'ROOT', root):
            self.assertEqual(hub.build(self.tmp / 'site'), 3)
        index = (self.tmp / 'site/index.html').read_text(encoding='utf-8')
        self.assertLess(index.index('原神官方关卡模板'), index.index('社区作品'))
        self.assertIn('版权归米哈游', index)
        self.assertIn('data-k="official"', index)
        item = (self.tmp / 'site/item/official-1.html').read_text(encoding='utf-8')
        self.assertIn('版权归米哈游', item)
        self.assertIn('原神官方', item)
        self.assertNotIn('原始分享帖', item)
        self.assertIn('Copyright HoYoverse', (self.tmp / 'site/en/item/official-1.html').read_text(encoding='utf-8'))
        listed = json.loads((self.tmp / 'site/index.json').read_text(encoding='utf-8'))
        self.assertEqual([(m['id'], m['category']) for m in listed],
                         [('official-1', 'official'), ('official-2', 'official'), (1, 'community')])

    def test_empty_hub_builds(self):
        with patch.object(hub, 'ROOT', self.tmp):
            self.assertEqual(hub.build(self.tmp / 'site'), 0)
        self.assertIn('还没有作品', (self.tmp / 'site/index.html').read_text(encoding='utf-8'))
        self.assertIn('Nothing here yet', (self.tmp / 'site/en/index.html').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
