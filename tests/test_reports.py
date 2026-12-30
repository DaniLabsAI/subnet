from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import base64
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock,Mock,patch

from bittensor_wallet import Keypair
from async_substrate_interface.errors import StateDiscardedError

from danilabs_validator.config import Settings,FINNEY_GENESIS
from danilabs_validator.health import healthy
from danilabs_validator.reports import verify,score,ReportError,ReportSettings,ReportClient,SCHEMA,METRICS,weight_preview
from danilabs_validator.worker import run

NOW=1793070000
SETTINGS=Settings(netuid=2)
KEY=Keypair.create_from_seed('0x'+'11'*32)
PUBLIC=KEY.public_key
IDENTITY={'miner-hotkey':{'uid':58,'registration_block':100}}


def document():
    return {'schema':SCHEMA,'metrics_version':METRICS,'network':'finney','genesis':FINNEY_GENESIS,
        'netuid':2,'test_mode':False,'generated_at':NOW-30,'next_update_estimate':NOW-60+4320+30,
        'epoch':{'index':30,'start_block':10640,'end_block':11000,'start_time':NOW-60-4320,'end_time':NOW-60,'tempo_blocks':360,'start_hash':'0x'+'44'*32,'end_hash':'0x'+'55'*32,'finalized_block':11005,'finalized_hash':'0x'+'66'*32},
        'window_start':NOW-60-4320,'window_end':NOW-60,'window_basis':'terminal_accounting_received_chain_epoch_half_open',
        'report_id':'sn2-v2-11000','previous_report_id':'sn2-v2-10640','miners':[{'hotkey':'miner-hotkey','uid':58,'registration_block':100,
        'completed_requests':5,'failed_requests':0,'client_cancellations':1,'invalid_completed_requests':0,
        'valid_samples':5,'ping_samples':10,'p50_gateway_rtt_us':200000,'p95_gateway_rtt_us':300000,
        'state_samples':5,'ready_state_samples':5,'switch_minutes':0,'ready_minutes_24h':5,
        'switch_minutes_24h':0,'models':[{'model_id':'openai/gpt-oss-20b',
        'workload':'p_le_1024/o_le_1024','samples':5,'decode_tps_milli':300000,
        'p50_ttft_ms':200,'p95_ttft_ms':250,'input_tokens':100,'output_tokens':1505}]}]}


def signed(doc):
    body=json.dumps(doc,sort_keys=True,separators=(',',':')).encode()
    headers={'X-Dani-Report-Key-ID':hashlib.sha256(PUBLIC).hexdigest()[:16],
             'X-Dani-Report-Signature':base64.b64encode(KEY.sign(body)).decode()}
    return body,headers


def validated():
    return verify(*signed(document()),PUBLIC.hex(),SETTINGS,NOW)


