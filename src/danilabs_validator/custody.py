"""Encrypted hotkey custody and separately approved, root-owned signing policy."""
from __future__ import annotations

from dataclasses import dataclass, fields
import json
import os
from pathlib import Path
import re
import secrets
import stat

from .config import FINNEY_GENESIS, LOCALNET_GENESIS, Settings

RUNTIME_REVIEWS = {
    482: '8cf229f8ef969389d054a4c161b53ffd164a041f',
    484: '5749dbfbe4a78ccd3938d46ffae45e059488feb7',
    486: '72323e13249c9e25c7e792a2b3c08502c84651d5',
    488: 'b6a81d144078eac18bd25c3af7cb31579bb670f3',
    490: 'd967d13588834f4f5aaa8ef4c8fc1a865d581462',
    491: 'be3a11b1a5300bb58d6fbad3c629e4a926bb2f44',
    492: '541a50d38764acdce23578bd8ba54f80156ffb2a',
    493: '8b407e40988ea7a251abb6dbc07a9ab7d602b740',
    494: 'a68c6e8c65411a842fbf69269dc385aa13041391',
    495: 'e536e6bf4bfa58f1ec4506dff0147e1f9b1c1900',
    497: '24e1fc7b12ea7ce9d390925dac602ba961997824',
    498: '24df82f16984c684f0380344c27c3715995cb1dd',
    499: '3efc1d78cd9f64f8e27a40cada82669295782f5f',
    501: '5e9fae3aaddeb94f1501307b49ec7f4edede1bfb',
}
RUNTIME_CODE_HASHES = {
    488: '0x3147daab804046184359d8a929cb333d75f490323b9e1327887a172c64eafa94',
    490: '0x32a16fe6163e49ae26ade2413e80b14d641c56ab4d3246d4d39013b688369d54',
    491: '0x4201278656a17aff924ca24123c8e5866d569a84a7150bb0372bc7078fc6173c',
    492: '0x22786f72f280dc968f38a10627c085eaf3ea530dd3a1621a4776882851ac3d8e',
    493: '0x51adea39b16a2b9d60b58d430246d49312f1111b74607edc1166e47a73de4591',
    494: '0x1735bc231789bead3ab3edfa583f3c9a95aaf7643adcc906ea224a7761a303ca',
    495: '0x7f4f60f27f1cbdb92a8413d8280217789229f54189e48a501ada2d25f4c7edf7',
    497: '0x1ef826aebed0d77300b7da09d4e3b23ad507317d72c8c01d827537643dbf2c15',
    498: '0x40d46b2ecf0242659b043822302ba9a9932ef7839bf65ef349706747c911121d',
    499: '0x394fd5613fb6a726d1c9814e71db722921d5ecffc91bc815a0e8cfbf28a5789c',
    501: '0x5d6b4485af2db94738d748cbd66a01667e79cc4eb8ea62925b3dddac5c836902',
}


class CustodyError(RuntimeError):
    """A deliberately public error; never carries passwords or native key errors."""


@dataclass(frozen=True)
class SignerPolicy:
    enabled: bool = False
    network: str = 'localnet'
    expected_genesis: str = LOCALNET_GENESIS
    netuid: int | None = None
    runtime_spec: int = 482
    runtime_source_commit: str = RUNTIME_REVIEWS[482]
    version_key: int = 0
    keyfile: str = '/var/lib/dani-signer/keys/localnet-validator'
    refresh_blocks: int = 20
    qualification_allocation: dict | None = None
    reward_reports_config: str | None = None
    reward_burn_bps: int = 10000

    def validate(self, settings):
        settings.validate()
        if type(self.enabled) is not bool:
            raise CustodyError('Policy enabled must be a boolean')
        if (self.network, self.expected_genesis, self.netuid) != (
                settings.network, settings.expected_genesis, settings.netuid):
            raise CustodyError('Signing policy does not match the configured chain/subnet')
        expected = {'finney': FINNEY_GENESIS, 'localnet': LOCALNET_GENESIS}
        if self.expected_genesis != expected.get(self.network):
            raise CustodyError('Unknown signing network/genesis')
        if RUNTIME_REVIEWS.get(self.runtime_spec) != self.runtime_source_commit:
            raise CustodyError('Runtime requires a separate source review')
        if type(self.version_key) is not int or not 0 <= self.version_key < 2**64:
            raise CustodyError('Invalid policy weight version')
        if type(self.refresh_blocks) is not int or not 1 <= self.refresh_blocks <= 10000:
            raise CustodyError('Invalid refresh interval')
        if not Path(self.keyfile).is_absolute():
            raise CustodyError('The encrypted hotkey path must be absolute')
        if self.qualification_allocation is not None:
            from .qualification_allocation import validate
            validate(self.qualification_allocation)
        if type(self.reward_burn_bps) is not int or not 0 <= self.reward_burn_bps <= 10000:
            raise CustodyError('Invalid reward allocation basis points')
        if self.reward_reports_config is not None:
            if not Path(self.reward_reports_config).is_absolute() or self.qualification_allocation is not None:
                raise CustodyError('Reward reports require an absolute configuration and an exclusive allocation mode')
        elif self.reward_burn_bps != 10000:
            raise CustodyError('Miner rewards require a configured validator report policy')
        if self.enabled:
            names = ('expected_owner_hotkey', 'expected_owner_coldkey',
                     'expected_owner_registration_block', 'validator_hotkey',
                     'expected_validator_registration_block', 'expected_validator_coldkey')
            if any(getattr(settings, name) is None for name in names):
                raise CustodyError('Activation requires every registration and coldkey pin')


