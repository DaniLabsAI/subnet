import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

A, B = 'a'*40, 'b'*40


class OperatorTests(unittest.TestCase):
    def setUp(self):
        self.ops = runpy.run_path(str(Path(__file__).parents[1]/'deploy/dani-validator'))

    def test_unverified_or_unmerged_release_fails(self):
        for signed, status in [(False,'ahead'),(True,'diverged'),(True,'behind')]:
            github=Mock(side_effect=[{'sha':B,'commit':{'verification':{'verified':signed}}},{'status':status}])
            check=self.ops['approved']
            with patch.dict(check.__globals__,github=github), self.assertRaises(ValueError):
                check(B)

    def test_failed_first_pair_restores_legacy_signer_and_worker(self):
        update=self.ops['paired_update']
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            (root/A).mkdir()
            paired=root/'paired'
            paired.mkdir()
            activate=Mock(side_effect=[RuntimeError(),None])
            with patch.dict(update.__globals__, ROOT=paired, CURRENT=root/A, CRON=root/'cron',
                            DROP=root/'drop', stage=Mock(), activate=activate):
                with self.assertRaises(RuntimeError):
                    update(B)
                self.assertEqual([c.args for c in activate.call_args_list],[(B,True),(A,False)])
                self.assertFalse((paired/'pending').exists())
                activate.side_effect=None
                update(B)
                self.assertEqual((paired/'previous').read_text(),str(root/A))
