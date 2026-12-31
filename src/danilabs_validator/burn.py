"""Policy-bound signer with encrypted-key custody and bounded qualification."""
from __future__ import annotations

import json
from pathlib import Path
import secrets
import time

from .chain import FinalizedChain, unsigned_newtype, value
from .config import LOCALNET_GENESIS, Settings
from .custody import CustodyError, EncryptedHotkey, SignerPolicy
from .monitor import assess, load_state, save_state


class BurnBlocked(RuntimeError):
    pass


def commitment_hex(raw):
    """SDK9 decodes H256 newtypes as ((byte, ...),), not always as hex."""
    if isinstance(raw, str) and len(raw) == 66 and raw.startswith('0x'):
        try:
            return '0x' + bytes.fromhex(raw[2:]).hex()
        except ValueError:
            return None
    if isinstance(raw, (list, tuple)) and len(raw) == 1:
        return commitment_hex(raw[0])
    if isinstance(raw, (bytes, list, tuple)) and len(raw) == 32:
        if all(type(x) is int and 0 <= x <= 255 for x in raw):
            return '0x' + bytes(raw).hex()
    return None


def preflight(snapshot, settings, previous=None, policy=None):
    if policy is None:
        if settings.network != 'localnet':
            raise BurnBlocked('Finney requires a separately approved signing policy')
        policy = SignerPolicy(enabled=True, netuid=settings.netuid)
    policy.validate(settings)
    if not policy.enabled:
        raise BurnBlocked('Signing is disabled by operator policy')
    report = assess(snapshot, settings, previous, require_burn_row=False)
    reasons = list(report["burn_guard"]["blocked_reasons"])
    if snapshot.get("weights_version") != policy.version_key:
        reasons.append("Weight version differs from the signing policy")
    self_weight = snapshot.get('owner',{}).get('uid') == snapshot.get('validator',{}).get('uid')
    if not self_weight and snapshot.get("min_allowed_weights") not in (0, 1):
        reasons.append("Single burn destination is incompatible with minimum weight count")
    if not self_weight and snapshot.get("max_weight_limit") != 65535:
        reasons.append("Single burn destination is incompatible with maximum weight limit")
    if type(snapshot.get("weights_rate_limit")) is not int or snapshot["weights_rate_limit"] < 0:
        reasons.append("Weight rate limit is unavailable")
    if type(snapshot.get("activity_cutoff")) is not int or snapshot["activity_cutoff"] < 8:
        reasons.append("Activity cutoff is unavailable or too short")
    elif type(snapshot.get('weights_rate_limit')) is int and snapshot['weights_rate_limit'] >= snapshot['activity_cutoff']:
        reasons.append('Rate limit cannot maintain activity before the cutoff')
    if settings.weight_submission_mode == "legacy-commit-reveal":
        for field in ("epoch_index", "reveal_period_epochs"):
            if type(snapshot.get(field)) is not int or snapshot[field] < 0:
                reasons.append(f"Commit/reveal timing unavailable: {field}")
    validator = snapshot.get("validator") or {}
    if validator.get("hotkey") != settings.validator_hotkey:
        reasons.append("Validator key differs from its configured public pin")
    if type(validator.get("stake_weight_raw")) is not int or validator["stake_weight_raw"] <= 0:
        reasons.append("Validator has no effective consensus stake")
    if type(validator.get("last_update")) is not int:
        reasons.append("Validator last update is unavailable")
    if reasons:
        raise BurnBlocked("; ".join(reasons))
    return report