def trusted_config(path):
    """Only the root-owned deployment configuration can authorize real signing."""
    target = Path(path)
    if not target.is_absolute() or target.resolve() != target:
        raise CustodyError('Configuration must use an absolute path without symlinks')
    for candidate in (target, *target.parents):
        info = candidate.stat()
        if info.st_uid != 0 or stat.S_IMODE(info.st_mode) & 0o022:
            raise CustodyError('Signing configuration and parents must be root-owned and not writable by others')
    return json.loads(target.read_text())


def load_policy(path, settings, *, settings_path):
    trusted_config(settings_path)
    doc = trusted_config(path)
    if not isinstance(doc, dict) or set(doc) - {x.name for x in fields(SignerPolicy)}:
        raise CustodyError('Unknown signer policy fields')
    result = SignerPolicy(**doc)
    result.validate(settings)
    return result


class EncryptedHotkey:
    """Never writes decrypted keys or saves a password in argv/environment/state."""
    def __init__(self, path, public_ss58):
        self.path = Path(path)
        self.public_ss58 = public_ss58
        self._pair = None

    @property
    def is_unlocked(self):
        return self._pair is not None

    def _encrypted_bytes(self):
        if not self.path.is_absolute():
            raise CustodyError('Hotkey path must be absolute')
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 16384):
                raise CustodyError('Hotkey must be a signer-owned regular file with mode 600')
            # Parent directories must not let another OS user replace the file.
            for parent in self.path.parents:
                meta = parent.stat()
                mode = stat.S_IMODE(meta.st_mode)
                sticky_root = meta.st_uid == 0 and bool(mode & stat.S_ISVTX)
                if meta.st_uid not in (0, os.geteuid()) or (mode & 0o022 and not sticky_root):
                    raise CustodyError('Hotkey parents must not be writable by another user')
            data = os.read(fd, 16385)
        finally:
            os.close(fd)
        from bittensor_wallet.keyfile import keyfile_data_is_encrypted
        if not keyfile_data_is_encrypted(data):
            raise CustodyError('Plaintext hotkey files are refused')
        return data

    def unlock(self, password):
        self.lock()
        if not isinstance(password, str) or not password or len(password) > 1024:
            raise CustodyError('Unlock failed')
        data = self._encrypted_bytes()
        try:
            from bittensor_wallet import Keypair
            from bittensor_wallet.keyfile import decrypt_keyfile_data, deserialize_keypair_from_keyfile_data
            pair = deserialize_keypair_from_keyfile_data(decrypt_keyfile_data(data, password=password))
            if (pair.ss58_address != self.public_ss58 or pair.crypto_type != 1
                    or pair.ss58_format != 42):
                raise CustodyError('Encrypted key does not match the pinned SR25519 identity')
            challenge = b'DaniLabs signer unlock verification v1:' + secrets.token_bytes(32)
            if not Keypair(ss58_address=self.public_ss58).verify(challenge, pair.sign(challenge)):
                raise CustodyError('Encrypted key failed its local signing check')
        except CustodyError:
            raise
        except Exception:
            raise CustodyError('Unlock failed') from None
        self._pair = pair

    def lock(self):
        self._pair = None

    def signing_key(self):
        if self._pair is None:
            raise CustodyError('Signer is locked')
        return self._pair
