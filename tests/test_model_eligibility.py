import unittest
from danilabs_validator.platform_rewards import judge


class ModelEligibilityTests(unittest.TestCase):
    def test_model_neutral_rewards(self):
        miner = dict(uid=7, hotkey='example', registration_block=12, paused=False,
                     restricted=False, reward_approved=True)
        row = dict(miner, state_samples=5, ready_state_samples=5, ping_samples=5,
                   completed_requests=5, p50_gateway_rtt_us=1000)
        score = dict(uid=7, observed_ready_fraction=1, completion_reliability=1,
                     ping_ms=1, cohorts=[])

        def weights(**changes):
            fleet = dict(observed_at=1, miners=[dict(miner, **changes)])
            return judge(dict(miners=[row]), dict(scores=[score]), fleet, 14)['candidate_weights']

        for model in ('Wan-AI/Wan2.2-S2V-14B', 'example/future-model'):
            miner['model_id'] = model
            score['cohorts'] = [dict(model_id=model, samples=5, workload='video', raw_score=1)]
            assert weights() == [[7, 65535]]
        assert not weights(model_id=' ')
        assert not weights(reward_approved=False)
        assert not weights(paused=True)
        assert not weights(restricted=True)
        assert not weights(registration_block=13)
        row['completed_requests'] = 0
        assert not weights()

    def test_video_without_token_benchmark_earns_completed_service_credit(self):
        from test_reports import validated, IDENTITY
        from danilabs_validator.reports import score

        report = validated()
        miner = report['miners'][0]
        miner.update(completed_requests=1, invalid_completed_requests=1,
                     valid_samples=0, models=[])
        fleet = dict(observed_at=1, miners=[dict(miner, model_id='Wan-AI/Wan2.2-S2V-14B',
                     reward_approved=True, paused=False, restricted=False)])
        result = judge(report, score(report, IDENTITY), fleet, 14)
        self.assertEqual(result['candidate_weights'], [[miner['uid'], 65535]])
