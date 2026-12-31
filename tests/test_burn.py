from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from unittest.mock import Mock, patch

from danilabs_validator.burn import BurnBlocked, BurnSigner, commitment_hex, preflight
from danilabs_validator.config import FINNEY_GENESIS, LOCALNET_GENESIS, Settings
from danilabs_validator.health import healthy
from test_observer import FakeSubstrate, SETTINGS
from danilabs_validator.chain import FinalizedChain
from danilabs_validator.custody import RUNTIME_CODE_HASHES, RUNTIME_REVIEWS, SignerPolicy
from danilabs_validator.reports import ReportSettings
from danilabs_validator.worker import assess_signer


class BurnTests(unittest.TestCase):
    def test_sdk_h256_commitment_encodings(self):
        expected='0x'+bytes(range(32)).hex()
        for raw in (expected, bytes(range(32)), tuple(range(32)), (tuple(range(32)),)):
            self.assertEqual(commitment_hex(raw),expected)
        for raw in ('invalid', ((256,)*32,), (True,)*32, None):
            self.assertIsNone(commitment_hex(raw))

    def fixture(self):
        settings = replace(SETTINGS, network='localnet', expected_genesis=LOCALNET_GENESIS,
                           chain_endpoint='ws://127.0.0.1:19944',expected_validator_coldkey='validator-coldkey')
        fake = FakeSubstrate()
        fake.genesis = LOCALNET_GENESIS
        snapshot = FinalizedChain(settings, fake).snapshot()
        snapshot.update(runtime_spec_version=482, weights_version=0, activity_cutoff=100,
                        epoch_index=3, reveal_period_epochs=1)
        return settings, snapshot

    def test_no_finney_writer_can_be_constructed(self):
        with self.assertRaises(BurnBlocked):
            BurnSigner(SETTINGS, '/path/never/opened')
        with self.assertRaises(ValueError):
            replace(SETTINGS, network='localnet').validate()
        # Observer configuration may describe Finney commit/reveal; it does not
        # authorize a signer or unlock a key.
        replace(SETTINGS, weight_submission_mode='legacy-commit-reveal').validate()

    def test_unsafe_runtime_or_identity_never_passes_signer_preflight(self):
        settings, snapshot = self.fixture()
        self.assertTrue(preflight(snapshot, settings)['burn_guard']['checks_passed'])
        self.assertTrue(preflight(snapshot | {'runtime_spec_version':483}, settings)['burn_guard']['checks_passed'])
        for change in [{'genesis': FINNEY_GENESIS},
                       {'weights_version': 1}, {'mechanism_count': 2},
                       {'commit_reveal_enabled': True}, {'max_weight_limit': 30000},
                       {'min_allowed_weights': 2}, {'recycle_or_burn_raw': {'Recycle': []}}]:
            with self.subTest(change=change), self.assertRaises(BurnBlocked):
                preflight({**snapshot, **change}, settings)
        for field, new in [('validator_permit', False), ('registration_block', 999),
                           ('stake_weight_raw', 0), ('hotkey', 'different')]:
            changed = deepcopy(snapshot)
            changed['validator'][field] = new
            with self.subTest(field=field), self.assertRaises(BurnBlocked):
                preflight(changed, settings)

    def test_writer_can_repair_a_row_without_treating_it_as_burn_proof(self):
        settings, snapshot = self.fixture()
        snapshot['validator']['weights_raw'] = [(2,65535)]
        result = preflight(snapshot, settings)
        self.assertTrue(result['burn_guard']['checks_passed'])
        self.assertFalse(result['burn_guard']['validator_row_100_percent_to_owner'])
        self.assertIsNone(result['last_epoch_100_percent_miner_burn_verified'])
        with tempfile.TemporaryDirectory() as folder:
            signer = BurnSigner(settings, folder+'/signer.json',keys=Mock(is_unlocked=True))
            signer.chain.snapshot = lambda: snapshot
            signer.submit = Mock(return_value={'accepted':True})
            result = signer.maintain()
            self.assertEqual(result['status'],'submitted')
            signer.submit.assert_called_once_with('set_weights',
                {'netuid':73,'dests':[1],'weights':[65535],'version_key':0},snapshot)

    def test_runtime_metadata_does_not_override_weight_version(self):
        settings,snapshot=self.fixture()
        policy=SignerPolicy(enabled=True,netuid=settings.netuid,runtime_spec=488,
                            runtime_source_commit=RUNTIME_REVIEWS[488])
        snapshot['runtime_spec_version']=488
        self.assertTrue(preflight(snapshot,settings,policy=policy)['burn_guard']['checks_passed'])
        with self.assertRaisesRegex(BurnBlocked,'Weight version differs'):
            preflight(snapshot | {'weights_version':1},settings,policy=policy)
        snapshot['runtime_code_hash']=RUNTIME_CODE_HASHES[488]
        self.assertTrue(preflight(snapshot,settings,policy=policy)['burn_guard']['checks_passed'])

    def test_rate_limit_and_healthy_row_do_not_create_repeated_transactions(self):
        settings, snapshot = self.fixture()
        snapshot['validator']['last_update'] = 99
        with tempfile.TemporaryDirectory() as folder:
            signer = BurnSigner(settings,folder+'/state.json',keys=Mock(is_unlocked=True))
            signer.chain.snapshot=lambda:snapshot
            signer.submit=Mock()
            self.assertEqual(signer.maintain()['status'],'maintained')
            snapshot['validator']['weights_raw']=[]
            self.assertEqual(signer.maintain()['status'],'rate_limited')
            signer.submit.assert_not_called()

    def test_reveal_resumes_from_saved_commit_without_new_commit_or_key(self):
        settings, snapshot = self.fixture()
        settings = replace(settings,weight_submission_mode='legacy-commit-reveal')
        snapshot['commit_reveal_enabled']=True
        snapshot['epoch_index']=4
        with tempfile.TemporaryDirectory() as folder:
            signer=BurnSigner(settings,folder+'/state.json',keys=Mock(is_unlocked=True))
            signer.chain.snapshot=lambda:snapshot
            signer.chain.substrate=Mock()
            digest='0x'+bytes(range(32)).hex()
            signer.chain.substrate.query.return_value=[[(tuple(range(32)),),3,80,0]]
            signer.state['reward_through']=40
            signer.state['pending']={'window_reports':[[60,'first'],[75,'second']],'identity':[73,'owner-hotkey',1,10,'validator-hotkey',20],
                'commit_hash':digest,'salt':[1,2,3], 'prepared_block':80,'last_attempt_block':80}
            signer.persist(snapshot)
            restarted=BurnSigner(settings,folder+'/state.json',signer.chain.substrate,keys=Mock(is_unlocked=False))
            restarted.chain.snapshot=lambda:snapshot
            restarted.submit=Mock(return_value={'finalized':True})
            self.assertEqual(restarted.maintain()['status'],'locked')
            restarted.submit.assert_not_called()
            restarted.keys.is_unlocked=True
            snapshot['epoch_index']=5
            self.assertEqual(restarted.maintain()['status'],'expired_commit')
            self.assertEqual(restarted.state['reward_through'],40)
            self.assertNotIn('pending',restarted.state)
            snapshot['epoch_index']=4
            restarted.state['pending']=signer.state['pending']
            restarted.submit.side_effect=TimeoutError
            with self.assertRaises(TimeoutError):
                restarted.maintain()
            self.assertEqual(restarted.state['reward_through'],40)
            restarted.submit.reset_mock(side_effect=True)
            self.assertEqual(restarted.maintain()['status'],'revealed')
            restarted.submit.assert_called_once_with('reveal_weights',{
                'netuid':73,'uids':[1],'values':[65535],'salt':[1,2,3],'version_key':0},snapshot)
            self.assertNotIn('pending',restarted.state)
            self.assertEqual(restarted.state['reward_through'],75)

    @patch('danilabs_validator.performance_allocation.registration_pins')
    @patch('danilabs_validator.performance_allocation.policy_config')
    @patch('danilabs_validator.weights.generate_weight_hash', return_value='0x' + 'ab' * 32)
    def test_observer_tracks_revealed_row_across_reward_windows(self, digest, config, pins):
        settings, snapshot = self.fixture()
        settings = replace(settings, weight_submission_mode='legacy-commit-reveal')
        snapshot['commit_reveal_enabled'] = True
        policy = SignerPolicy(enabled=True, netuid=settings.netuid,
                              reward_reports_config='/reports', reward_burn_bps=0)
        reports = ReportSettings('https://example.org/latest', '00' * 32,
                                 reward_mode='platform_json', burn_bps=0)
        config.return_value = reports, 'approved'
        client = Mock(config=reports, identities={'a': {'uid': 3}, 'b': {'uid': 4}})
        client.poll.return_value = {
            'window_reports': [[90, 'first']], 'epoch_end_block': 90,
            'report_id': 'first', 'report_sha256': 'first',
            'platform_scoring': {'reward_eligible': True, 'candidate_weights': [[3, 43690], [4, 21845]]}}

        def start():
            signer = BurnSigner(settings, folder+'/state.json', Mock(), policy=policy,
                                keys=Mock(is_unlocked=True))
            signer.chain.snapshot = lambda: snapshot
            signer.reward_client = client
            signer.submit = Mock(return_value={'finalized': True})
            return signer

        with tempfile.TemporaryDirectory() as folder:
            signer = start()
            signer.state['reward_through'] = 60
            self.assertEqual(signer.maintain()['status'], 'committed')
            pins.assert_called_once()
            signer.chain.substrate.query.return_value = [[digest.return_value, 3, 100, 0]]
            self.assertFalse(signer.maintain()['policy_row_verified'])
            snapshot['epoch_index'] = 4
            self.assertEqual(signer.maintain()['status'], 'revealed')
            snapshot['validator']['weights_raw'] = [[3, 65535], [4, 32767]]
            signer = start()
            idle = signer.maintain()
            self.assertEqual(idle['reward_policy']['status'], 'awaiting_next_epoch')
            self.assertTrue(idle['policy_row_verified'])
            self.assertTrue(assess_signer(snapshot, settings, None, idle)['burn_guard']['checks_passed'])
            self.assertEqual(idle['desired_uids'], [])
            signer.submit.assert_not_called()

            snapshot.update(last_epoch_block=110, source_block=120, source_hash='hash-120')
            snapshot['validator']['last_update'] = 105
            client.poll.side_effect = TimeoutError
            self.assertFalse(signer.maintain()['policy_row_verified'])
            signer.submit.assert_not_called()
            client.poll.side_effect = None
            client.poll.return_value.update(window_reports=[[110, 'second']], epoch_end_block=110,
                                            report_id='second', report_sha256='second')
            client.poll.return_value['platform_scoring']['candidate_weights'] = [[3, 21845], [4, 43690]]
            committed = signer.maintain()
            self.assertEqual(committed['status'], 'committed')
            self.assertEqual(committed['desired_values'], [21845, 43690])
            self.assertEqual(committed['verified_values'], [43690, 21845])
            self.assertTrue(committed['policy_row_verified'])
            signer.chain.substrate.query.return_value = [[digest.return_value, 4, 120, 0]]
            self.assertTrue(signer.maintain()['policy_row_verified'])
            snapshot['validator']['weights_raw'] = [[3, 32767], [4, 65535]]
            self.assertFalse(signer.maintain()['policy_row_verified'])

            # Recover a finalized second reveal whose receipt was lost on restart.
            snapshot.update(source_block=125, source_hash='hash-125', epoch_index=5)
            snapshot['validator']['last_update'] = 122
            signer = start()
            signer.chain.substrate.query.return_value = []
            recovered = signer.maintain()
            self.assertTrue(recovered['recovered_after_restart'])
            self.assertTrue(recovered['policy_row_verified'])
            self.assertEqual(recovered['verified_values'], [21845, 43690])
            self.assertEqual(recovered['desired_values'], [])
            self.assertTrue(assess_signer(snapshot, settings, None, recovered)['burn_guard']['checks_passed'])
            config.return_value = reports, 'changed'
            self.assertFalse(signer.maintain()['policy_row_verified'])
            signer.submit.assert_not_called()
            config.return_value = reports, 'approved'
            saved = signer.state['revealed_row']
            self.assertEqual(saved.pop('epoch_index'), 5)
            self.assertFalse(signer.maintain()['policy_row_verified'])
            saved['epoch_index'] = 6
            self.assertFalse(signer.maintain()['policy_row_verified'])
            saved['epoch_index'] = 5

            # Fresh commits advance last_update but cannot extend the previous reveal.
            client.poll.return_value['platform_scoring']['candidate_weights'] = [[3, 43690], [4, 21845]]
            for epoch in (6, 8, 10):
                block = epoch * 30
                snapshot.update(epoch_index=epoch, source_block=block, source_hash=f'hash-{block}',
                                last_epoch_block=block - 10)
                client.poll.return_value.update(window_reports=[[block - 10, 'next']], epoch_end_block=block - 10)
                committed = signer.maintain()
                self.assertEqual(committed['status'], 'committed')
                self.assertEqual(committed['policy_row_verified'], epoch <= 8)
                snapshot['validator']['last_update'] = block
                signer.chain.substrate.query.return_value = [[digest.return_value, epoch, block, 0]]
                snapshot.update(epoch_index=epoch + 2, source_block=block + 50, source_hash=f'hash-{block + 50}')
                expired = signer.maintain()
                self.assertEqual(expired['status'], 'expired_commit')
                self.assertEqual(expired['policy_row_verified'], epoch + 2 <= 8)

    def test_new_release_cannot_pass_using_old_or_stale_heartbeat(self):
        state={'release_commit':'new','status':'healthy','network':'localnet',
               'heartbeat_at':datetime.now(timezone.utc).isoformat(),
               'burn_guard':{'checks_passed':True},'snapshot':{'source_hash':'0xabc','genesis':LOCALNET_GENESIS}}
        self.assertTrue(healthy(state,'new'))
        self.assertFalse(healthy(state,'old'))
        self.assertFalse(healthy({**state,'heartbeat_at':(datetime.now(timezone.utc)-timedelta(seconds=200)).isoformat()},'new'))
        self.assertFalse(healthy({**state,'snapshot':{'source_hash':''}},'new'))
        self.assertFalse(healthy(None,'new'))


if __name__=='__main__':
    unittest.main()
