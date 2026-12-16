# Operator updates

New installs leave the timer off. Install the announced version on each host when ready.
The latest GitHub release tag must be `validator-<full commit SHA>`. The operator
command checks GitHub verification and ancestry on main before activation.

```sh
sudo dani-validator update --check
sudo dani-validator update
sudo dani-validator update --rollback
```

For a reviewed canary before publication, use `sudo dani-validator update --commit FULL_SHA`.
Check the exact preview with the same commit using the GitHub PR. A changed dependency
lock requires an environment review. The worker-only installation never provisions a signer.

## Existing worker-only installations

Run from a verified checkout of the merged release. Keep your existing reports
configuration. A retired UID in a report can cause independent verification to
reject the snapshot. Platform scoring uses finalized registration filtering.

```sh
sudo systemctl disable --now danilabs-sn2-update.timer
sudo install -m 0644 src/danilabs_validator/updater.py /opt/danilabs-sn2/control/danilabs_validator/updater.py
sudo install -m 0755 deploy/dani-validator /usr/local/bin/dani-validator
```

## Existing DaniLabs paired installation

This path requires the existing PM2 worker, isolated systemd Finney signer,
configured recovery service and a healthy pinned commitment state. Check that
the current reveal completed or is safely outside its window. Wait for any
worker update to finish. From the verified release checkout, as the operator:

```sh
sudo mv /etc/cron.d/danilabs-validator-updater /etc/danilabs/worker-cron.disabled
sudo install -d -o root -g root -m 0755 /opt/danilabs/paired-releases
sudo install -m 0755 deploy/activate-worker.py /opt/danilabs/activate-paired-worker.py
sudo install -m 0755 deploy/dani-validator /usr/local/bin/dani-validator
sudo dani-validator update --commit "$(git rev-parse HEAD)"
```

Both processes run the same root-owned release as separate users. The worker
reads the existing platform report configuration. Signing policy, keys and
pending commitments stay in place. Verify fresh scoring and signer status before
publishing the release. Failed activation restores both previous paths. After
an interruption rerun the command to recover first. The first rollback restores
the original split installation. It leaves the cron disabled.
