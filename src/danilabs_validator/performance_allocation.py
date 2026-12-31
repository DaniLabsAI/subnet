"""Policy-bound allocation from validator-checked finalized miner reports."""
import hashlib
import json

from .chain import value
from .custody import CustodyError, trusted_config
from .reports import ReportClient, ReportSettings
from .weights import allocate_miner_weights


def registration_pins(signer, snapshot, identities):
    chain = signer.chain.substrate
    for miner in identities:
        uid, hotkey = miner['uid'], miner['hotkey']
        args = {'block_hash': snapshot['source_hash']}
        netuid = signer.settings.netuid
        if (value(chain.query('SubtensorModule', 'Keys', [netuid, uid], **args)) != hotkey
                or value(chain.query('SubtensorModule', 'Uids', [netuid, hotkey], **args)) != uid
                or value(chain.query('SubtensorModule', 'BlockAtRegistration', [netuid, uid], **args))
                != miner['registration_block']):
            raise CustodyError('Reward miner registration changed')


def policy_config(signer):
    path = signer.policy.reward_reports_config
    raw = trusted_config(path)
    config = ReportSettings.load(path, signer.settings.network)
    if config.reward_mode!='platform_json' and (not config.quality_verifier_key_hex or not config.quality_evidence_path):
        raise CustodyError('Miner rewards require independent token and correctness evidence')
    if config.burn_bps != signer.policy.reward_burn_bps:
        raise CustodyError('Report and signer reward allocations differ')
    digest = hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return config, digest


def pending_end(pending):
    if pending.get('window_reports'):
        return pending['window_reports'][-1][0]
    # Pre-upgrade commitments pin a single report.
    return pending.get('reward_allocation', {}).get('epoch_end_block')


def row(signer, snapshot, *, pending=None):
    """Keep commit/reveal vectors stable while rechecking every miner identity."""
    owner = snapshot['owner']['uid']
    full = ([owner], [65535])
    if pending is not None and 'reward_allocation' not in pending:
        if ('uids' not in pending and 'values' not in pending
                or (pending.get('uids'), pending.get('values')) == full):
            return full
        raise CustodyError('Pending reward allocation lacks verified provenance')
    config, config_digest = policy_config(signer)
    if pending is not None:
        evidence = pending['reward_allocation']
        if (not isinstance(evidence, dict) or set(evidence) != {
                'config_sha256', 'burn_bps', 'report_id', 'report_sha256',
                'epoch_end_block', 'candidates', 'identities'}
                or evidence['config_sha256'] != config_digest
                or evidence['burn_bps'] != signer.policy.reward_burn_bps):
            raise CustodyError('Reward allocation policy changed')
    else:
        signer.reward_config_sha256 = config_digest
        signer.reward_allocation = None
        signer.window_reports = None
        try:
            client = getattr(signer, 'reward_client', None)
            if client is None or client.config != config:
                client = signer.reward_client = ReportClient(config, signer.settings)
            try:
                if config.reward_mode=='platform_json' and signer.settings.weight_submission_mode=='legacy-commit-reveal':
                    since = pending_end(signer.state.get('pending', {})) or signer.state.get('reward_through')
                    if since == snapshot['last_epoch_block']:
                        signer.reward_status={'status':'awaiting_next_epoch'}
                        return [], []
                    report=client.poll(signer.chain,snapshot,since=since)
                    if since is None:
                        signer.state['reward_through']=client.previous['epoch']['start_block']
                        signer.persist(snapshot)
                    signer.window_reports=report['window_reports']
                else:
                    report = client.poll(signer.chain, snapshot)
            except Exception as exc:
                # Missing proof cannot authorize a new allocation, including full owner weight.
                signer.reward_status = {'status': 'verification_unavailable',
                                        'error_type': type(exc).__name__}
                return [], []
            quality = report.get('platform_scoring') if config.reward_mode=='platform_json' else report.get('quality_scoring')
            quality = quality or {}
            if quality.get('reward_eligible') is not True or not quality.get('candidate_weights'):
                signer.reward_status = {'status': 'awaiting_verified_coverage'}
                return full
            candidates = quality['candidate_weights']
            selected = {uid for uid, _ in candidates}
            identities = [dict(pin, hotkey=key) for key, pin in client.identities.items()
                          if pin['uid'] in selected]
            if len(identities) != len(selected):
                raise CustodyError('Reward identity coverage is incomplete')
            evidence = {'config_sha256': config_digest, 'burn_bps': signer.policy.reward_burn_bps,
                'report_id': report['report_id'], 'report_sha256': report['report_sha256'],
                'epoch_end_block': report['epoch_end_block'], 'candidates': candidates,
                'identities': identities}
        except (OSError, ValueError, KeyError, TypeError) as error:
            signer.reward_status = {'status': 'verification_unavailable', 'error_type': type(error).__name__}
            return [], []
    registration_pins(signer, snapshot, evidence['identities'])
    try:
        allocation = allocate_miner_weights(evidence['candidates'], owner, signer.policy.reward_burn_bps)
    except ValueError:
        raise CustodyError('Invalid independently qualified reward vector') from None
    if (len(allocation) < snapshot['min_allowed_weights']
            or any(weight > snapshot['max_weight_limit'] for _, weight in allocation)):
        raise CustodyError('Qualified allocation exceeds finalized chain limits')
    uids, weights = [uid for uid, _ in allocation], [weight for _, weight in allocation]
    if pending is not None:
        if pending.get('uids') != uids or pending.get('values') != weights:
            raise CustodyError('Pending weights differ from the verified reward allocation')
    else:
        signer.reward_allocation = evidence
        signer.reward_status = {'status': 'qualified', 'report_id': evidence['report_id'],
                               'qualified_miners': len(evidence['candidates'])}
    return uids, weights
