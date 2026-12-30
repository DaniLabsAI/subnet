"""Validator-owned IM over signed platform measurements; no transaction writer."""
import base64,hashlib,math,time
from urllib.parse import urlsplit,urlunsplit
from urllib.request import Request
from bittensor_wallet import Keypair
from .reports import MAX_BYTES,ReportError,integer,strict_json

MIN_HISTORY=5
AVAILABILITY_SHARE=.20
POLICY='platform-im-v7-availability'
DAY_MINUTES=1440
VIDEO_UNITS_PER_SECOND=500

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
    seen=set();hotkeys=set();registered=[]
    for miner in doc['miners']:
        fields={'uid','hotkey','registration_block','model_id','connected','ready','paused','ready_slots','restricted','reward_approved'}
        if not isinstance(miner,dict) or set(miner)!=fields:raise ReportError('Invalid fleet miner fields')
        uid=integer(miner['uid'],65535);hotkey=miner['hotkey']
        pin=(uid,integer(miner['registration_block']))
        if not isinstance(hotkey,str) or pin in seen or hotkey in hotkeys:raise ReportError('Duplicate fleet identity')
        seen.add(pin);hotkeys.add(hotkey)
        if any(type(miner[k]) is not bool for k in ('connected','ready','paused','restricted','reward_approved')):
            raise ReportError('Invalid live state')
        integer(miner['ready_slots'],8192)
        if not isinstance(miner['model_id'],str):raise ReportError('Invalid model')
        # A newly enrolled miner can be absent from the previous epoch. It
        # earns nothing until its identity and history enter a finalized report.
        if hotkey in identities and identities[hotkey]!={'uid':uid,'registration_block':miner['registration_block']}:
            raise ReportError('Live miner registration differs from finalized identity')
        if hotkey in identities:registered.append(miner)
    # A recycled UID must never let the retired device override its successor.
    if len({m['uid'] for m in registered})!=len(registered):raise ReportError('Duplicate fleet identity')
    return doc|{'miners':registered}

def normalize(shares):
    total=sum(shares.values())
    if not total:return []
    exact={uid:value/total*65535 for uid,value in shares.items() if value>0}
    units={uid:math.floor(value) for uid,value in exact.items()}
    for uid in sorted(units,key=lambda uid:(-(exact[uid]-units[uid]),uid))[:65535-sum(units.values())]:units[uid]+=1
    return [[uid,units[uid]] for uid in sorted(units) if units[uid]]

def output_units(row):
    videos=integer(row.get('non_autoregressive_completed_requests',0),row['completed_requests'])
    tokens=row.get('output_tokens_by_model',{})
    durations=row.get('video_ms_by_model',{})
    if not isinstance(tokens,dict) or not isinstance(durations,dict) or tokens.keys() & durations.keys():
        raise ReportError('Invalid output measurements')
    video_ms=sum(map(integer,durations.values()))
    output_tokens=sum(map(integer,tokens.values()))
    if (output_tokens>1048576*(row['completed_requests']-videos)
            or video_ms>60000*videos):
        raise ReportError('Output exceeds completed requests')
    return output_tokens+video_ms*VIDEO_UNITS_PER_SECOND/1000


def readiness(row,minutes):
    # Only observed ready minutes can meet MIN_HISTORY. A completed platform
    # switch removes time from the denominator, never creates a ready sample.
    states=integer(row['state_samples'],minutes)
    ready=integer(row['ready_state_samples'],states)
    excused=integer(row.get('switch_minutes'),minutes-ready)
    day_ready=integer(row.get('ready_minutes_24h'),DAY_MINUTES)
    day_excused=integer(row.get('switch_minutes_24h'),DAY_MINUTES-day_ready)
    if (day_ready<ready or day_excused<excused
            or day_ready-ready+day_excused-excused>DAY_MINUTES-minutes):
        raise ReportError('Availability windows disagree')
    if not ready:return 0,0
    return ready/(minutes-excused),day_ready/(DAY_MINUTES-day_excused)


def contributions(report,base,fleet,owner_uid):
    # Delivery and availability are measured over the signed epoch, before scoring.
    eligible={m['uid']:m for m in fleet['miners'] if m['reward_approved'] and m['model_id'].strip()
              and not m['paused'] and not m['restricted'] and m['uid']!=owner_uid}
    stats={m['uid']:m for m in report['miners']}
    scored={m['uid']:m for m in base['scores']}
    minutes=integer(report['window_end'])//60-integer(report['window_start'])//60
    if not 0<minutes<=DAY_MINUTES:raise ReportError('Invalid availability window')
    for uid,row in sorted(stats.items()):
        fraction,rolling=readiness(row,minutes)
        current=eligible.get(uid)
        if (not current or (row['hotkey'],row['registration_block'])!=(current['hotkey'],current['registration_block'])
            or row['state_samples']<MIN_HISTORY or row['ready_state_samples']<MIN_HISTORY
            or row['ping_samples']<MIN_HISTORY or not row['completed_requests']):continue
        history=scored[uid]
        reliability=history['completion_reliability']
        ping=250_000/(250_000+row['p50_gateway_rtt_us'])
        availability=fraction*(.5+.5*rolling)*reliability*(.95+.05*ping)
        if availability<=0:continue
        yield uid,availability,output_units(row),fraction,rolling,history['ping_ms']


def judge(report,base,fleet,owner_uid,prior=()):
    ready={};work={};details={}
    for epoch,metrics in [(report,base),*prior]:
        for uid,availability,units,fraction,rolling,ping in contributions(epoch,metrics,fleet,owner_uid):
            ready[uid]=ready.get(uid,0)+availability
            work[uid]=work.get(uid,0)+units
            details.setdefault(uid,{'uid':uid,'ready_fraction':fraction,'ready_fraction_24h':rolling,'ping_ms':ping})
            details[uid].update(availability_score=ready[uid],output_units=work[uid])
    details=list(details.values())
    w=sum(work.values())
    for detail in details:
        detail['work_share']=detail['output_units']/w if w else 0
    if w:
        a=sum(ready.values())
        shares={uid:AVAILABILITY_SHARE*v/a+(1-AVAILABILITY_SHARE)*work[uid]/w for uid,v in ready.items()}
        basis='delivered_output'
    else:shares=ready;basis='completed_service_readiness'
    candidates=normalize(shares)
    return {'mode':'platform_im','policy_version':POLICY,'basis':basis,'scores':details,
        'candidate_weights':candidates,'reward_eligible':bool(candidates),'eligible_ready_miners':len(ready),
        'minimum_history_samples':MIN_HISTORY,
        'availability_share_with_work':AVAILABILITY_SHARE,'platform_fleet_observed_at':fleet['observed_at'],
        'verification_scope':'publisher_signature_finalized_identity_freshness_and_metric_bounds',
        'execution_proof':'unattested','chain_writes':False,'weights_submitted':False}

def load_candidates(client,report,identities,base,snapshot,prior):
    parsed=urlsplit(client.config.url)
    url=urlunsplit((parsed.scheme,parsed.netloc,'/v1/validator/fleet/v2','',''))
    with client.opener.open(Request(url,headers={'Accept':'application/json','User-Agent':'DaniLabs-Validator/2.0'}),timeout=8) as response:
        fleet=verify_fleet(response.read(MAX_BYTES+1),response.headers,client.config.public_key_hex,
                           client.settings,report,identities)
    return judge(report,base,fleet,snapshot['owner']['uid'],prior)
