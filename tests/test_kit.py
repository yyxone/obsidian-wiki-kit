from __future__ import annotations
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date,datetime,timezone
from unittest import mock

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ.setdefault('WIKI_VAULT_ROOT',str(ROOT/'vault-template'))
import install


def digest(data):return hashlib.sha256(data).hexdigest()


class InstallationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='wiki-kit-中文-')
        self.base=Path(self.tmp.name).resolve();self.vault=self.base/'知识库';self.skills=self.base/'user-skills'
    def tearDown(self):self.tmp.cleanup()
    def test_plan_has_no_vault_or_skill_writes(self):
        result=install.install(self.vault,self.skills)
        self.assertEqual(result['mode'],'plan');self.assertFalse(self.vault.exists());self.assertFalse(self.skills.exists())
    def test_install_repeat_preserves_original_receipt_and_skill(self):
        install.install(self.vault,self.skills,apply=True)
        receipt=self.vault/'.wiki-kit/install-receipt.json';old=receipt.read_bytes()
        result=install.install(self.vault,self.skills,apply=True)
        self.assertEqual(result['created_files'],0);self.assertEqual(old,receipt.read_bytes())
        skill=(self.skills/'obsidian-wiki-kit/SKILL.md').read_text(encoding='utf-8')
        self.assertIn(str(self.vault),skill);self.assertNotIn('{{',skill)
    def test_existing_notes_index_and_governance_are_unchanged(self):
        (self.vault/'wiki').mkdir(parents=True)
        files={self.vault/'AGENTS.md':b'custom rules',self.vault/'wiki/index-life.md':b'custom index',self.vault/'wiki/Private.md':b'private note'}
        for p,data in files.items():p.write_bytes(data)
        install.install(self.vault,self.skills,apply=True)
        for p,data in files.items():self.assertEqual(data,p.read_bytes())
    def test_custom_same_name_skill_blocks_before_any_vault_write(self):
        p=self.skills/'obsidian-wiki-kit';p.mkdir(parents=True);(p/'custom.py').write_text('local=1')
        with self.assertRaisesRegex(ValueError,'custom skill'):install.install(self.vault,self.skills,apply=True)
        self.assertFalse(self.vault.exists());self.assertEqual((p/'custom.py').read_text(),'local=1')
    def test_custom_runtime_blocks_entire_install(self):
        p=self.vault/'.wiki-kit/scripts/wiki_kit.py';p.parent.mkdir(parents=True);p.write_bytes(b'custom runtime')
        with self.assertRaisesRegex(ValueError,'before writes'):install.install(self.vault,self.skills,apply=True)
        self.assertFalse((self.vault/'wiki').exists());self.assertEqual(p.read_bytes(),b'custom runtime')
    def test_package_tamper_and_extra_file_refused(self):
        copy=self.base/'source';shutil.copytree(ROOT,copy,ignore=shutil.ignore_patterns('.git','__pycache__'))
        (copy/'tooling/wiki_kit.py').write_text('# tampered')
        with self.assertRaisesRegex(ValueError,'integrity'):install.verify(copy)
        shutil.copy2(ROOT/'tooling/wiki_kit.py',copy/'tooling/wiki_kit.py');(copy/'extra.py').write_text('x=1')
        with self.assertRaisesRegex(ValueError,'extra.py'):install.verify(copy)
    def test_path_escape_rejected(self):
        for value in ['../bad','/bad','x/../bad',chr(67)+':/bad','x\\bad']:
            with self.assertRaises(ValueError):install.relative(value)
    def test_symlink_root_refused(self):
        other=self.base/'real';other.mkdir();link=self.base/'link'
        try:link.symlink_to(other,target_is_directory=True)
        except OSError:self.skipTest('symlink creation unavailable; junction test covers Windows')
        with self.assertRaises(ValueError):install.install(link,self.skills,apply=True)
    @unittest.skipUnless(os.name=='nt','Windows junction')
    def test_windows_junction_refused(self):
        other=self.base/'real';other.mkdir();link=self.base/'junction'
        completed=subprocess.run(['cmd','/c','mklink','/J',str(link),str(other)],capture_output=True)
        self.assertEqual(completed.returncode,0,completed.stderr)
        try:
            with self.assertRaises(ValueError):install.install(link,self.skills,apply=True)
        finally:os.rmdir(link)
    def test_installer_failure_removes_only_new_files(self):
        original=install.os.fsync;count=0
        def fault(handle):
            nonlocal count
            count+=1
            if count==3:raise OSError('injected disk fault')
            return original(handle)
        with mock.patch.object(install.os,'fsync',side_effect=fault):
            with self.assertRaises(OSError):install.install(self.vault,self.skills,apply=True)
        self.assertFalse((self.vault/'wiki/log.md').exists())
        self.assertFalse([p for p in self.vault.rglob('*') if p.is_file()])
        self.assertFalse(list(self.base.glob('.*install.lock')))


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(prefix='wiki-integration-中文-');self.base=Path(self.tmp.name).resolve()
        self.vault=self.base/'Vault';self.skills=self.base/'skills'
        install.install(self.vault,self.skills,apply=True)
        self.tool=self.vault/'.wiki-kit/scripts/wiki_kit.py'
        self.env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1');self.env.pop('WIKI_VAULT_ROOT',None);self.env.pop('WIKI_BUILDINGS_DB',None)
    def tearDown(self):self.tmp.cleanup()
    def run_cli(self,*args,env=None):
        return subprocess.run([sys.executable,'-B',str(self.tool),*args],capture_output=True,text=True,encoding='utf-8',env=env or self.env,timeout=30)
    def plan(self,text=None):
        stamp=date.today().isoformat();folder=self.base/'candidates';folder.mkdir(exist_ok=True)
        text=text or f'---\ntype: wiki-topic\ncreated: {stamp}\nupdated: {stamp}\nsources:\n  - raw/example.md\ntags:\n  - example\n---\n# 示例知识\n\n[observed] 这是隔离测试中的虚构条目。 [source: raw/example.md] (as of {stamp})\n'
        target=self.vault/'wiki/T-示例知识.md'
        index=self.vault/'wiki/index-life.md';log=self.vault/'wiki/log.md'
        new_index=index.read_text(encoding='utf-8')
        if '[[T-示例知识]]' not in new_index:new_index+='\n- [[T-示例知识]]\n'
        old_log=log.read_text(encoding='utf-8')
        # Preserve the prior log as a full suffix after frontmatter/title.
        first=old_log.index('\n\n',old_log.index('# 收录日志'))+2
        new_log=old_log[:first]+f'## {stamp}\n\n- 收录示例资料，来源 raw/example.md。\n\n'+old_log[first:]
        rows=[]
        for name,data in [('T-示例知识.md',text),('index-life.md',new_index),('log.md',new_log)]:
            p=self.vault/'wiki'/name;c=folder/name;c.write_text(data,encoding='utf-8',newline='\n')
            rows.append({'target':name,'candidate_file':str(c),'expected_base_sha256':digest(p.read_bytes()) if p.exists() else None})
        plan=folder/'plan.json';plan.write_text(json.dumps({'format':'wiki-kit-write-plan-v1','pages':rows},ensure_ascii=False),encoding='utf-8')
        return plan
    def test_end_to_end_ingest_query_update_with_no_source_move(self):
        source=self.vault/'raw/example.md';source.write_text('虚构示例原文',encoding='utf-8');before=source.read_bytes()
        r=self.run_cli('doctor');self.assertEqual(r.returncode,0,r.stderr)
        plan=self.plan();r=self.run_cli('apply','--plan',str(plan));self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(len(json.loads(r.stdout)['receipts']),3)
        r=self.run_cli('search','虚构条目');self.assertEqual(r.returncode,0,r.stderr);self.assertIn('T-示例知识.md',r.stdout)
        p=self.vault/'wiki/T-示例知识.md';updated=p.read_text(encoding='utf-8').replace('虚构条目','虚构更新条目')
        r=self.run_cli('apply','--plan',str(self.plan(updated)));self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('虚构更新条目',p.read_text(encoding='utf-8'));self.assertEqual(source.read_bytes(),before)
        r=self.run_cli('client-check','T-示例知识.md');self.assertIn(r.returncode,[0,2],r.stderr+r.stdout)
        r=self.run_cli('lint');self.assertEqual(r.returncode,0,r.stderr);self.assertIn('EXCLUDED',r.stderr)
    def test_stale_base_rejects_entire_batch(self):
        plan=self.plan();p=self.vault/'wiki/index-life.md';p.write_bytes(p.read_bytes()+b'\nexternal edit\n')
        old_log=(self.vault/'wiki/log.md').read_bytes();r=self.run_cli('apply','--plan',str(plan))
        self.assertEqual(r.returncode,2,r.stderr);self.assertFalse((self.vault/'wiki/T-示例知识.md').exists())
        self.assertEqual((self.vault/'wiki/log.md').read_bytes(),old_log)
    def test_missing_source_and_evidence_rejected(self):
        r=self.run_cli('apply','--plan',str(self.plan('# 无证据内容\n\nThis is an unsupported fact.\n')))
        self.assertEqual(r.returncode,2,r.stderr);self.assertFalse((self.vault/'wiki/T-示例知识.md').exists())
    def test_compiled_wiki_cannot_be_relabelled_as_primary_evidence(self):
        plan=self.plan();d=json.loads(plan.read_text(encoding='utf-8'));c=Path(d['pages'][0]['candidate_file'])
        c.write_text(c.read_text(encoding='utf-8').replace('[source: raw/example.md]','[source: wiki/Other.md]'),encoding='utf-8')
        r=self.run_cli('apply','--plan',str(plan));self.assertEqual(r.returncode,2,r.stderr)
        self.assertFalse((self.vault/'wiki/T-示例知识.md').exists())
    def test_unverified_content_blocked_from_client_output(self):
        plan=self.plan();d=json.loads(plan.read_text(encoding='utf-8'));c=Path(d['pages'][0]['candidate_file'])
        c.write_text(c.read_text(encoding='utf-8').replace('[observed]','[unverified]'),encoding='utf-8')
        r=self.run_cli('apply','--plan',str(plan));self.assertEqual(r.returncode,0,r.stderr)
        r=self.run_cli('client-check','T-示例知识.md');self.assertEqual(r.returncode,1,r.stderr+r.stdout)
    def test_path_escape_and_missing_index_log_refused(self):
        plan=self.plan();d=json.loads(plan.read_text(encoding='utf-8'));d['pages'][0]['target']='../bad.md'
        plan.write_text(json.dumps(d),encoding='utf-8');self.assertEqual(self.run_cli('apply','--plan',str(plan)).returncode,2)
        d['pages']=d['pages'][:1];plan.write_text(json.dumps(d),encoding='utf-8')
        self.assertEqual(self.run_cli('apply','--plan',str(plan)).returncode,2)
    def test_configured_missing_database_blocks(self):
        env=dict(self.env,WIKI_BUILDINGS_DB=str(self.base/'absent.db'))
        r=self.run_cli('apply','--plan',str(self.plan()),env=env);self.assertEqual(r.returncode,2,r.stderr)
        self.assertFalse((self.vault/'wiki/T-示例知识.md').exists())
    def test_review_trigger_cannot_be_bypassed_by_wrong_approval(self):
        plan=self.plan();d=json.loads(plan.read_text(encoding='utf-8'));c=Path(d['pages'][0]['candidate_file'])
        c.write_text(c.read_text(encoding='utf-8')+'\n'*205,encoding='utf-8')
        r=self.run_cli('apply','--plan',str(plan));self.assertEqual(r.returncode,2,r.stderr);self.assertIn('exit=3',r.stderr)
        approval=self.base/'approval.json';approval.write_text(json.dumps({'schema':'wiki-write-gate-review-v1','decision':'approve','reviewer':'owner',
            'reviewed_at':datetime.now(timezone.utc).isoformat(),'path':'wrong','content_sha256':'0'*64,'evidence':'synthetic fixture; wrong binding intentionally'}),encoding='utf-8')
        d['pages'][0]['review_approval_file']=str(approval);plan.write_text(json.dumps(d),encoding='utf-8')
        r=self.run_cli('apply','--plan',str(plan));self.assertEqual(r.returncode,2,r.stderr);self.assertFalse((self.vault/'wiki/T-示例知识.md').exists())


if __name__=='__main__':unittest.main()
