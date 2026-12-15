"""The runtime's SCALE weight commitment; no HTTP framework or SDK dependency."""
import hashlib

from bittensor_wallet import Keypair


def allocate_miner_weights(candidates, owner_uid, burn_bps):
    """Apply the burn allocation to a normalized qualified-miner vector."""
    unsigned(owner_uid, 2)
    if type(burn_bps) is not int or not 0 <= burn_bps <= 10000:
        raise ValueError('Invalid burn basis points')
    seen = set()
    for uid, weight in candidates:
        unsigned(uid, 2)
        unsigned(weight, 2)
        if uid == owner_uid or uid in seen or not weight:
            raise ValueError('Invalid qualified miner vector')
        seen.add(uid)
    if not candidates:
        return [[owner_uid, 65535]]
    if sum(weight for _, weight in candidates) != 65535:
        raise ValueError('Qualified miner weights must sum to 65535')
    owner_weight = (65535 * burn_bps + 5000) // 10000
    budget = 65535 - owner_weight
    values, remainders = {}, []
    for uid, weight in candidates:
        values[uid], remainder = divmod(weight * budget, 65535)
        remainders.append((-remainder, uid))
    for _, uid in sorted(remainders)[:budget-sum(values.values())]:
        values[uid] += 1
    return ([[owner_uid, owner_weight]] if owner_weight else []) + [
        [uid, values[uid]] for uid in sorted(values) if values[uid]]


def unsigned(value, width):
    if type(value) is not int or not 0 <= value < 1 << (width * 8):
        raise ValueError('Weight commitment integer is out of range')
    return value.to_bytes(width, 'little')


def compact(value):
    # Subnet vectors are bounded well below SCALE's large-integer mode.
    if value < 64:
        return bytes([value << 2])
    if value < 16384:
        return ((value << 2) | 1).to_bytes(2, 'little')
    raise ValueError('Weight commitment vector is too large')


def vector(values):
    return compact(len(values)) + b''.join(unsigned(value, 2) for value in values)


def generate_weight_hash(*, address, netuid, uids, values, salt, version_key):
    if len(uids) != len(values):
        raise ValueError('Weight UIDs and values differ in length')
    public = bytes(Keypair(ss58_address=address).public_key)
    if len(public) != 32:
        raise ValueError('Weight account must be AccountId32')
    encoded = (public + unsigned(netuid, 2) + vector(uids) + vector(values)
               + vector(salt) + unsigned(version_key, 8))
    return '0x' + hashlib.blake2b(encoded, digest_size=32).hexdigest()
