"""Explicit, temporary 90/10 qualification allocation with registration pins."""
import re
import time

from .chain import value
from .custody import CustodyError


def validate(allocation):
    fields = {'uid', 'hotkey', 'registration_block', 'start_at', 'stop_at', 'restore_by'}
    if not isinstance(allocation, dict) or set(allocation) != fields:
        raise CustodyError('Invalid qualification allocation fields')
    integers = fields - {'hotkey'}
    if any(type(allocation[k]) is not int or allocation[k] < 0 for k in integers):
        raise CustodyError('Invalid qualification allocation numbers')
    if (allocation['uid'] > 65535 or not isinstance(allocation['hotkey'], str)
            or not re.fullmatch(r'[1-9A-HJ-NP-Za-km-z]{48}', allocation['hotkey'])
            or not 0 < allocation['stop_at'] - allocation['start_at'] <= 86400
            or not 10800 <= allocation['restore_by'] - allocation['stop_at'] <= 14400):
        raise CustodyError('Invalid qualification identity or restoration window')


def row(signer, snapshot, *, pending=None, for_status=False):
    if signer.policy.reward_reports_config is not None:
        from .performance_allocation import row as performance_row
        return performance_row(signer, snapshot, pending=pending)
    owner = snapshot['owner']['uid']
    full = ([owner], [65535])
    allocation = signer.policy.qualification_allocation
    if pending is not None and 'uids' not in pending and 'values' not in pending:
        return full
    if pending is not None and (pending.get('uids'), pending.get('values')) == full:
        return full
    now = int(time.time())
    if pending is None and (allocation is None or not allocation['start_at'] <= now < allocation['stop_at']):
        return full
    if allocation is None:
        raise CustodyError('Pending allocation requires its approved policy')
    validate(allocation)
    mixed = ([owner, allocation['uid']], [58982, 6553])
    if pending is not None:
        if ((pending.get('uids'), pending.get('values')) != mixed
                or pending.get('allocation') != allocation):
            raise CustodyError('Pending allocation differs from the approved policy')
        if now >= allocation['restore_by' if for_status else 'stop_at']:
            raise CustodyError('Qualification allocation window has closed')
    if owner == allocation['uid']:
        raise CustodyError('Qualification miner must differ from the owner')
    chain = signer.chain.substrate
    args = {'block_hash': snapshot['source_hash']}
    n, uid = signer.settings.netuid, allocation['uid']
    mapped = value(chain.query('SubtensorModule', 'Keys', [n, uid], **args))
    registered = value(chain.query('SubtensorModule', 'BlockAtRegistration', [n, uid], **args))
    reverse = value(chain.query('SubtensorModule', 'Uids', [n, allocation['hotkey']], **args))
    if (mapped != allocation['hotkey'] or registered != allocation['registration_block'] or reverse != uid):
        if pending is None:
            return full
        raise CustodyError('Qualification miner registration changed')
    if snapshot['min_allowed_weights'] > 2 or snapshot['max_weight_limit'] < 58982:
        raise CustodyError('Qualification row is incompatible with chain weight limits')
    return mixed


def matches(snapshot, uids, weights):
    # Runtime stores rows normalized to their maximum, rather than their sum.
    if (not uids or len(uids) != len(weights) or len(set(uids)) != len(uids)
            or any(type(w) is not int or not 0 < w <= 65535 for w in weights)):
        return False
    actual = dict(snapshot['validator']['weights_raw'] or [])
    maximum = max(weights)
    expected = {uid: int(weight * 65535 / maximum) for uid, weight in zip(uids, weights)}
    return set(actual) == set(expected) and all(abs(actual[k] - expected[k]) <= 1 for k in expected)
