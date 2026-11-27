# UPS Monitor (NUT) for Umbrel

This community app displays the host monitor's connection status, charge, UPS flags, and low-reading count. Set the NUT host (IPv4 address or DNS hostname), UPS name, TCP port (default `3493`), and shutdown threshold (default `20%`) from the dashboard. Enable or pause polling there. The dashboard does not invoke `systemctl` on the host. It passes settings to the host through the app's internal `data` directory; no Docker socket, host systemd socket, raw host port, or host network is exposed to the app.

## Before installing

- Use a trusted NUT server on a private network. This version uses unauthenticated, unencrypted NUT `GET VAR` traffic, expects both `battery.charge` and `ups.status` to be readable, and does not send any command to switch off the UPS. Restrict TCP access to trusted clients. The host installer delegates arming to the app: trust users who can sign in to this dashboard and anything that can modify the app's private config. Anyone who controls the configured NUT server or can spoof its responses can affect shutdown decisions once armed. Keep **Require Umbrel login** enabled and do not expose the dashboard or NUT to untrusted networks.
- The Umbrel host needs Python 3.9+ at `/usr/bin/python3`, systemd, and Umbrel's custom pre-start runner. Use the built-in screen at **Settings → Advanced Settings → Terminal → Umbrel** (the system/host terminal, not **App**) or SSH to the host. Confirm `systemctl cat umbrel-custom-pre-start.service` succeeds for reboot integration. The host install defaults to `/home/umbrel/umbrel`; keep the app's data in internal storage.
- If an earlier UPS hook or monitor already performs real shutdowns, inspect and disable that old monitor first. Dry-run applies only to this new monitor. The installer keeps any unrelated `pre-start` file intact.

## First setup — dry-run

1. In the Umbrel community store **LeoParm's Apps**, install **UPS Monitor (NUT)**. Open it via Umbrel's HTTPS launcher. In the dashboard's browser sign-in prompt, enter **`admin`** and the per-install app password shown by Umbrel. Enter your NUT server's IP address or hostname and TCP port (normally `3493`), then choose **Find UPS names**. If it finds one name, it fills in the UPS field; if it finds several, choose the one that powers Umbrel. Discovery only queries the server you entered and doesn't save or arm anything. You can also type the UPS name if the server does not allow listing or isn't reachable from the dashboard container. Save the settings with monitoring paused until you have reviewed the host installation.
2. Start the app so Umbrel prepares the `payload` directory. Open **Settings → Advanced Settings → Terminal → Umbrel** (the host terminal, not the app terminal) or use SSH to the host:

   ```sh
   cd /home/umbrel/umbrel/app-data/leoparm-nut/payload
   ls -l
   ```

3. Review the packaged files before executing anything as root. Run `sudo /bin/sh ./install.sh` from the payload directory. It installs reviewed copies separate from app data, queues the systemd service, and leaves real shutdown disarmed. If a pre-start hook already exists and is not the same file, manually add this guarded line **before any unconditional exit** in your existing hook (only once). Keep that hook executable; do not replace another hook or edit a symlink without reviewing it:

   ```sh
   if [ -x /home/umbrel/umbrel/custom-hooks/leoparm-nut-start ]; then /bin/sh /home/umbrel/umbrel/custom-hooks/leoparm-nut-start; fi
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

When satisfied with dry-run, use **Arm automatic shutdown** in the dashboard while the correct UPS is online and the monitor reports fresh readings for the saved settings. Confirm that these settings may power off Umbrel during an outage. Wait for the dashboard to report **Armed**. Use **Disarm** to return to dry-run; monitoring continues. Saving settings, including pausing or resuming, disarms automatic shutdown. You can arm the new settings once the monitor acknowledges them. None of these actions needs the host terminal.

The systemd service intentionally runs when the dashboard is closed or its container is stopped. To suspend polling from the app, **pause monitoring and save**, then wait for the monitor to acknowledge the setting. For immediate service control use the host:

```sh
sudo systemctl stop leoparm-nut-monitor.service
sudo systemctl restart leoparm-nut-monitor.service
# If the unit is missing (for example, the boot hook didn't run):
sudo /bin/sh /home/umbrel/umbrel/custom-hooks/leoparm-nut-start
```

A UPS/NUT server that is down, signals stale driver data with a protocol error, or is unreachable won't trigger shutdown. The monitor cannot detect old values that the NUT server still presents as current. Ensure the NUT server and the network path to Umbrel have backup power for the whole outage. This app does not coordinate load shutdown with other machines or change any UPS power-on policy.

## Upgrades and removal

App updates refresh the payload when the app starts, but don't replace the separately installed host executables. If upgrading from 0.1.x, **pause monitoring and verify the host reports Paused** before running the new `sudo /bin/sh ./install.sh` once from `payload` in the Umbrel host terminal. A legacy monitor can stay armed when the app alone is updated or settings are saved; a reported pause stops shutdown decisions, but does not remove a legacy host approval. The installer revokes old approvals and starts the new host monitor in dry-run. After that, use the web dashboard for normal operation. For future host bundle upgrades, pause and disarm, review the new files and repeat dry-run verification after installing. If you set up the boot hook manually, confirm it still references the helper.

Before rolling back the app or restoring app data, disarm and verify the host reports Disarmed. For a restore that could contain an old arm request, stop the host service first. A saved arm request restored under the same host installation can otherwise re-arm it. Re-run the host installer to rotate its approval ID before resuming monitoring, then verify dry-run status. Rolling back only the dashboard does not stop or disarm the separately installed host service.

Run the host uninstaller **before** removing the app in Umbrel:

```sh
cd /home/umbrel/umbrel/app-data/leoparm-nut/payload
sudo /bin/sh ./uninstall.sh
```

The script disarms the monitor, stops its service and removes its managed host files. It does not erase app settings or edit an unrelated or locally modified `pre-start` file. If you manually added a call to `leoparm-nut-start`, remove just that line from your own hook; the script disarms but refuses to delete the helper while the shared hook still refers to it. If it reports systemd drop-ins, review those overrides on the host before stopping or removing the service. Finish the host cleanup before removing the app in Umbrel.

## References

- [Umbrel's pre-start runner source](https://github.com/getumbrel/umbrel/blob/master/packages/os/overlay/opt/umbrel-custom-hooks/run-pre-start)
- [NUT protocol, RFC 9271](https://www.rfc-editor.org/rfc/rfc9271.html)
- [NUT status flags](https://networkupstools.org/docs/developer-guide.chunked/ar01s04.html)
