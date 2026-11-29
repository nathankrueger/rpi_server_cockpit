## A cockpit to monitor / control the status of a home media server running on RaspberryPi

### *** Disclaimer: Written mostly with Claude (Sonnet 4.5; UI redesign and full review with Opus 5.5)

* To enable the systemctl (start / stop services) add this line to sudoers via `sudo visudo`:
`$USER ALL=(ALL) NOPASSWD: /bin/systemctl start *, /bin/systemctl stop *, /bin/systemctl restart *`

* To enable rebooting, add this line to sudoers via `sudo visudo`: `$USER ALL=(ALL) NOPASSWD: /sbin/reboot`

## How to install service (rpi)
The unit files in `services/` are templates (`@USER@`, `@REPO_DIR@`);
`service_mod.sh` fills them in for whoever runs it and wherever the repo is
checked out, so this works unchanged on any Pi:
```
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./scripts/service_mod.sh --install pi-dashboard
```
Re-run `--install` after pulling a change to a `.service` file; it re-renders
the unit and restarts the service.

### Commands to run
```
sudo systemctl daemon-reload
sudo systemctl stop pi-dashboard.service
sudo systemctl start pi-dashboard.service
sudo systemctl restart pi-dashboard.service
sudo systemctl status pi-dashboard.service
```
