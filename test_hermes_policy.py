import unittest
from hermes_policy import Job, State

class PolicyTests(unittest.TestCase):
    def test_sensitive(self):
        j = Job("demo", "mac")
        j.route(online=True, allowed=True)
        self.assertEqual(j.state, State.APPROVAL)
        with self.assertRaises(ValueError):
            j.start(online=True, allowed=True)
        j.approve()
        j.start(online=True, allowed=True)
        j.finish(exit_code=0, evidence="test log", checks_passed=True)
        self.assertEqual(j.state, State.VERIFIED)

    def test_offline(self):
        j = Job("demo", "mac")
        j.route(online=False, allowed=True)
        self.assertEqual(j.state, State.QUEUED)

    def test_denied(self):
        j = Job("demo", "mac")
        j.route(online=True, allowed=False)
        self.assertEqual(j.state, State.FAILED)

    def test_evidence_gate(self):
        for code, evidence, passed in [(1,"log",True),(0,"",True),(0,"log",False)]:
            j = Job("demo", "mac", sensitive=False)
            j.route(online=True, allowed=True)
            j.start(online=True, allowed=True)
            j.finish(exit_code=code, evidence=evidence, checks_passed=passed)
            self.assertEqual(j.state, State.FAILED)

    def test_recheck(self):
        j = Job("demo", "mac", sensitive=False)
        j.route(online=True, allowed=True)
        for online, allowed in [(False,True),(True,False)]:
            with self.assertRaises(ValueError):
                j.start(online=online, allowed=allowed)

if __name__ == "__main__":
    unittest.main()
