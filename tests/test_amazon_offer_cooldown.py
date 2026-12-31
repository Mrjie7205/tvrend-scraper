"""正式与补抓两条路径都不应在冷却期间再次访问。"""
import sys
from pathlib import Path
from datetime import datetime, UTC
from zipfile import ZipFile
import io
import json
import hashlib
import unittest
from tempfile import TemporaryDirectory
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import amazon_offer_cooldown as c


class LimitsTests(unittest.TestCase):
    def test_largest_limit_is_retained(self):
        files={}
        items=[]
        for i,until in enumerate(('2027-03-03','2027-03-01')):
            m=dict(schema=2,country='ES',code_sha='f'*40,run_id=str(i),
                   sourceLimit=dict(observedAt='2027-02-28T10:00:00Z',notBefore=until+'T10:00:00Z',status=429))
            archive=io.BytesIO()
            with ZipFile(archive,'w') as z:z.writestr('manifest.json',json.dumps(m))
            data=archive.getvalue()
            files[f'artifacts/{i}/zip']=data
            items.append(dict(name='amazon-offer-limit-ES',id=i,expired=False,size_in_bytes=len(data),
              digest='sha256:'+hashlib.sha256(data).hexdigest(),
              workflow_run=dict(head_branch='main',repository_id=2,head_repository_id=2,id=i,head_sha='f'*40)))
        def get(name):
            return files[name] if name in files else json.dumps(dict(total_count=len(items),artifacts=items))
        self.assertEqual(c.prior('ES',get),datetime(2027,3,3,10,tzinfo=UTC))
        self.assertIsNone(c.prior('IT',get))
        items[0]['digest']='bad'
        with self.assertRaises(ValueError):c.prior('ES',get)

    def test_independent_receipt_with_failed_sibling(self):
        with TemporaryDirectory() as tmp:
            root=Path(tmp)
            dest=root/'catalog/amazon-recovery/2027-01-02/18-1.json'
            dest.parent.mkdir(parents=True)
            dest.write_text(json.dumps(dict(observationDay='2027-01-02',runId='18',runAttempt='1',complete=False,
                            publishFiles=['amazon_it_20270102.csv'],markets=dict(it=dict(status='validated')))))
            params=('2027-01-02',False,'auto','18','1')
            self.assertTrue(c.ready(root,'IT',*params))
            self.assertFalse(c.ready(root,'ES',*params))
            self.assertFalse(c.ready(root,'DE','2027-01-02',True,'gb,es','18','1'))
