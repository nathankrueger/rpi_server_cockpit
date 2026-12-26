# Configuration System

This directory contains JSON-based configuration files for automations and services.

## File Structure

```
config/
├── automation_config.json              # Base automation configs (checked into git)
├── service_config.json                 # Base service configs (checked into git)
├── automation_config.local.json        # Local overrides (gitignored)
├── service_config.local.json           # Local overrides (gitignored)
├── automation_config.local.json.example # Example local overrides
└── service_config.local.json.example    # Example local overrides
```

## How It Works

### Base Configuration Files
- **automation_config.json** and **service_config.json** are checked into git
- These contain the common/default configurations shared across all Raspberry Pis
- All items have `"enabled": true` by default

### Local Override Files
- **\*.local.json** files are gitignored (never checked into git)
- Each Pi can have its own local overrides without git conflicts
- Local configs can:
  - **Disable items**: Set `"enabled": false` on any base config item
  - **Override properties**: Change display names, paths, etc.
  - **Add new items**: Define Pi-specific automations or services

### Merging Behavior
The config loader merges base + local configs:
1. Loads base configuration
2. Loads local configuration (if it exists)
3. Merges by unique key (`name` for automations, `id` for services)
4. Filters out any items with `"enabled": false`

## Service Configuration Schema

All services are managed via systemd. Each service supports the following fields:

- **id**: Unique identifier (required)
- **display_name**: Name shown in UI (required)
- **service_name**: systemd unit name for `systemctl` commands (required)
- **link_url**: URL for a web UI link button (optional, use `{hostname}` placeholder — the server's hostname, e.g. `http://{hostname}.local:8080`). If present, a LINK button is shown alongside the DETAILS button. When the dashboard is viewed over Tailscale, `{hostname}` (and a trailing `.local`) is swapped for the Tailscale host the page was loaded from, so the link works off-LAN too.
- **health_url**: Optional health-check URL, polled by the dashboard server (not the browser) every 10s while the unit is running, so it should normally be a `localhost` address. It must answer JSON `{"ok": true|false|null, "summary": "Radio disconnected", "since": <epoch seconds>}`. A unit can be `active` while doing nothing useful (e.g. the gateway with its USB radio gone); with `ok: false` the tile turns amber and shows the summary ("Radio disconnected for 3d 4h") instead of "Running". A check that doesn't answer for more than 60s after the unit started is shown as "Not answering its health check"; a 404 means the program doesn't have the endpoint yet and is ignored.
- **enabled**: Whether to show this service (default: true)
- **group**: Optional group name for visual grouping in the UI

## Usage Examples

### Disable an automation on one Pi

Create `config/automation_config.local.json`:
```json
{
  "automations": [
    {
      "name": "sync_music",
      "enabled": false
    }
  ]
}
```

### Override an automation's display name

```json
{
  "automations": [
    {
      "name": "reboot",
      "display_name": "CUSTOM REBOOT NAME"
    }
  ]
}
```

### Add a Pi-specific automation

```json
{
  "automations": [
    {
      "name": "custom_backup",
      "display_name": "BACKUP",
      "script_path": "./automation_scripts/custom_backup.sh",
      "button_text": "RUN BACKUP",
      "enabled": true
    }
  ]
}
```

### Disable a service and add a custom one

Create `config/service_config.local.json`:
```json
{
  "services": [
    {
      "id": "qbittorrent",
      "enabled": false
    },
    {
      "id": "pihole",
      "display_name": "PI-HOLE",
      "service_name": "pihole-FTL",
      "link_url": "http://{hostname}/admin",
      "enabled": true
    }
  ]
}
```

## Remote Machines Are Per-Install

`remote_machine_config.json` is tracked but deliberately ships **empty**
(`{"remote_machines": []}`). Remote machines are LAN addresses (SSH host +
smart-plug IP) specific to one network, so every machine belongs in the
gitignored `remote_machine_config.local.json` — see
`remote_machine_config.local.json.example`. Never add a machine to the base
file: every other install pulls it, and on a LAN using the same subnet its
power toggle would send plug on/off and SSH shutdown commands to whatever
happens to own those IPs there.

## Speed Test Logins

The Speed test page (Dashboard → Devices → Speed test) runs iperf3 between any
two of this Pi, your remote machines and your own machines on Tailscale. Each
needs `iperf3` and to accept the dashboard's SSH key (`ssh-copy-id`). Sign in to
one as another user or on another port right on the page: it's saved in the
gitignored `iperf.json` (see `iperf.json.example`).

If a remote machine is also on Tailscale under a name that doesn't match, add
`"tailscale": "<its Tailscale name>"` to it in `remote_machine_config.local.json`
so it isn't listed twice.

## Getting Started

1. Copy the example files to create your local configs:
   ```bash
   cp config/automation_config.local.json.example config/automation_config.local.json
   cp config/service_config.local.json.example config/service_config.local.json
   ```

2. Edit the local files to customize for your Pi

3. Restart the dashboard to apply changes

## Notes

- Local config files are in `.gitignore` so they won't be committed
- You can use a `"comment"` field in local configs for documentation (ignored by the loader)
- The config loader runs at application startup, so restart after changes
- If a local config has syntax errors, it will be ignored and a warning printed
