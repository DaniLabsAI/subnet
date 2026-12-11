"""Host-side adoption of provenance-verified, signing-compatible runtime updates."""
from __future__ import annotations

import argparse
import ast
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.request

REPOSITORY = 'RaoFoundation/subtensor'
PUBLIC_PREFIXES = ('docs/', 'sdk/', 'runtime/tests/', 'pallets/subtensor/src/tests/')
VERSION_SOURCE = 'runtime/src/lib.rs'
PIN = re.compile(r'[a-f0-9]{40}')
WASM_HASH = re.compile(r'0x[a-f0-9]{64}')


class ReviewRequired(ValueError):
    pass


def compatible_sources(compare, old_runtime, new_runtime, old_version, new_version):
    files = compare.get('files')
    if (compare.get('status') != 'ahead' or not isinstance(files, list)
            or not files or len(files) >= 300 or compare.get('total_commits', 251) > 250):
        raise ReviewRequired('source_comparison_incomplete')
    for item in files:
        name = item.get('filename', '')
        previous = item.get('previous_filename')
        if previous and not previous.startswith(PUBLIC_PREFIXES):
            raise ReviewRequired('runtime_source_renamed')
        if item.get('status') != 'modified' and name == VERSION_SOURCE:
            raise ReviewRequired('runtime_source_replaced')
        if name != VERSION_SOURCE and not name.startswith(PUBLIC_PREFIXES):
            raise ReviewRequired('runtime_logic_requires_review')
    pattern = r'\bspec_version:\s*(\d+)'
    if re.findall(pattern, old_runtime) != [str(old_version)] or re.findall(pattern, new_runtime) != [str(new_version)]:
        raise ReviewRequired('ambiguous_runtime_version')
    if re.sub(pattern, 'spec_version: VERSION', old_runtime) != re.sub(pattern, 'spec_version: VERSION', new_runtime):
        raise ReviewRequired('runtime_configuration_requires_review')


def append_pins(source, version, commit, wasm):
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    changes = []
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in {'RUNTIME_REVIEWS', 'RUNTIME_CODE_HASHES'}:
                values = ast.literal_eval(node.value)
                value = commit if name == 'RUNTIME_REVIEWS' else wasm
                if version in values and values[version] != value:
                    raise ReviewRequired('conflicting_existing_pin')
                values[version] = value
                text = name + ' = {\n' + ''.join(f'    {key}: {value!r},\n' for key, value in sorted(values.items())) + '}\n'
                changes.append((node.lineno - 1, node.end_lineno, text))
    if len(changes) != 2:
        raise ReviewRequired('custody_pin_layout_requires_review')
    for begin, end, text in sorted(changes, reverse=True):
        lines[begin:end] = [text]
    updated = ''.join(lines)
    compile(updated, '<updated-custody>', 'exec')
    return updated


def trusted_json(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ReviewRequired('untrusted_configuration_path')
    for entry in (path, *path.parents):
        meta = entry.stat()
        if meta.st_uid != 0 or meta.st_mode & 0o022:
            raise ReviewRequired('untrusted_configuration_permissions')
    return json.loads(path.read_text())


def write(path, value, mode=0o600):
    data = value if isinstance(value, bytes) else value.encode()
    metadata = path.stat() if path.exists() else None
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'wb') as output:
            os.fchmod(output.fileno(), metadata.st_mode & 0o777 if metadata else mode)
            if metadata:
                os.fchown(output.fileno(), metadata.st_uid, metadata.st_gid)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def command(*args, timeout=45):
    result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(Path(args[0]).name + '_failed')
    return result.stdout.strip()


def download(url, maximum=2 * 1024 * 1024, payload=None):
    import certifi
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=certifi.where())))
    headers = {'User-Agent': 'DaniLabs-Runtime-Compatibility/1.0', 'Accept': 'application/json'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    with opener.open(urllib.request.Request(url, data=payload, headers=headers), timeout=20) as response:
        body = response.read(maximum + 1)
    if len(body) > maximum:
        raise ReviewRequired('remote_evidence_exceeds_limit')
    return body


def rpc(endpoint, method, params):
    result = json.loads(download(endpoint, payload=json.dumps(
        {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}).encode()))
    if result.get('error') or 'result' not in result:
        raise RuntimeError('rpc_evidence_unavailable')
    return result['result']


def chain_runtime(endpoint):
    block = rpc(endpoint, 'chain_getFinalizedHead', [])
    version = rpc(endpoint, 'state_getRuntimeVersion', [block])
    wasm = rpc(endpoint, 'state_getStorageHash', ['0x3a636f6465', block])
    if type(version.get('specVersion')) is not int or not WASM_HASH.fullmatch(str(wasm)):
        raise ReviewRequired('invalid_finalized_runtime')
    return version['specVersion'], wasm, block


def fork_check(config, version, wasm):
    output = command('runuser', '-u', config['fork_user'], '--', 'env',
        'NODE_PATH=' + config['node_modules'], config['node'], config['fork_script'],
        str(version), wasm, timeout=120)
    proofs = []
    for line in output.splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict) and item.get('localForkOnly') is True:
                proofs.append(item)
        except ValueError:
            pass
    if len(proofs) != 1:
        raise ReviewRequired('fork_proof_missing')
    proof = proofs[0]
    if (proof.get('runtimeHash') != wasm or proof.get('commitVerified') is not True
            or proof.get('revealVerified') is not True):
        raise ReviewRequired('fork_signing_contract_failed')
    return proof


