# UPS Monitor (NUT) for Umbrel

This community app displays the host monitor's connection status, charge, UPS flags, and low-reading count. Set the NUT host (IPv4 address or DNS hostname), UPS name, TCP port (default `3493`), and shutdown threshold (default `20%`) from the dashboard. Enable or pause polling there. The dashboard does not invoke `systemctl` on the host. It passes settings to the host through the app's internal `data` directory; no Docker socket, host systemd socket, raw host port, or host network is exposed to the app.

## Before installing

- Use a trusted NUT server on a private network. This version uses unauthenticated, unencrypted NUT `GET VAR` traffic, expects both `battery.charge` and `ups.status` to be readable, and does not send any command to switch off the UPS. Restrict TCP access to trusted clients. A party that controls the approved NUT server or can spoof its responses can affect shutdown decisions once armed. Keep **Require Umbrel login** enabled and do not expose the dashboard or NUT to untrusted networks.
- The Umbrel host needs Python 3.9+ at `/usr/bin/python3`, systemd, and Umbrel's custom pre-start runner. Use the built-in screen at **Settings → Advanced Settings → Terminal → Umbrel** (the system/host terminal, not **App**) or SSH to the host. Confirm `systemctl cat umbrel-custom-pre-start.service` succeeds for reboot integration. The host install defaults to `/home/umbrel/umbrel`; keep the app's data in internal storage.
- If an earlier UPS hook or monitor already performs real shutdowns, inspect and disable that old monitor first. Dry-run applies only to this new monitor. The installer keeps any unrelated `pre-start` file intact.

## First setup — dry-run

1. In the Umbrel community store **LeoParm's Apps**, install **UPS Monitor (NUT)**. Open it via Umbrel's HTTPS launcher. In the dashboard's browser sign-in prompt, enter **`admin`** and the per-install app password shown by Umbrel. Enter the NUT host and UPS name, and leave monitoring paused until you have reviewed the host installation.
2. The dashboard offers the four host files for download. You can also copy the rendered files directly on the host into a fresh staging directory you control:

   ```sh
   stage=$(mktemp -d "$HOME/leoparm-nut-setup.XXXXXX")
   cd "$stage"
   for file in install.sh pre-start monitor.py leoparm-nut-monitor.service; do
     cp "/home/umbrel/umbrel/app-data/leoparm-nut/$file" . || break
   done
   ls -l
   ```

3. Review all four files before executing anything as root. Run `sudo /bin/sh ./install.sh` from that staging directory. It installs reviewed copies separate from app data, queues the systemd service, and leaves real shutdown disarmed. If a pre-start hook already exists and is not the same file, manually add this line **before any unconditional exit** in your existing hook (only once). Keep that hook executable; do not replace another hook or edit a symlink without reviewing it:

   ```sh
   /bin/sh /home/umbrel/umbrel/custom-hooks/leoparm-nut-start
   ```

   The hook queues `leoparm-nut-monitor.service` and exits; polling is never performed inside the boot hook. The host service uses a runtime unit recreated by the hook on each boot, not `systemctl enable`. While disarmed, reboot at a convenient time and confirm the dashboard sees a fresh heartbeat again.
4. Enable monitoring in the dashboard. Verify it reports a fresh sample with the correct UPS charge and flags, and review the host log:

   ```sh
   sudo systemctl status leoparm-nut-monitor.service
   sudo journalctl -u leoparm-nut-monitor.service -n 50 --no-pager
   ```

   Do not arm until you have confirmed the right UPS and trusted endpoint. If you can test an outage safely, keep the host disarmed and verify that a low battery streak would request a poweroff. Do not drain a production UPS just to test the app.

## Arming and operation

The monitor samples every 15 seconds, with an 8-second NUT query deadline. At or below the threshold, three consecutive low samples and a fresh confirmation are required before the host requests a clean `systemctl poweroff`. `OB` must be present; only `LB`, `DISCHRG`, or `RB` may accompany it. `OL`, `CAL`, other flags, failed or malformed reads, and settings changes break the streak. Data files and cached UI values never authorize shutdown by themselves. The first and third qualifying samples are normally about 30 seconds apart; leave additional battery runtime for the host to finish shutting down.

When satisfied with dry-run and ready for the server to shut down during an outage, **arm on the host**. Replace the example values with the exact dashboard host, UPS name, port, and threshold, in that order. Use one space between fields and omit `%`:

```sh
printf '%s\n' 'ups.lan main 3493 20' | sudo tee /home/umbrel/umbrel/custom-hooks/leoparm-nut/armed >/dev/null
```

Only the approved combination can cause a shutdown. Different settings run in dry-run mode until approved on the host; restoring the exact approved values restores that approval. Pause/resume does not change host approval. Verify the dashboard shows a fresh **Armed** report for the intended settings. To revoke approval on the host:

```sh
sudo rm -f /home/umbrel/umbrel/custom-hooks/leoparm-nut/armed
```

The systemd service intentionally runs when the dashboard is closed or its container is stopped. To suspend polling from the app, **pause monitoring and save**, then wait for the monitor to acknowledge the setting. For immediate service control use the host:

```sh
sudo systemctl stop leoparm-nut-monitor.service
sudo systemctl restart leoparm-nut-monitor.service
# If the unit is missing (for example, the boot hook didn't run):
sudo /bin/sh /home/umbrel/umbrel/custom-hooks/leoparm-nut-start
```

A UPS/NUT server that is down, signals stale driver data with a protocol error, or is unreachable won't trigger shutdown. The monitor cannot detect old values that the NUT server still presents as current. Ensure the NUT server and the network path to Umbrel have backup power for the whole outage. This app does not coordinate load shutdown with other machines or change any UPS power-on policy.

## Upgrades and removal

App updates don't replace any host executable automatically. To update the host bundle, pause, disarm, review the new files and rerun the installer, then repeat dry-run verification before arming. Use matching versions of the dashboard and host bundle. If you set up the boot hook manually, confirm it still references the helper.

Before uninstalling, disarm and stop the host service. If `pre-start` was created solely for this app, remove it after checking its contents. If you already had a hook, remove only the invocation of `leoparm-nut-start`. Then remove `/home/umbrel/umbrel/custom-hooks/leoparm-nut-start`, the dedicated `/home/umbrel/umbrel/custom-hooks/leoparm-nut` directory and `/run/systemd/system/leoparm-nut-monitor.service`; run `sudo systemctl daemon-reload`. This cleanup is intentionally not done by the app.

## References

- [Umbrel's pre-start runner source](https://github.com/getumbrel/umbrel/blob/master/packages/os/overlay/opt/umbrel-custom-hooks/run-pre-start)
- [NUT protocol, RFC 9271](https://www.rfc-editor.org/rfc/rfc9271.html)
- [NUT status flags](https://networkupstools.org/docs/developer-guide.chunked/ar01s04.html)
