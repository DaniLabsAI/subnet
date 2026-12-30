"""Verify signed HTTP measurements and calculate deterministic candidate weights.

No SSH, wallet, signer socket or extrinsic writer exists in this module.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import ssl
import time
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler

import certifi
from async_substrate_interface.errors import StateDiscardedError
from bittensor_wallet import Keypair

from .chain import create_substrate, value
from .config import FINNEY_GENESIS

SCHEMA='danilabs.validator-report.v2'
METRICS='gateway-terminal-v2'
LEGACY_METRICS='gateway-terminal-v1'
LEGACY_POLICY_VERSION='performance-v3-reliability-gated-tps50-ttft35-reliability10-ping5'
POLICY_VERSION='performance-v5-multimodel-terminal-success-tps50-ttft35-reliability10-ping5'
MODEL_POLICY={
    'openai/gpt-oss-20b':{'tps':300,'ttft_ms':500,'budget':1,'context':131072},
    'zai-org/GLM-5.3-Flash':{'tps':200,'ttft_ms':5000,'budget':1,'context':1048576},
}
COMPONENT_WEIGHTS={'tps':.50,'ttft':.35,'reliability':.10,'ping':.05}
MAX_DECODE_TPS_MILLI=100_000_000
MAX_BYTES=2*1024*1024


class ReportError(ValueError):
    pass


def strict_json(raw):
    def pairs(items):
        result={}
        for key,val in items:
            if key in result:raise ReportError('Duplicate JSON field')
            result[key]=val
        return result
    return json.loads(raw,object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ReportError('Non-finite JSON number')))


@dataclass(frozen=True)
class ReportSettings:
    url:str
    public_key_hex:str
    poll_seconds:int=60
    quality_verifier_key_hex:str|None=None
    quality_evidence_path:str|None=None
    burn_bps:int=10000
    reward_mode:str='independent_quality'

    @classmethod
    def load(cls,path,network):
        obj=strict_json(Path(path).read_bytes())
        required={'url','public_key_hex','poll_seconds'}
        quality_fields={'quality_verifier_key_hex','quality_evidence_path'}
        supplied=set(obj)-{'burn_bps','reward_mode'}
        if supplied not in (required,required|quality_fields):raise ReportError('Invalid report configuration fields')
        result=cls(**obj)
        if result.reward_mode not in ('independent_quality','platform_json'):
            raise ReportError('Invalid validator reward mode')
        if result.reward_mode=='platform_json' and quality_fields <= set(obj):
            raise ReportError('Platform IM and separate-verifier modes are exclusive')
        endpoint=urlsplit(result.url)
        if (not endpoint.hostname or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
                or endpoint.path!='/v1/validator/reports/latest'):
            raise ReportError('Expected a credential-free validator report endpoint')
        if network=='finney' and endpoint.scheme!='https':raise ReportError('Finney reports require HTTPS')
        if network=='localnet' and (endpoint.scheme!='http' or endpoint.hostname!='127.0.0.1'):
            raise ReportError('Localnet reports require explicit loopback HTTP')
        if not re.fullmatch('[a-f0-9]{64}',result.public_key_hex):raise ReportError('Pin an sr25519 public key')
        if type(result.poll_seconds) is not int or not 15<=result.poll_seconds<=300:raise ReportError('Invalid report poll interval')
        if type(result.burn_bps) is not int or not 0<=result.burn_bps<=10000:raise ReportError('Invalid report burn basis points')
        if quality_fields <= set(obj) and (
                not isinstance(result.quality_verifier_key_hex,str)
                or not re.fullmatch('[a-f0-9]{64}',result.quality_verifier_key_hex)
                or result.quality_verifier_key_hex==result.public_key_hex
                or not isinstance(result.quality_evidence_path,str)
                or not Path(result.quality_evidence_path).is_absolute()):
            raise ReportError('Pin an independent verifier key and an absolute evidence path')
        return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def verify(body,headers,public_key_hex,settings,now,previous=None):
    if len(body)>MAX_BYTES:raise ReportError('Report exceeds size limit')
    public=bytes.fromhex(public_key_hex)
    key_id=hashlib.sha256(public).hexdigest()[:16]
    if headers.get('X-Dani-Report-Key-ID')!=key_id:raise ReportError('Report key differs from its configured pin')
    try:
        signature=base64.b64decode(headers.get('X-Dani-Report-Signature',''),validate=True)
        if len(signature)!=64 or not Keypair(public_key='0x'+public.hex(),crypto_type=1).verify(body,signature):
            raise ReportError('Invalid report signature')
    except Exception as exc:
        raise ReportError('Report signature is invalid') from exc
    report=strict_json(body)
    if (report.get('schema')!=SCHEMA or report.get('metrics_version') not in (LEGACY_METRICS,METRICS)
            or report.get('network')!=settings.network or report.get('genesis')!=settings.expected_genesis
            or report.get('netuid')!=settings.netuid or report.get('test_mode') is not (settings.network=='localnet')):
        raise ReportError('Report schema or chain pin mismatch')
    start,end,generated,estimate=[report.get(k) for k in ['window_start','window_end','generated_at','next_update_estimate']]
    epoch=report.get('epoch')
    if not isinstance(epoch,dict) or set(epoch)!={'index','start_block','start_hash','end_block','end_hash','start_time','end_time','tempo_blocks','finalized_block','finalized_hash'}:
        raise ReportError('Invalid epoch evidence')
    if (not all(type(v) is int and v>0 for v in [start,end,generated,estimate,epoch['index'],epoch['start_block'],epoch['end_block'],epoch['tempo_blocks'],epoch['finalized_block']])
            or not start<end<=generated-30 or generated>now+30
            or not epoch['start_block']<epoch['end_block']<=epoch['finalized_block']
            or (start,end)!=(epoch['start_time'],epoch['end_time'])
            or estimate!=end+epoch['tempo_blocks']*12+30
            or not all(isinstance(epoch[k],str) and re.fullmatch(r'0x[a-f0-9]{64}',epoch[k]) for k in ['start_hash','end_hash','finalized_hash'])):
        raise ReportError('Report has invalid epoch timing or evidence')
    if report.get('window_basis')!='terminal_accounting_received_chain_epoch_half_open':raise ReportError('Unknown report window semantics')
    report_id=f"sn{settings.netuid}-v2-{epoch['end_block']}"
    if report.get('report_id')!=report_id or report.get('previous_report_id')!=f"sn{settings.netuid}-v2-{epoch['start_block']}":
        raise ReportError('Report ID does not match its epoch')
    digest=hashlib.sha256(body).hexdigest()
    if previous:
        if epoch['end_block']<previous['epoch']['end_block']:raise ReportError('Report rolled back')
        if epoch['end_block']==previous['epoch']['end_block'] and digest!=previous['report_sha256']:raise ReportError('Report changed within an immutable epoch')
    miners=report.get('miners')
    if not isinstance(miners,list) or len(miners)>256:raise ReportError('Invalid miner report list')
    report['report_sha256']=digest
    return report


def integer(v,maximum=2**63-1):
    if type(v) is not int or not 0<=v<=maximum:raise ReportError('Invalid metric count')
    return v


def score(report,identities):
    metrics=report.get('metrics_version')
    if metrics not in (LEGACY_METRICS,METRICS):raise ReportError('Unsupported report metric semantics')
    policy=POLICY_VERSION if metrics==METRICS else LEGACY_POLICY_VERSION
    model_policy=MODEL_POLICY if metrics==METRICS else {'openai/gpt-oss-20b':MODEL_POLICY['openai/gpt-oss-20b']}
    scores=[];cohorts={};seen=set();uids=set()
    for miner in report['miners']:
        hotkey=miner['hotkey'];uid=integer(miner['uid'],65535)
        integer(miner['registration_block'])
        if hotkey in seen or uid in uids:raise ReportError('Duplicate miner identity')
        seen.add(hotkey);uids.add(uid)
        if identities.get(hotkey)!={'uid':uid,'registration_block':miner['registration_block']}:
            raise ReportError('Finalized miner registration differs from report')
        completed,failed,cancelled,invalid,samples=[integer(miner[k]) for k in [
            'completed_requests','failed_requests','client_cancellations','invalid_completed_requests','valid_samples']]
        non_autoregressive=integer(miner.get('non_autoregressive_completed_requests',0))
        if invalid+samples+non_autoregressive!=completed:raise ReportError('Completion counts are inconsistent')
        # A terminal success may have no meaningful decode interval (e.g. one
        # output token). Keep it out of TPS cohorts without calling it a delivery
        # failure. Historical v1 reports retain their original scoring semantics.
        successes=completed if metrics==METRICS else samples
        reliability=successes/(completed+failed) if completed+failed else 0
        ping_samples=integer(miner['ping_samples'])
        ping=miner['p50_gateway_rtt_us']
        p95=miner['p95_gateway_rtt_us']
        if ping_samples:
            integer(ping,120_000_000);integer(p95,120_000_000)
            if not 0<ping<=p95:raise ReportError('Invalid ping distribution')
        elif ping is not None or p95 is not None:raise ReportError('Ping lacks measurement samples')
        states=integer(miner['state_samples']);ready=integer(miner['ready_state_samples'])
        if ready>states:raise ReportError('Invalid observed readiness counts')
        ping_factor=250_000/(250_000+ping) if ping_samples else 0
        parts=[];buckets=set();model_samples=0
        for model in miner['models']:
            model_id=model['model_id'];bucket=model['workload'];key=(model_id,bucket)
            if key in buckets:raise ReportError('Duplicate workload cohort')
            buckets.add(key)
            if not re.fullmatch(r'p_(?:le_1024|le_8192|gt_8192)/o_(?:le_128|le_1024|gt_1024)',bucket):raise ReportError('Unknown workload definition')
            n=integer(model['samples']);model_samples+=n
            tps=integer(model['decode_tps_milli'],MAX_DECODE_TPS_MILLI)/1000
            ttft=integer(model['p50_ttft_ms'],3_600_000)
            p95ttft=integer(model['p95_ttft_ms'],3_600_000)
            tokens=integer(model['output_tokens']);integer(model['input_tokens'])
            if not n or not tps or not 0<=ttft<=p95ttft or tokens<2*n:raise ReportError('Insufficient or inconsistent inference samples')
            target=model_policy.get(model_id)
            if target is None:continue
            components={'tps':tps/(tps+target['tps']),'ttft':target['ttft_ms']/(target['ttft_ms']+ttft),
                        'reliability':reliability,'ping':ping_factor}
            raw=reliability*sum(COMPONENT_WEIGHTS[k]*components[k] for k in COMPONENT_WEIGHTS)
            part={'model_id':model_id,'workload':bucket,'samples':n,'output_tokens':tokens,
                  'decode_tps':tps,'ttft_ms':ttft,'components':components,'raw_score':raw}
            parts.append(part)
            cohorts.setdefault(key,[]).append((uid,raw,tokens))
        if model_samples!=samples:raise ReportError('Model sample counts disagree with completion counts')
        scores.append({'uid':uid,'hotkey':hotkey,'registration_block':miner['registration_block'],
            'valid_samples':samples,'failed_requests':failed,'client_cancellations_excluded':cancelled,
            'completion_reliability':round(reliability,6),'ping_samples':ping_samples,'ping_ms':None if ping is None else ping/1000,
            'observed_ready_fraction':None if not states else ready/states,'cohorts':parts})
    shares={uid:0.0 for uid in uids}
    active_models={k[0] for k in cohorts}
    model_budget=sum(model_policy[k]['budget'] for k in active_models)
    for (model,bucket),rows in sorted(cohorts.items()):
        volume=sum(tokens for _,_,tokens in rows)
        model_volume=sum(tokens for (m,_),group in cohorts.items() if m==model for _,_,tokens in group)
        raw_total=sum(raw for _,raw,_ in rows)
        budget=(model_policy[model]['budget']/model_budget)*(volume/model_volume) if model_volume else 0
        for uid,raw,_ in rows:
            shares[uid]+=budget*raw/raw_total if raw_total else 0
    units={uid:math.floor(share*65535) for uid,share in shares.items() if share>0}
    remaining=65535-sum(units.values()) if units else 0
    order=sorted(units,key=lambda uid:(-(shares[uid]*65535-units[uid]),uid))
    for uid in order[:remaining]:units[uid]+=1
    return {'policy_version':policy,'component_weights':COMPONENT_WEIGHTS,'scores':scores,
        'candidate_weights':[[uid,units[uid]] for uid in sorted(units) if units[uid]],
        'chain_writes':False,'weights_submitted':False,'mode':'score_only',
        'report_id':report['report_id'],'report_sha256':report['report_sha256'],'window_end':report['window_end'],
        'epoch_index':report['epoch']['index'],'epoch_end_block':report['epoch']['end_block'],
        'next_update_estimate':report['next_update_estimate'],'quality_verification':'not_provided_by_performance_metrics',
        'reward_eligible':False,'production_weight_gate':'independent_token_and_correctness_verification_required',
        'measurement_trust':{'timing':'gateway_observed','token_counts':'miner_reported','execution':'unattested'}}


def weight_preview(result,chain,snapshot,settings,*,burn_bps=10000):
    """Check and encode proposed calls without a wallet, signature or submission."""
    candidate=result['candidate_weights'];reasons=[]
    allocation=[]
    if result.get('reward_eligible') is True:
        from .weights import allocate_miner_weights
        allocation=allocate_miner_weights(candidate,snapshot['owner']['uid'],burn_bps)
        candidate=allocation
    validator=snapshot.get('validator') or {}
    minimum=snapshot.get('min_allowed_weights');maximum=snapshot.get('max_weight_limit')
    if not candidate:reasons.append('No eligible work in completed epoch')
    if type(minimum) is not int or len(candidate)<minimum:reasons.append('Minimum weight count is not met')
    if type(maximum) is not int or any(weight>maximum for _,weight in candidate):reasons.append('Maximum normalized weight is exceeded or unavailable')
    if validator.get('validator_permit') is not True:reasons.append('Validator permit is absent')
    if type(validator.get('stake_weight_raw')) is not int or validator['stake_weight_raw']<=0:reasons.append('Effective validator stake is unavailable')
    last=validator.get('last_update');rate=snapshot.get('weights_rate_limit')
    due=type(last) is int and type(rate) is int and snapshot['source_block']-last>=rate
    uids=[uid for uid,_ in candidate];weights=[weight for _,weight in candidate]
    version=snapshot.get('weights_version');encodings=[]
    if type(version) is not int:reasons.append('Weight version is unavailable')
    if not reasons:
        if settings.weight_submission_mode=='legacy-commit-reveal':
            from .weights import generate_weight_hash
            # This public all-zero salt is used only for an unsigned encoding test.
            salt=[0]*32
            commitment=generate_weight_hash(address=settings.validator_hotkey,netuid=settings.netuid,
                uids=uids,values=weights,salt=salt,version_key=version)
            calls=[('commit_weights',{'netuid':settings.netuid,'commit_hash':commitment}),
                   ('reveal_weights',{'netuid':settings.netuid,'uids':uids,'values':weights,'salt':salt,'version_key':version})]
        elif settings.weight_submission_mode=='plain':
            calls=[('set_weights',{'netuid':settings.netuid,'dests':uids,'weights':weights,'version_key':version})]
        else:raise ReportError('Unsupported submission mode')
        for function,params in calls:
            call=chain.substrate.compose_call(call_module='SubtensorModule',call_function=function,
                call_params=params,block_hash=snapshot['source_hash'])
            raw=bytes(call.data.data)
            if not raw:raise ReportError('Empty runtime call encoding')
            encodings.append({'function':function,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
    return {'mode':'unsigned_dry_run','candidate_limits_pass':not reasons,'blocked_reasons':reasons,
            'rate_limit_ready_now':due,'unsigned_runtime_calls':encodings,
            'signed':False,'submitted':False,'actual_policy':'signer_policy_controls_submission',
            'preview_burn_bps':burn_bps,'qualified_allocation_weights':allocation,
            'policy_allows_miner_weights':False,'reveal_delay_epochs':snapshot.get('reveal_period_epochs')}


def block_timestamp(substrate, block_hash):
    try:
        stamp=value(substrate.query('Timestamp','Now',[],block_hash=block_hash))
    except StateDiscardedError:
        stamp=None
    if stamp in (None,0):
        # Pruned state can decode as zero. Timestamp.set is in the finalized block itself.
        block=substrate.get_block(block_hash=block_hash)
        if block is None:return None
        timestamps=[]
        for extrinsic in block['extrinsics']:
            call=value(extrinsic)['call']
            if call['call_module']=='Timestamp' and call['call_function']=='set':
                timestamps.extend(arg['value'] for arg in call['call_args'] if arg['name']=='now')
        if len(timestamps)!=1:raise ReportError('Missing or ambiguous block timestamp')
        stamp=timestamps[0]
    if type(stamp) is not int or stamp<=0:raise ReportError('Invalid block timestamp')
    return stamp//1000


class ReportClient:
    def __init__(self,config,settings):
        self.config,self.settings=config,settings
        self.previous=None;self.result=None;self.next_poll=0
        self.history={}
        self.opener=build_opener(ProxyHandler({}),NoRedirect(),HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))

    @contextmanager
    def historical_reads(self,chain):
        # One lazy archive connection for the whole window, including backfill.
        s=chain.substrate
        archive=None

        def historical(read):
            nonlocal archive
            if self.settings.expected_genesis!=FINNEY_GENESIS:return read(s)
            try:
                result=read(s)
                if result not in (None,0):return result
            except StateDiscardedError:
                pass
            # Only replace missing evidence, never a conflicting primary value.
            if archive is None:
                archive=create_substrate('wss://archive.chain.opentensor.ai:443')
                if archive.get_block_hash(0)!=FINNEY_GENESIS:
                    raise ReportError('Archive genesis mismatch')
            return read(archive)

        try:
            yield historical
        finally:
            if archive is not None:archive.close()

    def check_epoch(self,report,chain,snapshot,historical,*,check_boundaries):
        e=report['epoch'];s=chain.substrate
        if (e['end_block']!=snapshot['last_epoch_block'] or e['index']!=snapshot['epoch_index']
                or e['finalized_block']>snapshot['source_block']):
            raise ReportError('Report is not for the latest completed finalized epoch')
        if not check_boundaries:return
        if (s.get_block_hash(e['finalized_block'])!=e['finalized_hash']
                or s.get_block_hash(e['end_block'])!=e['end_hash']
                or s.get_block_hash(e['start_block'])!=e['start_hash']):
            raise ReportError('Report boundaries are not canonical finalized blocks')
        parent=s.get_block_hash(e['end_block']-1)
        if not parent:raise ReportError('Missing finalized epoch parent hash')
        def boundary(name,at):
            return historical(lambda node:value(node.query('SubtensorModule',name,[self.settings.netuid],block_hash=at)))
        if (boundary('LastEpochBlock',parent)!=e['start_block']
                or boundary('SubnetEpochIndex',e['end_hash'])!=e['index']
                or boundary('Tempo',e['end_hash'])!=e['tempo_blocks']
                or historical(lambda node:block_timestamp(node,e['start_hash']))!=report['window_start']
                or historical(lambda node:block_timestamp(node,e['end_hash']))!=report['window_end']):
            raise ReportError('Report epoch differs from independent finalized chain evidence')

    def fetch(self, name, previous=None):
        url=self.config.url.rsplit('/',1)[0]+'/'+name
        req=Request(url,headers={'User-Agent':'DaniLabs-Validator/2.0','Accept':'application/json'})
        with self.opener.open(req,timeout=8) as response:
            return verify(response.read(MAX_BYTES+1),response.headers,self.config.public_key_hex,
                          self.settings,int(time.time()),previous)

    def prior_reports(self, latest, chain, snapshot, since, historical):
        # Walk signed half-open windows backwards. A gap defers the entire new row.
        current=latest
        while current['epoch']['start_block']>since:
            end=current['epoch']['start_block']
            earlier=self.history.get(end)
            if earlier is None:
                earlier=self.fetch(current['previous_report_id'])
                self.check_epoch(earlier,chain,dict(snapshot,last_epoch_block=end,
                    epoch_index=current['epoch']['index']-1),historical,check_boundaries=True)
                self.history[end]=earlier
            if (earlier['window_end']!=current['window_start']
                    or earlier['epoch']['index']+1!=current['epoch']['index']
                    or earlier['epoch']['end_hash']!=current['epoch']['start_hash']):
                raise ReportError('Discontinuous commitment window')
            yield earlier
            current=earlier
        if current['epoch']['start_block']!=since:
            raise ReportError('Invalid commitment window boundary')

    def poll(self,chain,snapshot,*,since=None):
        current_epoch=snapshot['last_epoch_block']
        if self.previous and self.previous['epoch']['end_block']==current_epoch:
            report=self.previous;cached=True
        else:
            if time.monotonic()<self.next_poll:raise ReportError('Waiting to retry epoch report')
            self.next_poll=time.monotonic()+self.config.poll_seconds
            report=self.fetch('latest',self.previous)
            cached=False
        platform_mode=self.config.reward_mode=='platform_json'
        prior=[]
        with self.historical_reads(chain) as historical:
            self.check_epoch(report,chain,snapshot,historical,check_boundaries=not cached)
            if platform_mode and since is not None:
                self.history={end:r for end,r in self.history.items() if end>since}
                prior=list(self.prior_reports(report,chain,snapshot,since,historical))
            else:
                self.history.clear()
        miners=report['miners']
        if platform_mode:
            self.history[current_epoch]=report
            registrations={}
            for epoch in [report,*prior]:
                # A signed window can contain successive registrations of the same UID.
                # Validate even retired rows, but never combine them in a UID score.
                hotkeys=set();seen=set()
                for m in epoch['miners']:
                    pin=(m['uid'],m['registration_block'])
                    if pin in seen or m['hotkey'] in hotkeys:raise ReportError('Duplicate miner identity')
                    seen.add(pin);hotkeys.add(m['hotkey'])
                    registration={'uid':m['uid'],'registration_block':m['registration_block']}
                    score(epoch|{'miners':[m]},{m['hotkey']:registration})
                    registrations[m['hotkey'],m['uid'],m['registration_block']]=m
            miners=registrations.values()
        # Recheck current identity even when the epoch snapshot is cached.
        identities={};excluded=[]
        for miner in miners:
            hotkey=miner['hotkey']
            reported={'uid':miner['uid'],'registration_block':miner['registration_block']}
            def q(name,args):return value(chain.substrate.query('SubtensorModule',name,args,block_hash=snapshot['source_hash']))
            uid=q('Uids',[self.settings.netuid,hotkey])
            if uid is None and platform_mode:
                excluded.append(reported|{'reason':'not_registered_at_finalized_head'})
                continue
            if type(uid) is not int or q('Keys',[self.settings.netuid,uid])!=hotkey:raise ReportError('Finalized UID/hotkey mapping is inconsistent')
            identity={'uid':uid,'registration_block':q('BlockAtRegistration',[self.settings.netuid,uid])}
            if identity!=reported:
                if platform_mode:
                    excluded.append(reported|{'reason':'registration_changed_at_finalized_head'})
                    continue
                raise ReportError('Finalized miner registration differs from report')
            identities[hotkey]=identity
        # Recompute after every finalized identity check; cached scores must not
        # retain a miner that retired during this report's epoch.
        def eligible(epoch):
            return epoch|{'miners':[m for m in epoch['miners'] if identities.get(m['hotkey'])==
                                    {'uid':m['uid'],'registration_block':m['registration_block']}]}
        scoring_report=eligible(report) if platform_mode else report
        result=score(scoring_report,identities)
        preview=result
        if platform_mode:
            from .platform_rewards import load_candidates
            history=[(r,score(r,identities)) for r in map(eligible,prior)]
            result['window_reports']=[[r['epoch']['end_block'],r['report_sha256']]
                                      for r in [*reversed(prior),report]]
            preview=load_candidates(self,scoring_report,identities,result,snapshot,history)
            result=result|{'platform_scoring':preview,'candidate_weights':preview['candidate_weights'],
                'reward_eligible':preview['reward_eligible'],'reward_policy_version':preview['policy_version'],
                'production_weight_gate':'validator_signed_platform_im'}
            result=result|{'registration_filter':{'finalized_source_block':snapshot['source_block'],
                'eligible_miners':len(identities),'excluded_miners':excluded}}
        elif self.config.quality_evidence_path:
            from .quality import load_candidates
            preview=load_candidates(report,identities,self.config)
            result=result|{'quality_scoring':preview}
        result=result|{'submission_preview':weight_preview(preview,chain,snapshot,self.settings,burn_bps=self.config.burn_bps)}
        result=result|{'finalized_source_block':snapshot['source_block'],'finalized_source_hash':snapshot['source_hash']}
        self.identities=identities
        self.previous=report;self.result=result
        return result|{'status':'ready','cached':cached}