PREFLIGHT = r'''
import json,sys
from pathlib import Path
from danilabs_validator.burn import preflight,commitment_hex
from danilabs_validator.chain import FinalizedChain,value
from danilabs_validator.config import load_settings
from danilabs_validator.custody import load_policy
from danilabs_validator.weights import generate_weight_hash
settings_path,policy_path,wasm,state_path=sys.argv[1:]
settings=load_settings(settings_path);policy=load_policy(policy_path,settings,settings_path=settings_path)
chain=FinalizedChain(settings)
try:
 snapshot=chain.snapshot();preflight(snapshot,settings,policy=policy)
 assert snapshot['runtime_code_hash']==wasm
 owner=snapshot['owner'];validator=snapshot['validator']
 pending=json.loads(Path(state_path).read_text()).get('pending')
 if pending:
  assert pending['identity']==[settings.netuid,owner['hotkey'],owner['uid'],owner['registration_block'],validator['hotkey'],validator['registration_block']]
  assert pending['version_key']==policy.version_key and pending['genesis']==settings.expected_genesis
  from types import SimpleNamespace
  from danilabs_validator.qualification_allocation import row
  uids,values=row(SimpleNamespace(policy=policy,chain=chain,settings=settings),snapshot,pending=pending)
  assert generate_weight_hash(address=validator['hotkey'],netuid=settings.netuid,uids=uids,values=values,salt=pending['salt'],version_key=policy.version_key)==pending['commit_hash']
  commits=value(chain.substrate.query('SubtensorModule','WeightCommits',[settings.netuid,validator['hotkey']],block_hash=snapshot['source_hash'])) or []
  assert any(commitment_hex(row[0])==pending['commit_hash'] for row in commits) or validator['last_update']>pending['prepared_block']
 print(json.dumps({'preflight_passed':True,'source_block':snapshot['source_block']}))
finally:chain.close()
'''


