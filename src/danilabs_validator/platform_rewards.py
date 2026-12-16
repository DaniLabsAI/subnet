"""Validator-owned IM over signed platform measurements; no transaction writer."""
import base64,hashlib,math,time
from urllib.parse import urlsplit,urlunsplit
from urllib.request import Request
from bittensor_wallet import Keypair
from .reports import MAX_BYTES,ReportError,integer,strict_json

MIN_HISTORY=5
MIN_WORK_SAMPLES=5
AVAILABILITY_SHARE=.20
POLICY='platform-im-v5-video-output'
GLM='zai-org/GLM-5.3-Flash'
VIDEO_RATES={416:1000,720:4000,768:5000,1080:10000}

def verify_fleet(body,headers,public_key,settings,report,identities,now=None):
    if len(body)>MAX_BYTES:raise ReportError('Fleet evidence exceeds size limit')
    public=bytes.fromhex(public_key)
    if headers.get('X-Dani-Report-Key-ID')!=hashlib.sha256(public).hexdigest()[:16]:
        raise ReportError('Fleet publisher pin differs')
    try:
        signature=base64.b64decode(headers.get('X-Dani-Report-Signature',''),validate=True)
        valid=len(signature)==64 and Keypair(public_key='0x'+public_key,crypto_type=1).verify(body,signature)
    except Exception:valid=False
    if not valid:raise ReportError('Invalid fleet signature')
    doc=strict_json(body)
    required={'schema','network','genesis','netuid','observed_at','valid_until','gateway_status','report_sha256','miners'}
    if (not isinstance(doc,dict) or set(doc)!=required or doc['schema']!='danilabs.validator-fleet.v2'
        or (doc['network'],doc['genesis'],doc['netuid'])!=(settings.network,settings.expected_genesis,settings.netuid)
        or doc['report_sha256']!=report['report_sha256']):raise ReportError('Fleet scope differs from finalized report')
    clock=int(time.time()) if now is None else now
    observed,expires=integer(doc['observed_at']),integer(doc['valid_until'])
    if not 0<expires-observed<=60 or not observed-5<=clock<expires:raise ReportError('Fleet evidence is stale')
    if not isinstance(doc['miners'],list) or len(doc['miners'])>256:raise ReportError('Invalid fleet list')
    if doc['gateway_status'] not in ('online','unavailable','not_configured'):
        raise ReportError('Invalid gateway status')
    seen=set();hotkeys=set()
    for miner in doc['miners']:
        fields={'uid','hotkey','registration_block','model_id','connected','ready','paused','ready_slots','restricted','reward_approved'}
        if not isinstance(miner,dict) or set(miner)!=fields:raise ReportError('Invalid fleet miner fields')
        uid=integer(miner['uid'],65535);hotkey=miner['hotkey']
        if not isinstance(hotkey,str) or uid in seen or hotkey in hotkeys:raise ReportError('Duplicate fleet identity')
        seen.add(uid);hotkeys.add(hotkey)
        if any(type(miner[k]) is not bool for k in ('connected','ready','paused','restricted','reward_approved')):
            raise ReportError('Invalid live state')
        integer(miner['ready_slots'],8192)
        integer(miner['registration_block'])
        if not isinstance(miner['model_id'],str):raise ReportError('Invalid model')
        # A newly enrolled miner can be absent from the previous epoch. It
        # earns nothing until its identity and history enter a finalized report.
        if hotkey in identities and identities[hotkey]!={'uid':uid,'registration_block':miner['registration_block']}:
            raise ReportError('Live miner registration differs from finalized identity')
    return doc

def normalize(shares):
    total=sum(shares.values())
    if not total:return []
    exact={uid:value/total*65535 for uid,value in shares.items() if value>0}
    units={uid:math.floor(value) for uid,value in exact.items()}
    for uid in sorted(units,key=lambda uid:(-(exact[uid]-units[uid]),uid))[:65535-sum(units.values())]:units[uid]+=1
    return [[uid,units[uid]] for uid in sorted(units) if units[uid]]

def video_credit(row, model):
    parts=row.get('video_work',[])
    if not isinstance(parts,list):
        raise ReportError('Invalid video work')
    seen=set()
    duration=credit=0
    for part in parts:
        if not isinstance(part,dict) or not isinstance(part.get('model_id'),str):
            raise ReportError('Invalid video measurement')
        key=(part['model_id'],integer(part.get('tier')))
        ms=integer(part.get('duration_ms'))
        if not key[0].strip() or key[0]==GLM or key[1] not in VIDEO_RATES or key in seen or not ms:
            raise ReportError('Invalid video workload')
        seen.add(key)
        duration+=ms
        if key[0]==model:
            credit+=ms*VIDEO_RATES[key[1]]//1000
    count=integer(row.get('non_autoregressive_completed_requests',0),row['completed_requests'])
    if len(parts)>count or duration>60000*count:
        raise ReportError('Video work exceeds delivered clips')
    return credit


