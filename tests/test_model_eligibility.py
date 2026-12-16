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

    def test_chart_and_glm_quality_split(self):
        from danilabs_validator.platform_rewards import GLM, ReportError
        wan='Wan-AI/Wan2.2-S2V-14B'
        miners=[dict(uid=i,hotkey=str(i),registration_block=1,model_id=model,paused=False,
                     restricted=False,reward_approved=True,completed_requests=5,state_samples=5,
                     ready_state_samples=5,ping_samples=5,p50_gateway_rtt_us=1000)
                for i,model in enumerate((GLM,GLM,wan))]
        scores=[dict(uid=i,observed_ready_fraction=1,completion_reliability=1,ping_ms=1,cohorts=[])
                for i in range(3)]
        def split():
            result=judge(dict(miners=miners),dict(scores=scores),dict(observed_at=1,miners=miners),14)
            self.assertEqual(sum(v for _,v in result['candidate_weights']),65535)
            return [x['work_share'] for x in result['scores']]
        miners[0]['glm_output_tokens']=19999
        miners[1]['glm_output_tokens']=1
        clip=dict(model_id=wan,tier=720,duration_ms=5000)
        miners[2].update(non_autoregressive_completed_requests=1,video_work=[clip])
        self.assertEqual(split(),[.25,.25,.5])
        for i in (0,1):
            scores[i]['cohorts']=[dict(samples=5,model_id=GLM,workload='same',raw_score=1+2*i)]
        self.assertEqual(split(),[.125,.375,.5])
        for tier,units in [(416,5000),(720,20000),(768,25000),(1080,50000)]:
            clip['tier']=tier
            self.assertAlmostEqual(split()[2],units/(units+20000))
        for bad in (dict(duration_ms=60001),dict(duration_ms=-1),dict(tier=999)):
            miners[2]['video_work']=[clip|bad]
            with self.assertRaises(ReportError):split()
        miners[2]['video_work']=[clip,clip]
        with self.assertRaises(ReportError):split()
        miners[2]['video_work']=[clip|dict(model_id='other')]
        self.assertEqual(split(),[.25,.75,0])