def activate(config, policy, settings, version, commit, wasm):
    unit_path = Path('/etc/systemd/system') / config['signer_unit']
    environment = command('systemctl', 'show', '-p', 'Environment', '--value', config['signer_unit'])
    paths = re.findall(r'(?:^|\s)PYTHONPATH=(/\S+)', environment)
    if len(paths) != 1 or not paths[0].endswith('/src'):
        raise ReviewRequired('signer_source_layout_requires_review')
    old = Path(paths[0]).parent
    source = old / 'src/danilabs_validator/custody.py'
    updated = append_pins(source.read_text(), version, commit, wasm)
    new = old.with_name(f'runtime{version}-' + commit[:12])
    if not new.exists():
        shutil.copytree(old, new, symlinks=True)
        write(new / 'src/danilabs_validator/custody.py', updated, mode=0o644)
    elif (new / 'src/danilabs_validator/custody.py').read_text() != updated:
        raise ReviewRequired('staged_release_conflict')
    backup = Path(config['backup_root']) / f'auto-runtime{version}-{int(time.time())}'
    backup.mkdir(mode=0o700, parents=True)
    wrapper = Path(config['recovery_wrapper'])
    wrapper_text = wrapper.read_text()
    if wrapper_text.count(str(old / 'src')) != 1:
        raise ReviewRequired('recovery_wrapper_requires_review')
    dropin = unit_path.with_name(unit_path.name + '.d') / '99-danilabs-runtime-auto.conf'
    files = [Path(config['settings']), Path(config['policy']), wrapper]
    saved = {str(path): path.read_bytes() for path in files}
    previous_dropin = dropin.read_bytes() if dropin.exists() else None
    for path in files:
        write(backup / path.name, saved[str(path)])
    write(backup / 'prior-dropin.json', json.dumps({'present': previous_dropin is not None}))
    if previous_dropin is not None:
        write(backup / 'prior-dropin.conf', previous_dropin)
    proposed_policy = policy | {'runtime_spec': version, 'runtime_source_commit': commit}
    proposed_settings = settings | {'miner_burned_semantics': {
        'spec_version': version, 'fractional_bits': 32,
        'source': f'https://github.com/{REPOSITORY}/blob/{commit}/pallets/subtensor/src/coinbase/run_coinbase.rs'}}
    next_policy, next_settings = backup / 'next-policy.json', backup / 'next-settings.json'
    write(next_policy, json.dumps(proposed_policy));write(next_settings, json.dumps(proposed_settings))
    command('env', 'PYTHONPATH=' + str(new / 'src'), config['python'], '-c', PREFLIGHT,
            str(next_settings), str(next_policy), wasm, config['signer_state'], timeout=60)
    prior_journal = json.loads(Path(config['signer_state']).read_text())
    for unit in (config['recovery_timer'], config['recovery_service'], config['signer_unit']):
        command('systemctl', 'stop', unit)
    try:
        dropin.parent.mkdir(exist_ok=True)
        write(dropin, '[Service]\nEnvironment=PYTHONPATH=' + str(new / 'src') + '\n', mode=0o644)
        write(wrapper, wrapper_text.replace(str(old / 'src'), str(new / 'src')))
        write(Path(config['settings']), next_settings.read_bytes())
        write(Path(config['policy']), next_policy.read_bytes())
        command('systemctl', 'daemon-reload')
        command('systemctl', 'start', config['signer_unit'])
        command('systemctl', 'start', config['recovery_timer'], config['recovery_service'], timeout=60)
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10);sock.connect(config['signer_socket'])
            sock.sendall(b'{"action":"status"}\n')
            status = json.loads(sock.makefile('rb').readline(65537))
        if status.get('key_locked') is not False or status.get('emergency_locked') is not False:
            raise RuntimeError('automatic_key_recovery_failed')
    except BaseException:
        current_journal = json.loads(Path(config['signer_state']).read_text())
        advanced = any(current_journal.get(key) != prior_journal.get(key) for key in ('pending', 'last_transaction'))
        if not advanced:
            for path in files:
                write(path, saved[str(path)])
            if previous_dropin is None:
                dropin.unlink(missing_ok=True)
            else:
                write(dropin, previous_dropin)
            command('systemctl', 'daemon-reload')
            command('systemctl', 'restart', config['signer_unit'])
            command('systemctl', 'start', config['recovery_timer'], config['recovery_service'], timeout=60)
        raise
    return {'release': str(new), 'automatic_unlock_verified': True, 'backup': str(backup)}


def reviewed_pins(config):
    environment = command('systemctl', 'show', '-p', 'Environment', '--value', config['signer_unit'])
    paths = re.findall(r'(?:^|\s)PYTHONPATH=(/\S+)', environment)
    if len(paths) != 1:
        raise ReviewRequired('signer_source_layout_requires_review')
    tree = ast.parse((Path(paths[0]) / 'danilabs_validator/custody.py').read_text())
    pins = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in {'RUNTIME_REVIEWS', 'RUNTIME_CODE_HASHES'}:
                pins[node.targets[0].id] = ast.literal_eval(node.value)
    if len(pins) != 2:
        raise ReviewRequired('custody_pin_layout_requires_review')
    return pins


WEIGHT_PROOF = Path('/etc/danilabs/weight-runtime-proof.json')


def weight_runtime_verified(version, wasm):
    if type(version) is not int or not WASM_HASH.fullmatch(str(wasm)):
        return False
    try:
        proof = trusted_json(WEIGHT_PROOF)
    except (OSError, ValueError):
        return False
    return isinstance(proof, dict) and proof == {'version': version, 'wasm': wasm}


def qualify_weights(config, version, wasm, self_test):
    if not self_test and weight_runtime_verified(version, wasm):
        return {'status': 'up_to_date'}
    pending = json.loads(Path(config['signer_state']).read_text()).get('pending')
    row = list(zip(pending['uids'], pending['values'], strict=True)) if pending else None
    probe = Path(config['weight_fork_script']).with_name('weight-sdk-probe.py')
    run = ['runuser', '-u', config['fork_user'], '--']
    signed = command(*run, config['python'], str(probe), config['rpc'], timeout=60)
    output = command(*run, 'env', 'NODE_PATH=' + config['node_modules'], config['node'],
                     config['weight_fork_script'], str(version), wasm, signed, json.dumps(row), timeout=150)
    result = json.loads(output.splitlines()[-1])
    if (result.get('localForkOnly') is not True or result.get('runtimeHash') != wasm
            or any(result.get(k) is not True for k in ('realSignature', 'commitVerified', 'revealVerified'))):
        raise ReviewRequired('weight_contract_failed')
    if chain_runtime(config['rpc'])[:2] != (version, wasm):
        raise ReviewRequired('runtime_changed_during_review')
    if not self_test:
        write(WEIGHT_PROOF, json.dumps({'version': version, 'wasm': wasm}), mode=0o644)
    return {'status': 'compatible_dry_run' if self_test else 'updated', 'fork': result}