class BurnSigner:
    def __init__(self, settings: Settings, state_file: str, substrate=None, *, policy=None, keys=None, inhibit=None):
        settings.validate()
        if policy is None:
            if settings.network != 'localnet':
                raise BurnBlocked('Finney requires a separately approved signing policy')
            policy = SignerPolicy(enabled=True, netuid=settings.netuid)
        policy.validate(settings)
        self.settings = settings
        self.policy = policy
        self.keys = keys or EncryptedHotkey(policy.keyfile, settings.validator_hotkey)
        self.inhibit = inhibit
        self.chain = FinalizedChain(settings, substrate)
        self.state_file = state_file
        self.state = load_state(state_file) or {}
        self.previous = self.state.get("snapshot")

    def key_status(self):
        paused = bool(self.inhibit and self.inhibit.active())
        if paused:
            self.keys.lock()
        return {'key_locked': not self.keys.is_unlocked, 'signing_enabled':self.policy.enabled,
                'network':self.settings.network, 'public_hotkey':self.settings.validator_hotkey,
                'emergency_locked':paused,
                'emergency_lock_file':str(self.inhibit.path) if self.inhibit else None}

    def check_inhibit(self):
        if self.inhibit and self.inhibit.active():
            self.keys.lock()
            raise BurnBlocked('Emergency lock is active')

    def unlock(self, password):
        # Verify chain identity and operator policy before decrypting a key.
        if not self.policy.enabled:
            raise BurnBlocked('Signing is disabled by operator policy')
        self.check_inhibit()
        snapshot = self.chain.snapshot()
        preflight(snapshot, self.settings, self.previous, self.policy)
        self.keys.unlock(password)
        self.check_inhibit()
        self.persist(snapshot)

    def lock(self):
        self.keys.lock()

    def persist(self, snapshot):
        self.state["snapshot"] = snapshot
        save_state(self.state_file, self.state)
        self.previous = snapshot

    def submit(self, function, params, snapshot):
        if not self.policy.enabled:
            raise BurnBlocked('Signing is disabled by operator policy')
        self.check_inhibit()
        # Recheck finalized identity and runtime immediately before each signature.
        fresh = self.chain.snapshot()
        preflight(fresh, self.settings, snapshot, self.policy)
        s = self.chain.substrate
        if s.get_block_hash(0) != self.settings.expected_genesis:
            raise BurnBlocked("Genesis changed before signing")
        n, uid, version = self.settings.netuid, fresh['owner']['uid'], self.policy.version_key
        from .qualification_allocation import row
        pending = self.state.get('pending', {})
        uids, weights = row(self, fresh, pending=pending if function != 'set_weights' else None)
        if not uids:
            raise BurnBlocked('Reward report unavailable before signing')
        if function == 'set_weights':
            allowed = self.settings.weight_submission_mode == 'plain' and params == {
                'netuid':n, 'dests':uids, 'weights':weights, 'version_key':version}
        elif function == 'reveal_weights':
            pending = self.state.get('pending',{})
            allowed = self.settings.weight_submission_mode == 'legacy-commit-reveal' and params == {
                'netuid':n, 'uids':uids, 'values':weights, 'salt':pending.get('salt'), 'version_key':version}
        elif function == 'commit_weights':
            pending = self.state.get('pending',{})
            from .weights import generate_weight_hash
            expected_hash = generate_weight_hash(address=self.settings.validator_hotkey, netuid=n,
                uids=uids,values=weights,salt=pending.get('salt',[]),version_key=version)
            allowed = (self.settings.weight_submission_mode == 'legacy-commit-reveal'
                and pending.get('commit_hash') == expected_hash
                and params == {'netuid':n,'commit_hash':expected_hash})
        else:
            allowed = False
        if not allowed:
            raise BurnBlocked('Only the policy-bound weight transaction is permitted')
        nonce = s.rpc_request('system_accountNextIndex',[self.settings.validator_hotkey])['result']
        if isinstance(nonce,str):nonce=int(nonce,16)
        if type(nonce) is not int or nonce < 0:
            raise BurnBlocked('Pending account nonce is unavailable')
        self.check_inhibit()
        keypair = self.keys.signing_key()
        if keypair.ss58_address != self.settings.validator_hotkey:
            raise BurnBlocked("Unlocked key differs from the configured identity")
        call = s.compose_call(call_module="SubtensorModule", call_function=function, call_params=params)
        extrinsic = s.create_signed_extrinsic(call=call, keypair=keypair, nonce=nonce, era={"period": 32})
        receipt = s.submit_extrinsic(extrinsic, wait_for_inclusion=True, wait_for_finalization=True)
        if not receipt.is_success:
            raise BurnBlocked('Burn transaction was rejected by the chain')
        result = {"function": function, "extrinsic_hash": receipt.extrinsic_hash,
                  "finalized_inclusion_hash": receipt.block_hash,
                  "source_block": fresh["source_block"], 'source_hash':fresh['source_hash']}
        self.state["last_transaction"] = result
        save_state(self.state_file, self.state)
        return result

    def finish_reveal(self, snapshot):
        from .performance_allocation import pending_end
        pending = self.state.pop('pending')
        end = pending_end(pending)
        if end is not None:
            self.state['reward_through'] = end
        self.state.pop('revealed_row', None)
        if 'reward_allocation' in pending:
            self.state['revealed_row'] = {
                'uids': pending['uids'], 'values': pending['values'],
                'epoch_index': snapshot['epoch_index'],
                'config_sha256': pending['reward_allocation']['config_sha256'],
                'version_key': self.policy.version_key}
        self.persist(snapshot)

    def maintain(self):
        if not self.policy.enabled:
            return {'status':'disabled', **self.key_status()}
        if self.inhibit and self.inhibit.active():
            return {'status':'emergency_locked', **self.key_status()}
        snapshot = self.chain.snapshot()
        report = preflight(snapshot, self.settings, self.previous, self.policy)
        self.persist(snapshot)
        owner = snapshot["owner"]
        validator = snapshot["validator"]
        n = self.settings.netuid
        from .qualification_allocation import row, matches
        uids, weights = row(self, snapshot)
        row_ok = matches(snapshot, uids, weights)
        verified_uids, verified_values = uids, weights
        allocation = self.policy.qualification_allocation
        if allocation and allocation['start_at'] <= int(time.time()) < allocation['restore_by']:
            candidate = {'uids': [owner['uid'], allocation['uid']], 'values': [58982, 6553],
                         'allocation': allocation}
            try:
                allowed_uids, allowed_values = row(self, snapshot, pending=candidate, for_status=True)
                if matches(snapshot, allowed_uids, allowed_values):
                    verified_uids, verified_values = allowed_uids, allowed_values
            except CustodyError:
                pass

        def observation():
            # Allow one grace epoch after the next expected reveal.
            revealed = self.state.get('revealed_row')
            observed_uids, observed_values = verified_uids, verified_values
            if (revealed and self.policy.reward_reports_config and
                    self.settings.weight_submission_mode == 'legacy-commit-reveal' and
                    self.reward_status['status'] in ('qualified', 'awaiting_next_epoch') and
                    revealed['config_sha256'] == self.reward_config_sha256 and
                    revealed['version_key'] == self.policy.version_key and
                    type(revealed.get('epoch_index')) is int and revealed['epoch_index'] >= 0 and
                    0 <= snapshot['epoch_index'] - revealed['epoch_index'] <= snapshot['reveal_period_epochs'] + 2):
                observed_uids, observed_values = revealed['uids'], revealed['values']
            return {"policy_row_verified": matches(snapshot, observed_uids, observed_values),
                    "verified_uids": observed_uids, "verified_values": observed_values}

        common = {"network": self.settings.network, "genesis": self.settings.expected_genesis, "netuid": n,
                  "owner_uid": owner["uid"], "validator_uid": validator["uid"],
                  "finalized_source_block": snapshot["source_block"],
                  "row_100_percent_to_owner": report['burn_guard']['validator_row_100_percent_to_owner'],
                  "desired_uids": uids, "desired_values": weights,
                  **observation(),
                  "reward_policy": getattr(self, 'reward_status', None),
                  "last_transaction": self.state.get("last_transaction"), **self.key_status()}
        if not self.keys.is_unlocked:
            return {**common,'status':'locked'}
        pending = self.state.get("pending")
        if (pending and pending.get('allocation') and self.policy.qualification_allocation
                and int(time.time()) >= self.policy.qualification_allocation['stop_at']):
            self.state['abandoned_qualification_pending'] = self.state.pop('pending')
            self.persist(snapshot)
            return {**common, 'status': 'expired_commit', 'retry_next_poll': True}
        if pending:
            try:
                pending_uids, pending_weights = row(self, snapshot, pending=pending)
            except CustodyError as exc:
                if str(exc) not in ('Qualification miner registration changed',
                                    'Reward miner registration changed', 'Reward allocation policy changed'):
                    raise
                self.state['abandoned_qualification_pending'] = self.state.pop('pending')
                self.persist(snapshot)
                return {**common, 'status': 'expired_commit', 'retry_next_poll': True}
            if pending.get('version_key',0) != self.policy.version_key or pending.get('genesis',self.settings.expected_genesis) != self.settings.expected_genesis:
                raise BurnBlocked('Saved commit requires review after a policy/network change')
            expected = [n, owner["hotkey"], owner["uid"], owner["registration_block"],
                        validator["hotkey"], validator["registration_block"]]
            if pending["identity"] != expected:
                raise BurnBlocked("Pending commit belongs to a different registration")
            commits = value(self.chain.substrate.query(
                "SubtensorModule", "WeightCommits", [n, validator["hotkey"]],
                block_hash=snapshot["source_hash"])) or []
            matching_commits = [x for x in commits if commitment_hex(x[0]) == pending["commit_hash"]]
            match = next((x for x in matching_commits
                          if x[1] + snapshot['reveal_period_epochs'] >= snapshot['epoch_index']),
                         matching_commits[-1] if matching_commits else None)
            if match:
                target_epoch = match[1] + snapshot["reveal_period_epochs"]
                epoch = snapshot["epoch_index"]
                if epoch < target_epoch:
                    return {**common, "status": "pending", "reveal_epoch": target_epoch,
                            "current_epoch": epoch}
                if epoch > target_epoch:
                    self.state.pop("pending")
                    self.persist(snapshot)
                    return {**common, "status": "expired_commit", "retry_next_poll": True}
                transaction = self.submit("reveal_weights", {
                    "netuid": n, "uids": pending_uids, "values": pending_weights,
                    "salt": pending["salt"], "version_key": self.policy.version_key}, snapshot)
                self.finish_reveal(snapshot)
                return {**common, "status": "revealed", "transaction": transaction}
            # A finalized row plus advanced last_update can resolve a reveal whose
            # final receipt was lost during a restart, without changing identity.
            if matches(snapshot, pending_uids, pending_weights) and validator["last_update"] > pending["prepared_block"]:
                self.finish_reveal(snapshot)
                return {**common, **observation(), "status": "maintained", "recovered_after_restart": True}
            if snapshot["source_block"] - pending["last_attempt_block"] < 4:
                return {**common, "status": "pending", "reason": "awaiting commit finality"}
            pending["last_attempt_block"] = snapshot["source_block"]
            self.persist(snapshot)
            transaction = self.submit("commit_weights", {
                "netuid": n, "commit_hash": pending["commit_hash"]}, snapshot)
            return {**common, "status": "committed", "transaction": transaction}

        if not uids and (common['reward_policy'] or {}).get('status') == 'awaiting_next_epoch':
            return {**common, 'status':'maintained'}
        if not uids:
            return {**common, 'status': 'verification_unavailable', 'retry_next_poll': True}
        age = snapshot["source_block"] - validator["last_update"]
        refresh = min(self.policy.refresh_blocks, max(4, snapshot["activity_cutoff"] // 2))
        if row_ok and age < refresh:
            return {**common, "status": "maintained"}
        if age <= snapshot["weights_rate_limit"]:
            return {**common, "status": "rate_limited"}
        if self.settings.weight_submission_mode == "plain":
            transaction = self.submit("set_weights", {"netuid": n, "dests": uids,
                                      "weights": weights, "version_key": self.policy.version_key}, snapshot)
            return {**common, "status": "submitted", "transaction": transaction}

        from .weights import generate_weight_hash
        salt = [secrets.randbelow(65536) for _ in range(32)]
        commit_hash = generate_weight_hash(address=validator["hotkey"], netuid=n,
            uids=uids, values=weights, salt=salt, version_key=self.policy.version_key)
        self.state["pending"] = {"identity": [n, owner["hotkey"], owner["uid"],
            owner["registration_block"], validator["hotkey"], validator["registration_block"]],
            "salt": salt, "commit_hash": commit_hash, 'version_key':self.policy.version_key,
            'genesis':self.settings.expected_genesis,
            "prepared_block": snapshot["source_block"], "last_attempt_block": snapshot["source_block"]}
        if getattr(self, 'reward_allocation', None) is not None:
            self.state['pending'].update(uids=uids, values=weights, reward_allocation=self.reward_allocation)
        elif len(uids) > 1:
            self.state['pending'].update(uids=uids, values=weights,
                                         allocation=self.policy.qualification_allocation)
        if getattr(self, 'window_reports', None):
            self.state['pending']['window_reports'] = self.window_reports
        # Persist the salt BEFORE broadcast; worker updates cannot lose it.
        self.persist(snapshot)
        transaction = self.submit("commit_weights", {"netuid": n, "commit_hash": commit_hash}, snapshot)
        return {**common, "status": "committed", "transaction": transaction}