def judge(report,base,fleet,owner_uid):
    # Delivery and availability are measured over the signed epoch, before scoring.
    eligible={m['uid']:m for m in fleet['miners'] if m['reward_approved'] and m['model_id'].strip()
              and not m['paused'] and not m['restricted'] and m['uid']!=owner_uid}
    stats={m['uid']:m for m in report['miners']}
    scored={m['uid']:m for m in base['scores']}
    ready={};work={};details=[];cohorts={}
    video={};glm={}
    for uid,current in sorted(eligible.items()):
        row=stats.get(uid)
        if (not row or (row['hotkey'],row['registration_block'])!=(current['hotkey'],current['registration_block'])
            or row['state_samples']<MIN_HISTORY or row['ready_state_samples']<MIN_HISTORY
            or row['ping_samples']<MIN_HISTORY or not row['completed_requests']):continue
        history=scored[uid];fraction=history['observed_ready_fraction']
        reliability=history['completion_reliability']
        ping=250_000/(250_000+row['p50_gateway_rtt_us'])
        availability=fraction*reliability*(.95+.05*ping)
        if availability<=0:continue
        ready[uid]=availability
        model=current['model_id']
        if model==GLM:
            glm[uid]=integer(row.get('glm_output_tokens',0),1048576*row['completed_requests'])
        credit=video_credit(row,model)
        if credit:
            video[uid]=credit
        parts=[c for c in history['cohorts'] if c['samples']>=MIN_WORK_SAMPLES
               and c['model_id']==current['model_id']]
        for part in parts:
            cohorts.setdefault((part['model_id'],part['workload']),[]).append((uid,part['raw_score']))
        details.append({'uid':uid,'availability_score':availability,
                        'ready_fraction':fraction,'ping_ms':history['ping_ms'],
                        'work_samples':sum(c['samples'] for c in parts)})
    # Normalize competitors within each workload before combining workloads.
    minimum_competitors=min(2,len(ready))
    matched=[rows for rows in cohorts.values() if len(rows)>=minimum_competitors]
    for rows in matched:
        total=sum(value for _,value in rows)
        if total:
            for uid,value in rows:work[uid]=work.get(uid,0)+value/total/len(matched)
    if video:
        # Output sets the GLM pool size. Within GLM retain matched quality scores,
        # falling back to readiness when there are no comparable peers.
        quality={uid:work.get(uid,0) for uid in glm}
        if not sum(quality.values()):
            quality={uid:ready[uid] for uid in glm}
        work=dict(video)
        if quality:
            scale=sum(glm.values())/sum(quality.values())
            work.update({uid:value*scale for uid,value in quality.items()})
        total=sum(work.values())
        work={uid:value/total for uid,value in work.items()}
    for detail in details:detail['work_share']=work.get(detail['uid'],0)
    if work and sum(work.values())>0:
        a,w=sum(ready.values()),sum(work.values())
        shares={uid:AVAILABILITY_SHARE*v/a+(1-AVAILABILITY_SHARE)*work.get(uid,0)/w for uid,v in ready.items()}
        basis='video_and_glm_output' if video else 'service_quality_and_readiness'
    else:shares=ready;basis='completed_service_readiness'
    candidates=normalize(shares)
    return {'mode':'platform_im','policy_version':POLICY,'basis':basis,'scores':details,
        'candidate_weights':candidates,'reward_eligible':bool(candidates),'eligible_ready_miners':len(ready),
        'minimum_history_samples':MIN_HISTORY,'minimum_work_samples':MIN_WORK_SAMPLES,
        'minimum_miners_per_work_cohort':minimum_competitors,
        'availability_share_with_work':AVAILABILITY_SHARE,'platform_fleet_observed_at':fleet['observed_at'],
        'verification_scope':'publisher_signature_finalized_identity_freshness_and_metric_bounds',
        'execution_proof':'unattested','chain_writes':False,'weights_submitted':False}

def load_candidates(client,report,identities,base,snapshot):
    parsed=urlsplit(client.config.url)
    url=urlunsplit((parsed.scheme,parsed.netloc,'/v1/validator/fleet/v2','',''))
    with client.opener.open(Request(url,headers={'Accept':'application/json','User-Agent':'DaniLabs-Validator/2.0'}),timeout=8) as response:
        fleet=verify_fleet(response.read(MAX_BYTES+1),response.headers,client.config.public_key_hex,
                           client.settings,report,identities)
    return judge(report,base,fleet,snapshot['owner']['uid'])