def cycle(config, *, self_test=False):
    policy = trusted_json(config['policy'])
    settings = trusted_json(config['settings'])
    version, wasm, block = chain_runtime(config['rpc'])
    result = {'observed_runtime': version, 'policy_runtime': policy['runtime_spec'],
              'wasm': wasm, 'source_hash': block}
    if version == policy['runtime_spec']:
        pins = reviewed_pins(config)
        if (pins['RUNTIME_CODE_HASHES'].get(version) != wasm
                or pins['RUNTIME_REVIEWS'].get(version) != policy['runtime_source_commit']):
            raise ReviewRequired('pinned_runtime_wasm_changed')
        if self_test:
            result['fork'] = fork_check(config, version, wasm)
        return result | {'status': 'up_to_date'}
    if version < policy['runtime_spec']:
        raise ReviewRequired('runtime_rollback_requires_review')
    if config.get('weight_fork_script'):
        return result | qualify_weights(config, version, wasm, self_test)
    release = json.loads(download(f'https://api.github.com/repos/{REPOSITORY}/releases/tags/v{version}'))
    commit = release.get('target_commitish', '')
    if release.get('tag_name') != f'v{version}' or not PIN.fullmatch(commit):
        raise ReviewRequired('release_provenance_unavailable')
    metadata = json.loads(download(f'https://api.github.com/repos/{REPOSITORY}/commits/{commit}'))
    if metadata['commit']['verification']['verified'] is not True:
        raise ReviewRequired('upstream_commit_not_verified')
    artifacts = [a for a in release['assets'] if a['name'] == 'subtensor.wasm']
    expected_url = f'https://github.com/{REPOSITORY}/releases/download/v{version}/subtensor.wasm'
    if len(artifacts) != 1 or artifacts[0]['browser_download_url'] != expected_url:
        raise ReviewRequired('official_wasm_artifact_missing')
    code = download(expected_url, maximum=16 * 1024 * 1024)
    if '0x' + hashlib.blake2b(code, digest_size=32).hexdigest() != wasm:
        raise ReviewRequired('official_wasm_differs_from_finalized_chain')
    prior = policy['runtime_source_commit']
    if not PIN.fullmatch(prior):
        raise ReviewRequired('prior_source_pin_invalid')
    compare = json.loads(download(f'https://api.github.com/repos/{REPOSITORY}/compare/{prior}...{commit}'))
    old = download(f'https://raw.githubusercontent.com/{REPOSITORY}/{prior}/{VERSION_SOURCE}').decode()
    new = download(f'https://raw.githubusercontent.com/{REPOSITORY}/{commit}/{VERSION_SOURCE}').decode()
    compatible_sources(compare, old, new, policy['runtime_spec'], version)
    result['fork'] = fork_check(config, version, wasm)
    # Bind activation to a fresh finalized runtime after potentially slow checks.
    if chain_runtime(config['rpc'])[:2] != (version, wasm):
        raise ReviewRequired('runtime_changed_during_review')
    if self_test:
        return result | {'status': 'compatible_dry_run'}
    return result | activate(config, policy, settings, version, commit, wasm) | {'status': 'updated'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--self-test', action='store_true')
    args = parser.parse_args()
    config = trusted_json(args.config)
    os.umask(0o077)
    lock_fd = os.open(config['lock'], os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, 'wb') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0
        try:
            result = cycle(config, self_test=args.self_test)
        except ReviewRequired as exc:
            result = {'status': 'manual_review_required', 'reason': str(exc)}
        except Exception as exc:
            result = {'status': 'unavailable', 'error_type': type(exc).__name__}
        result['checked_at_unix'] = int(time.time())
        if not args.self_test:
            write(Path(config['state']), json.dumps(result) + '\n')
        print(json.dumps(result))
        return 0 if result['status'] in {'up_to_date', 'updated', 'compatible_dry_run'} else 1


if __name__ == '__main__':
    raise SystemExit(main())