class ReportTests(unittest.TestCase):
    def test_signed_data_scores_and_weights_sum_to_65535(self):
        result=score(validated(),IDENTITY)
        self.assertEqual(result['candidate_weights'],[[58,65535]])
        self.assertFalse(result['reward_eligible'])
        self.assertEqual(result['measurement_trust']['token_counts'], 'miner_reported')
        self.assertEqual(result['production_weight_gate'], 'independent_token_and_correctness_verification_required')
        self.assertEqual(result['component_weights'],{'tps':.5,'ttft':.35,'reliability':.1,'ping':.05})
        self.assertFalse(result['weights_submitted']);self.assertFalse(result['chain_writes'])

    def test_independent_quality_excludes_unverified_and_undercovered_work(self):
        from danilabs_validator.quality import SCHEMA as AUDIT_SCHEMA, load_candidates, qualified_candidates
        verifier = Keypair.create_from_seed('0x'+'33'*32)
        report = validated()
        other = report['miners'][0] | {'uid':59,'hotkey':'peer'}
        report['miners'].append(other)
        identities = IDENTITY | {'peer':{'uid':59,'registration_block':100}}
        rows = [{'request_id':f'audit-{uid}-{index}','uid':uid,'model_id':'openai/gpt-oss-20b',
                 'finished_at':report['window_start'],'input_tokens':100,'output_tokens':300,
                 'ttft_ms':200,'decode_ms':1000,'token_count_verified':True,'correctness_verified':True}
                for uid in (58,59) for index in range(5)]
        def sign(samples, digest):
            body=json.dumps({'schema':AUDIT_SCHEMA,'report_sha256':digest,'samples':samples}).encode()
            return body,base64.b64encode(verifier.sign(body)).decode()
        def run(samples, pin=verifier.public_key.hex()):
            body,signature=sign(samples,report['report_sha256'])
            return qualified_candidates(report,identities,body,signature,verifier_key=pin,report_key=PUBLIC.hex())
        baseline=run(rows)
        self.assertEqual(baseline['candidate_weights'],[[58,32768],[59,32767]])
        report['miners'][0]['models'][0]['output_tokens'] += 500
        self.assertEqual(run(rows)['candidate_weights'],baseline['candidate_weights'])
        extra=rows[0] | {'request_id':'singleton','input_tokens':2000}
        self.assertEqual(run(rows+[extra])['candidate_weights'],baseline['candidate_weights'])
        for key in ('token_count_verified','correctness_verified'):
            self.assertEqual(run(rows[:-1]+[rows[-1] | {key:False}])['candidate_weights'],[[58,65535]])
            self.assertEqual(run([r | {key:False} for r in rows])['candidate_weights'],[])
        with self.assertRaises(ReportError): run(rows+[rows[0]])
        with self.assertRaises(ReportError): run(rows,PUBLIC.hex())
        with tempfile.TemporaryDirectory() as temporary:
            evidence=Path(temporary)/'quality.json'
            config=ReportSettings('https://api.danilabs.ai/v1/validator/reports/latest',PUBLIC.hex(),
                                  quality_verifier_key_hex=verifier.public_key.hex(),quality_evidence_path=str(evidence))
            self.assertEqual(load_candidates(report,identities,config)['status'],'unavailable')
            for digest,state in [(report['report_sha256'],'ready'),('0'*64,'unavailable')]:
                body,signature=sign(rows,digest)
                evidence.write_text(json.dumps({'body_b64':base64.b64encode(body).decode(),'signature':signature}))
                result=load_candidates(report,identities,config)
                self.assertEqual(result['status'],state)
                self.assertEqual(result['candidate_weights'],baseline['candidate_weights'] if state=='ready' else [])

    def test_out_of_range_audited_decode_rate_does_not_void_other_miners(self):
        from danilabs_validator.quality import SCHEMA as AUDIT_SCHEMA, qualified_candidates
        verifier=Keypair.create_from_seed('0x'+'33'*32)
        report=validated();base=report['miners'][0]
        report['miners']+=[base|{'uid':uid,'hotkey':f'peer-{uid}'} for uid in (59,60)]
        identities=IDENTITY|{f'peer-{uid}':{'uid':uid,'registration_block':100} for uid in (59,60)}
        def row(uid,index,output,decode):
            return {'request_id':f'audit-{uid}-{index}','uid':uid,'model_id':'openai/gpt-oss-20b',
                    'finished_at':report['window_start'],'input_tokens':100,'output_tokens':output,
                    'ttft_ms':200,'decode_ms':decode,'token_count_verified':True,'correctness_verified':True}
        def run(samples):
            body=json.dumps({'schema':AUDIT_SCHEMA,'report_sha256':report['report_sha256'],'samples':samples}).encode()
            return qualified_candidates(report,identities,body,base64.b64encode(verifier.sign(body)).decode(),
                                        verifier_key=verifier.public_key.hex(),report_key=PUBLIC.hex())
        # A buffered burst (299 tokens in 1 ms) exceeds the maximum decode rate.
        # Two tokens over an hour rounds to zero milli-TPS. Each shares a cohort
        # with two honest miners.
        for output,decode,outlier in [(300,1000,(300,1)),(100,1000,(2,3_600_000))]:
            honest=[row(uid,index,output,decode) for uid in (58,59) for index in range(5)]
            with self.subTest(outlier=outlier):
                result=run(honest+[row(60,index,*outlier) for index in range(5)])
                self.assertEqual(result['candidate_weights'],run(honest)['candidate_weights'])
                self.assertEqual(result['candidate_weights'],[[58,32768],[59,32767]])
                self.assertNotIn(60,[row['uid'] for row in result['scores']])

    def test_tampering_wrong_key_and_unsigned_reports_rejected(self):
        body,headers=signed(document())
        for b,h in [(body+b' ',headers),(body,{}),(body,headers|{'X-Dani-Report-Key-ID':'wrong'})]:
            with self.assertRaises(ReportError):verify(b,h,PUBLIC.hex(),SETTINGS,NOW)

    def test_stale_wrong_chain_and_changed_window_rejected(self):
        for changes in [{'window_start':NOW-1},{'generated_at':NOW+31},{'netuid':3},{'test_mode':True},{'schema':'old'}]:
            d=document();d.update(changes)
            with self.assertRaises(ReportError):verify(*signed(d),PUBLIC.hex(),SETTINGS,NOW)
        prev=validated();d=document();d['miners'][0]['failed_requests']=1
        with self.assertRaises(ReportError):verify(*signed(d),PUBLIC.hex(),SETTINGS,NOW,prev)

    def test_duplicate_json_fields_even_when_signed_are_rejected(self):
        body,headers=signed(document());body=body[:-1]+b',"netuid":2}'
        headers['X-Dani-Report-Signature']=base64.b64encode(KEY.sign(body)).decode()
        with self.assertRaises(ReportError):verify(body,headers,PUBLIC.hex(),SETTINGS,NOW)

    def test_recycled_uid_and_inconsistent_sample_counts_rejected(self):
        identity=deepcopy(IDENTITY);identity['miner-hotkey']['registration_block']=101
        with self.assertRaises(ReportError):score(validated(),identity)
        d=validated();d['miners'][0]['valid_samples']=4
        with self.assertRaises(ReportError):score(d,IDENTITY)

    def test_faster_tps_and_lower_ttft_raise_candidate_share(self):
        d=validated();other=deepcopy(d['miners'][0]);other.update(hotkey='other',uid=59)
        other['models'][0].update(decode_tps_milli=600000,p50_ttft_ms=100)
        d['miners'].append(other)
        result=score(d,IDENTITY|{'other':{'uid':59,'registration_block':100}})
        self.assertEqual(sum(w for _,w in result['candidate_weights']),65535)
        self.assertGreater(dict(result['candidate_weights'])[59],dict(result['candidate_weights'])[58])

    def test_fast_cherry_picker_does_not_outscore_reliable_work(self):
        d=validated();other=deepcopy(d['miners'][0]);other.update(hotkey='other',uid=59,failed_requests=495)
        other['models'][0].update(decode_tps_milli=900000,p50_ttft_ms=1)
        d['miners'].append(other)
        result=score(d,IDENTITY|{'other':{'uid':59,'registration_block':100}})
        weights=dict(result['candidate_weights'])
        self.assertGreater(weights[58],weights[59])
        self.assertFalse(result['reward_eligible'])

    def test_unknown_ping_is_not_invented_zero_latency(self):
        d=validated();d['miners'][0].update(ping_samples=0,p50_gateway_rtt_us=None,p95_gateway_rtt_us=None)
        result=score(d,IDENTITY)['scores'][0]
        self.assertIsNone(result['ping_ms']);self.assertEqual(result['cohorts'][0]['components']['ping'],0)

    def test_no_samples_produces_no_candidate_weights(self):
        d=validated();d['miners'][0].update(models=[],completed_requests=0,valid_samples=0)
        self.assertEqual(score(d,IDENTITY)['candidate_weights'],[])

    def test_terminal_success_reliability_excludes_only_decode_sample_not_delivery(self):
        d=validated();d['miners'][0].update(completed_requests=6,invalid_completed_requests=1)
        result=score(d,IDENTITY)
        self.assertEqual(result['policy_version'],'performance-v5-multimodel-terminal-success-tps50-ttft35-reliability10-ping5')
        self.assertEqual(result['scores'][0]['completion_reliability'],1.0)
        self.assertEqual(result['scores'][0]['valid_samples'],5)
        self.assertEqual(result['candidate_weights'],[[58,65535]])
        # Real failures still reduce reliability, while cancellations do not.
        d['miners'][0].update(failed_requests=2,client_cancellations=20)
        self.assertEqual(score(d,IDENTITY)['scores'][0]['completion_reliability'],.75)

    def test_short_only_successes_do_not_invent_tps_or_candidate_weights(self):
        d=validated();d['miners'][0].update(completed_requests=1,invalid_completed_requests=1,valid_samples=0,models=[])
        result=score(d,IDENTITY)
        self.assertEqual(result['scores'][0]['completion_reliability'],1.0)
        self.assertEqual(result['candidate_weights'],[])

    def test_historical_signed_v1_reports_preserve_v3_score_semantics(self):
        doc=document();doc['metrics_version']='gateway-terminal-v1'
        doc['miners'][0].update(completed_requests=6,invalid_completed_requests=1)
        before=signed(doc)[0]
        d=verify(*signed(doc),PUBLIC.hex(),SETTINGS,NOW)
        result=score(d,IDENTITY)
        self.assertEqual(result['policy_version'],'performance-v3-reliability-gated-tps50-ttft35-reliability10-ping5')
        self.assertEqual(result['scores'][0]['completion_reliability'],round(5/6,6))
        self.assertEqual(before,signed(doc)[0])
        doc['metrics_version']='unknown-version'
        with self.assertRaises(ReportError):verify(*signed(doc),PUBLIC.hex(),SETTINGS,NOW)
        d['metrics_version']='unknown-version'
        with self.assertRaises(ReportError):score(d,IDENTITY)

    def test_cached_report_still_rechecks_current_registration(self):
        client=ReportClient(ReportSettings('https://api.danilabs.ai/v1/validator/reports/latest',PUBLIC.hex()),SETTINGS)
        client.previous=validated();client.result=score(client.previous,IDENTITY)
        client.next_poll=time.monotonic()+60
        chain=Mock();chain.substrate.query.side_effect=[59,'miner-hotkey',101]
        with patch('danilabs_validator.reports.time.time',return_value=NOW):
            with self.assertRaises(ReportError):client.poll(chain,{'source_hash':'fresh','source_block':12000,'last_epoch_block':11000,'epoch_index':30})
        self.assertEqual(chain.substrate.query.call_count,3)

    def test_policy_configuration_requires_pinned_key_and_https(self):
        with tempfile.TemporaryDirectory() as root:
            p=Path(root)/'reports.json';config={'url':'https://api.danilabs.ai/v1/validator/reports/latest','public_key_hex':PUBLIC.hex(),'poll_seconds':60}
            p.write_text(json.dumps(config));self.assertEqual(ReportSettings.load(p,'finney').public_key_hex,PUBLIC.hex())
            p.write_text(json.dumps(config|{'url':'http://api.danilabs.ai/v1/validator/reports/latest'}))
            with self.assertRaises(ReportError):ReportSettings.load(p,'finney')

    def test_report_is_fetched_once_per_finalized_epoch_and_retried_after_transition(self):
        client=ReportClient(ReportSettings('https://api.danilabs.ai/v1/validator/reports/latest',PUBLIC.hex()),SETTINGS)
        client.previous=validated();client.result=score(client.previous,IDENTITY)
        client.opener=Mock();chain=Mock();chain.substrate.query.side_effect=[58,'miner-hotkey',100]
        snapshot={'source_hash':'fresh','source_block':12000,'last_epoch_block':11000,'epoch_index':30}
        with patch('danilabs_validator.reports.time.time',return_value=NOW+1000):
            result=client.poll(chain,snapshot)
        self.assertTrue(result['cached']);client.opener.open.assert_not_called()
        with self.assertRaises(ReportError):
            client.check_epoch(client.previous,chain,snapshot|{'last_epoch_block':11360,'epoch_index':31},Mock(),check_boundaries=False)

    def test_commit_window_carries_wan_once_across_idle_epoch(self):
        wan='Wan-AI/Wan2.2-S2V-14B'
        old=document()
        old['epoch']['index']=26982
        video=old['miners'][0]
        video.update(uid=193,completed_requests=1,valid_samples=0,models=[],
                     non_autoregressive_completed_requests=1,video_ms_by_model={wan:5062})
        latest=document()
        latest.update(report_id='sn2-v2-11360',previous_report_id=old['report_id'],
                      window_start=old['window_end'],window_end=NOW+4260,
                      generated_at=NOW+4290,next_update_estimate=NOW+8610)
        latest['epoch'].update(index=26983,start_block=11000,end_block=11360,
            start_hash=old['epoch']['end_hash'],end_hash='0x'+'77'*32,finalized_block=11365,
            start_time=latest['window_start'],end_time=latest['window_end'])
        text=latest['miners'][0]
        text.update(hotkey='llm',output_tokens_by_model={'openai/gpt-oss-20b':1505})
        fleet=dict(observed_at=NOW,miners=[dict(m,model_id=model,reward_approved=True,
            paused=False,restricted=False) for m,model in [(text,'openai/gpt-oss-20b'),(video,wan)]])
        client=ReportClient(ReportSettings('https://api.danilabs.ai/v1/validator/reports/latest',
                            PUBLIC.hex(),reward_mode='platform_json'),SETTINGS)
        client.previous=verify(*signed(latest),PUBLIC.hex(),SETTINGS,NOW+4300)
        chain=Mock()
        snapshot=dict(source_hash='head',source_block=12000,last_epoch_block=11360,
                      epoch_index=26983,owner={'uid':14})
        client.opener=MagicMock()
        response=client.opener.open.return_value.__enter__.return_value
        response.read.return_value,response.headers=signed(old)
        chain.substrate.get_block_hash.side_effect=lambda b:{11005:old['epoch']['finalized_hash'],
            11000:old['epoch']['end_hash'],10640:old['epoch']['start_hash'],10999:'parent'}[b]
        checks=[10640,26982,360,old['window_start']*1000,old['window_end']*1000]
        def units(since):
            result=client.poll(chain,snapshot,since=since)
            return {m['uid']:m['output_units'] for m in result['platform_scoring']['scores']}
        with patch('danilabs_validator.platform_rewards.verify_fleet',return_value=fleet), \
             patch('danilabs_validator.reports.weight_preview'):
            pins=[58,'llm',100,193,'miner-hotkey',100]
            chain.substrate.query.side_effect=checks+pins+pins+pins[:-1]+[101]+pins[:3]
            self.assertEqual(units(10640),{193:2531,58:1505})
            fleet['miners'][1]['model_id']='another-video-model'
            self.assertEqual(units(10640),{193:2531,58:1505})
            self.assertEqual(units(10640),{58:1505})  # replaced registration
            self.assertEqual(units(11000),{58:1505})
            with self.assertRaises(ReportError):
                units(11360)
            # An old signed epoch in the unrevealed interval must defer v7.
            del video['ready_minutes_24h']
            response.read.return_value,response.headers=signed(old)
            chain.substrate.query.side_effect=checks+pins
            with self.assertRaisesRegex(ReportError,'Invalid metric count'):
                units(10640)

    def test_prior_report_gap_defers_window(self):
        client=ReportClient(ReportSettings('https://example.org/latest',PUBLIC.hex()),SETTINGS)
        client.fetch=Mock(return_value=validated())
        with self.assertRaises(ReportError):
            list(client.prior_reports(validated(),Mock(),{'source_block':12000},10280,Mock()))

    def test_reassigned_uid_in_signed_report_and_fleet(self):
        client=ReportClient(ReportSettings('https://example.org/latest',PUBLIC.hex(),
                            reward_mode='platform_json'),SETTINGS)
        snapshot=dict(source_hash='head',source_block=12000,last_epoch_block=11000,
                      epoch_index=30,owner={'uid':14})
        chain=Mock()
        def query(module,name,args,block_hash):
            self.assertEqual(block_hash,'head')
            if name=='Uids':return 58 if args[1]=='miner-hotkey' else None
            return {'Keys':'miner-hotkey','BlockAtRegistration':100}[name]
        chain.substrate.query.side_effect=query
        doc=document()
        current=doc['miners'][0]
        current.update(output_tokens_by_model={'text':1505})
        retired=dict(current,hotkey='old',registration_block=50,output_tokens_by_model={'text':9000})
        doc['miners'].append(retired)
        client.opener=MagicMock()
        response=client.opener.open.return_value.__enter__.return_value
        def run(fleet_change=None):
            report=client.previous=verify(*signed(doc),PUBLIC.hex(),SETTINGS,NOW)
            fleet=dict(schema='danilabs.validator-fleet.v2',network='finney',genesis=FINNEY_GENESIS,
                       netuid=2,observed_at=NOW,valid_until=NOW+60,gateway_status='online',
                       report_sha256=report['report_sha256'],miners=[
                       dict(uid=58,hotkey=m['hotkey'],registration_block=m['registration_block'],
                            model_id='text',connected=True,ready=True,ready_slots=1,paused=False,
                            reward_approved=True,restricted=False) for m in doc['miners']])
            if fleet_change:fleet['miners'][1].update(fleet_change)
            response.read.return_value,response.headers=signed(fleet)
            with patch('time.time',return_value=NOW),patch('danilabs_validator.reports.weight_preview'):
                return client.poll(chain,snapshot,since=10640)
        for _ in range(2):
            result=run()
            self.assertEqual(result['candidate_weights'],[[58,65535]])
            self.assertEqual(result['platform_scoring']['scores'][0]['output_units'],1505)
            self.assertEqual(client.identities,IDENTITY)
            self.assertEqual(result['registration_filter']['excluded_miners'][0]['registration_block'],50)
            self.assertEqual(client.previous['miners'],doc['miners'])
            doc['miners'].reverse()
        for bad in [dict(registration_block=100),dict(hotkey='miner-hotkey'),dict(ready_slots=-1)]:
            with self.assertRaises(ReportError):run(bad)
        for bad in [dict(registration_block=100),dict(hotkey='miner-hotkey'),dict(valid_samples=6)]:
            doc['miners'][1]=retired|bad
            with self.assertRaises(ReportError):run()

    def test_discarded_history_uses_pinned_archive_only_for_missing_evidence(self):
        client=ReportClient(ReportSettings('https://example.org/latest',PUBLIC.hex()),SETTINGS)
        chain=Mock();report=validated();e=report['epoch']
        chain.substrate.get_block_hash.side_effect=lambda b:{11005:e['finalized_hash'],
            11000:e['end_hash'],10640:e['start_hash'],10999:'parent'}[b]
        snap=dict(source_block=12000,last_epoch_block=11000,epoch_index=30)
        discarded=StateDiscardedError('pruned')
        with patch('danilabs_validator.reports.create_substrate') as connect:
            archive=connect.return_value
            archive.get_block_hash.return_value=FINNEY_GENESIS
            chain.substrate.query.side_effect=[discarded,30,360,discarded,e['end_time']*1000]
            chain.substrate.get_block.side_effect=discarded
            archive.query.side_effect=[10640,e['start_time']*1000]
            def check():
                with client.historical_reads(chain) as read:
                    client.check_epoch(report,chain,snap,read,check_boundaries=True)
            check()
            self.assertEqual(archive.query.call_args_list,chain.substrate.query.call_args_list[::3])
            archive.close.assert_called_once()
            chain.substrate.query.side_effect=[discarded,31,360]
            archive.query.side_effect=[10640]
            with self.assertRaises(ReportError):check()
            chain.substrate.query.side_effect=[discarded]
            archive.query.side_effect=discarded
            with self.assertRaises(StateDiscardedError):check()
            self.assertEqual(archive.close.call_count,3)
            chain.substrate.query.side_effect=TimeoutError()
            with self.assertRaises(TimeoutError):check()
            self.assertEqual(connect.call_count,3)

    def test_missing_block_body_retries_only_missing_timestamps(self):
        client=ReportClient(ReportSettings('https://example.org/latest',PUBLIC.hex()),SETTINGS)
        chain=Mock();report=validated();e=report['epoch']
        chain.substrate.get_block_hash.side_effect=lambda b:{11005:e['finalized_hash'],
            11000:e['end_hash'],10640:e['start_hash'],10999:'parent'}[b]
        snap=dict(source_block=12000,last_epoch_block=11000,epoch_index=30)
        chain.substrate.get_block.return_value=None
        def check(stamp):
            chain.substrate.query.side_effect=[10640,30,360,stamp,e['end_time']*1000]
            with client.historical_reads(chain) as read:
                client.check_epoch(report,chain,snap,read,check_boundaries=True)
        with patch('danilabs_validator.reports.create_substrate') as connect:
            archive=connect.return_value
            archive.get_block_hash.return_value=FINNEY_GENESIS
            with self.assertRaises(TimeoutError):check(TimeoutError())
            with self.assertRaises(ReportError):check(e['end_time']*1000)
            connect.assert_not_called()
            archive.query.return_value=e['start_time']*1000
            for missing in (None,0,StateDiscardedError('pruned')):
                check(missing)
                archive.query.assert_called_with('Timestamp','Now',[],block_hash=e['start_hash'])
            archive.get_block.return_value=None
            for invalid in (None,e['end_time']*1000):
                archive.query.return_value=invalid
                with self.assertRaises(ReportError):check(None)

    def test_archive_is_shared_for_backfill_and_never_used_on_localnet(self):
        client=ReportClient(ReportSettings('https://example.org/latest',PUBLIC.hex()),SETTINGS)
        chain=Mock()
        chain.substrate.query.side_effect=StateDiscardedError('pruned')
        with patch('danilabs_validator.reports.create_substrate') as connect:
            archive=connect.return_value
            archive.get_block_hash.return_value=FINNEY_GENESIS
            archive.query.side_effect=[10,20]
            with client.historical_reads(chain) as read:
                self.assertEqual([read(lambda node:node.query()) for _ in range(2)],[10,20])
            archive.close.assert_called_once()
            client.settings=replace(SETTINGS,network='localnet',expected_genesis='local')
            with client.historical_reads(chain) as read, self.assertRaises(StateDiscardedError):
                read(lambda node:node.query())
            connect.assert_called_once()

    def test_epoch_boundaries_checked_against_independent_chain(self):
        client=ReportClient(ReportSettings('https://api.danilabs.ai/v1/validator/reports/latest',PUBLIC.hex()),SETTINGS)
        chain=Mock();report=validated();e=report['epoch']
        chain.substrate.get_block_hash.side_effect=lambda block:{11005:e['finalized_hash'],11000:e['end_hash'],10640:e['start_hash'],10999:'parent'}[block]
        chain.substrate.query.side_effect=[10640,30,360,e['start_time']*1000,e['end_time']*1000]
        snapshot={'source_hash':'fresh','source_block':12000,'last_epoch_block':11000,'epoch_index':30}
        def check():
            with client.historical_reads(chain) as read:
                client.check_epoch(report,chain,snapshot,read,check_boundaries=True)
        check()
        with patch('danilabs_validator.reports.create_substrate') as connect:
            archive=connect.return_value
            archive.get_block_hash.return_value=FINNEY_GENESIS
            for observed in ([10640,0,360],[0,0,360]):
                chain.substrate.query.side_effect=[*observed,e['start_time']*1000,e['end_time']*1000]
                archive.query.side_effect=[v for v,actual in zip([10640,30,360],observed) if not actual]
                check()
                self.assertEqual(archive.query.call_args_list[-1],chain.substrate.query.call_args_list[-4])
            self.assertEqual(archive.close.call_count,2)
            chain.substrate.query.side_effect=[10640,31,360]
            with self.assertRaises(ReportError):check()
            self.assertEqual(connect.call_count,2)
            chain.substrate.query.side_effect=[0,0,360]
            archive.query.side_effect=[10640,29,360]
            with self.assertRaises(ReportError):check()
            chain.substrate.query.side_effect=[0,0,360]
            archive.get_block_hash.return_value='wrong'
            with self.assertRaisesRegex(ReportError,'genesis'):check()
        chain.substrate.get_block_hash.return_value='wrong';chain.substrate.get_block_hash.side_effect=None
        with self.assertRaises(ReportError):check()

    def test_unsigned_weight_preview_checks_constraints_without_signing(self):
        chain=Mock();chain.substrate.compose_call.return_value.data.data=b'encoded-runtime-call'
        snapshot={'source_hash':'finalized','source_block':12000,'min_allowed_weights':1,'max_weight_limit':65535,
            'weights_version':1,'weights_rate_limit':10,'reveal_period_epochs':2,
            'validator':{'validator_permit':True,'stake_weight_raw':100,'last_update':11900}}
        result=weight_preview(score(validated(),IDENTITY),chain,snapshot,SETTINGS)
        self.assertTrue(result['candidate_limits_pass']);self.assertFalse(result['signed']);self.assertFalse(result['submitted'])
        self.assertEqual(result['unsigned_runtime_calls'][0]['function'],'set_weights')
        chain.substrate.create_signed_extrinsic.assert_not_called();chain.substrate.submit_extrinsic.assert_not_called()
        snapshot['max_weight_limit']=100
        result=weight_preview(score(validated(),IDENTITY),chain,snapshot,SETTINGS)
        self.assertFalse(result['candidate_limits_pass']);self.assertEqual(result['unsigned_runtime_calls'],[])

    def test_unsigned_commit_reveal_preview_has_both_runtime_calls(self):
        chain=Mock();chain.substrate.compose_call.return_value.data.data=b'encoded-runtime-call'
        snapshot={'source_hash':'finalized','source_block':12000,'min_allowed_weights':1,'max_weight_limit':65535,
            'weights_version':1,'weights_rate_limit':10,'reveal_period_epochs':2,
            'validator':{'validator_permit':True,'stake_weight_raw':100,'last_update':11900}}
        settings=replace(SETTINGS,weight_submission_mode='legacy-commit-reveal',validator_hotkey=KEY.ss58_address)
        result=weight_preview(score(validated(),IDENTITY),chain,snapshot,settings)
        self.assertEqual([r['function'] for r in result['unsigned_runtime_calls']],['commit_weights','reveal_weights'])
        self.assertFalse(result['policy_allows_miner_weights'])
        chain.substrate.create_signed_extrinsic.assert_not_called();chain.substrate.submit_extrinsic.assert_not_called()

    def test_endpoint_outage_does_not_interrupt_burn_worker(self):
        snapshot={'source_block':1,'source_hash':'hash'}
        with tempfile.TemporaryDirectory() as root:
            settings=replace(SETTINGS,state_file=str(Path(root)/'worker.json'))
            client=Mock();client.poll.side_effect=OSError('outage')
            with patch('danilabs_validator.worker.FinalizedChain') as chain,patch('danilabs_validator.worker.assess') as assess,patch('danilabs_validator.worker.request_burn') as burn,patch('danilabs_validator.reports.ReportSettings.load'),patch('danilabs_validator.reports.ReportClient',return_value=client):
                chain.return_value.snapshot.return_value=snapshot
                assess.return_value={'burn_guard':{'checks_passed':True},'last_epoch_100_percent_miner_burn_verified':True}
                burn.return_value={'status':'maintained'}
                self.assertEqual(run(settings,'unused',count=1),0)
                burn.assert_called_once()
            state=json.loads(Path(settings.state_file).read_text())
            self.assertEqual(state['status'],'healthy');self.assertEqual(state['report_scoring']['status'],'unavailable')
            self.assertIsNone(state['report_scoring']['candidate_weights'])

    def test_score_worker_health_requires_fresh_matching_report_without_signer(self):
        snapshot={'genesis':FINNEY_GENESIS,'netuid':2,'source_hash':'hash','source_block':2,'last_epoch_block':1}
        verified={'status':'ready','report_id':'report-1','epoch_end_block':1,'weights_submitted':False}
        with tempfile.TemporaryDirectory() as root:
            settings=replace(SETTINGS,state_file=str(Path(root)/'worker.json'))
            with patch('danilabs_validator.worker.FinalizedChain') as chain, \
                    patch('danilabs_validator.worker.request_burn') as burn, \
                    patch('danilabs_validator.reports.ReportSettings.load'), \
                    patch('danilabs_validator.reports.ReportClient') as client, patch('builtins.print') as output:
                chain.return_value.snapshot.return_value=snapshot
                client.return_value.poll.return_value=verified
                since=datetime.now(timezone.utc)
                self.assertEqual(run(settings,None,count=1),0)
                burn.assert_not_called()
                event=json.loads(output.call_args.args[0])
                self.assertEqual(event['report']['report_id'],'report-1')
                self.assertEqual(event['finalized_block'],2)
                self.assertNotIn('snapshot',event)
            state=json.loads(Path(settings.state_file).read_text())
            self.assertTrue(healthy(state,'development',mode='score',since=since))
            self.assertFalse(healthy(state,'development',mode='score',since=datetime.now(timezone.utc)))
            self.assertFalse(healthy(state,'development'))
            state['report_scoring']['epoch_end_block']=0
            self.assertFalse(healthy(state,'development',mode='score'))
