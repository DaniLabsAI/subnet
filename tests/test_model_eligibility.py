import unittest
from danilabs_validator.platform_rewards import judge


class ModelEligibilityTests(unittest.TestCase):
    def test_model_neutral_rewards(self):
        miner = dict(uid=7, hotkey='example', registration_block=12, paused=False,
                     restricted=False, reward_approved=True)
        row = dict(miner, state_samples=5, ready_state_samples=5, ping_samples=5,
                   switch_minutes=0, ready_minutes_24h=5, switch_minutes_24h=0,
                   completed_requests=5, p50_gateway_rtt_us=1000)
        score = dict(uid=7, observed_ready_fraction=1, completion_reliability=1,
                     ping_ms=1, cohorts=[])

        def weights(**changes):
            fleet = dict(observed_at=1, miners=[dict(miner, **changes)])
            return judge(dict(miners=[row],window_start=0,window_end=4320), dict(scores=[score]), fleet, 14)['candidate_weights']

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

    def test_video_credit_survives_model_switches(self):
        from danilabs_validator.platform_rewards import output_units, ReportError
        row = dict(completed_requests=2, non_autoregressive_completed_requests=2,
                   video_ms_by_model={'first': 5062, 'second': 8000})
        self.assertEqual(output_units(row), 6531)
        with self.assertRaises(ReportError):
            output_units(dict(row, video_ms_by_model={'first': 60000, 'second': 60001}))

    def test_output_units_are_model_agnostic(self):
        from danilabs_validator.platform_rewards import ReportError
        miners=[dict(uid=i,hotkey=str(i),registration_block=1,model_id=model,paused=False,
                     restricted=False,reward_approved=True,completed_requests=5,state_samples=5,
                     ready_state_samples=5,ping_samples=5,p50_gateway_rtt_us=1000,
                     switch_minutes=0,ready_minutes_24h=5,switch_minutes_24h=0)
                for i,model in enumerate(('a','b','video'))]
        scores=[dict(uid=i,observed_ready_fraction=1,completion_reliability=1,ping_ms=1,cohorts=[])
                for i in range(3)]
        def split():
            result=judge(dict(miners=miners,window_start=0,window_end=4320),dict(scores=scores),dict(observed_at=1,miners=miners),14)
            self.assertEqual(sum(v for _,v in result['candidate_weights']),65535)
            return [x['work_share'] for x in result['scores']]
        miners[0]['output_tokens_by_model']={'a':4401,'other':99}
        miners[1]['output_tokens_by_model']={'b':13500}
        self.assertEqual(split(),[.25,.75,0])
        miners[2].update(non_autoregressive_completed_requests=1,video_ms_by_model={'video':4000})
        for miner in miners:miner['model_id']='new-model'
        self.assertEqual(split(),[.225,.675,.1])
        for ms in (-1,60001,True):
            miners[2]['video_ms_by_model']={'video':ms}
            with self.assertRaises(ReportError):split()
        miners[2].update(video_ms_by_model={'video':500},output_tokens_by_model={'video':10})
        with self.assertRaises(ReportError):split()

    def test_whole_epoch_and_rolling_history_only_affect_service_share(self):
        from danilabs_validator.platform_rewards import ReportError
        stable = dict(uid=1, hotkey='a', registration_block=1, model_id='text',
                      reward_approved=True, restricted=False, paused=False,
                      completed_requests=1, output_tokens_by_model={'text':500},
                      ping_samples=10, p50_gateway_rtt_us=1000,
                      state_samples=72, ready_state_samples=72, switch_minutes=0,
                      ready_minutes_24h=1440, switch_minutes_24h=0)
        peer = dict(stable, uid=2, hotkey='b')
        fleet = dict(observed_at=1, miners=[stable, peer])
        scores = [dict(uid=i, completion_reliability=1, ping_ms=1) for i in (1, 2)]

        def compare(**changes):
            report = dict(window_start=59, window_end=4379, miners=[stable, dict(peer, **changes)])
            return judge(report, dict(scores=scores), fleet, 14)

        sparse = compare(state_samples=11, ready_state_samples=10, ready_minutes_24h=10)
        a, b = sparse['scores']
        self.assertEqual(b['work_share'], .5)
        self.assertEqual(b['ready_fraction'], 10/72)
        self.assertEqual(b['ready_fraction_24h'], 10/1440)
        ratio = (10/72)*(.5+.5*10/1440)
        self.assertAlmostEqual(b['availability_score']/a['availability_score'], ratio)
        weight = dict(sparse['candidate_weights'])[2]/65535
        self.assertAlmostEqual(weight, .4+.2*ratio/(1+ratio), delta=1/65535)
        self.assertLess(compare(ready_minutes_24h=72)['scores'][1]['availability_score'],
                        a['availability_score'])
        self.assertEqual(compare(ready_state_samples=69, ready_minutes_24h=1437,
                                 switch_minutes=3, switch_minutes_24h=3)['scores'][1]['availability_score'],
                         a['availability_score'])
        for changes in [dict(completed_requests=0), dict(ping_samples=4),
                        dict(ready_state_samples=4, ready_minutes_24h=4, switch_minutes=68, switch_minutes_24h=68)]:
            self.assertEqual(compare(**changes)['candidate_weights'], [[1, 65535]])
        for changes in [dict(state_samples=73), dict(switch_minutes=True), dict(switch_minutes=1),
                        dict(switch_minutes_24h=None), dict(ready_minutes_24h=71),
                        dict(ready_state_samples=70, ready_minutes_24h=1439),
                        dict(ready_state_samples=71, ready_minutes_24h=1439, switch_minutes=1)]:
            with self.subTest(changes=changes), self.assertRaises(ReportError):
                compare(**changes)
