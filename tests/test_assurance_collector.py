import unittest
from assurance.collector import collect
from assurance.gate import validate

class CollectorTests(unittest.TestCase):
    def test_exact_sha_and_review(self):
        sha="a"*40
        pr=dict(head=dict(sha=sha),user=dict(login="worker"),state="open")
        runs=[dict(id=1,head_sha=sha,workflow_id=7,event="push",status="completed",conclusion="success")]
        files=[dict(filename=p,status="modified",changes=1) for p in ["assurance/gate.py","docs/architecture/HERMES-SYSTEM.md"]]
        reviews=[dict(id=1,commit_id=sha,user=dict(login="auditor"),state="APPROVED")]
        self.assertEqual(validate(collect(pr,runs,files,reviews,7)),[])
        self.assertTrue(validate(collect(pr,runs,files,reviews,8)))
        reviews.append(dict(id=2,commit_id=sha,user=dict(login="auditor"),state="CHANGES_REQUESTED"))
        self.assertTrue(validate(collect(pr,runs,files,reviews,7)))
