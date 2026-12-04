# Watch Desk core

Staffing, driver quals, crews and call checks for a volunteer fire company. One install per company; nothing station-specific is in the code, everything is set up in the Manage pages.

**Status: v0.1, first building block.** Logins, members and driver quals, units and seats, ranks, roster import, unit-aware staffing (with a what-if check), JSON API. Inputs (timeclock, Active911, clear times) and GroupMe/push outputs come next.

## Install (Ubuntu 22.04/24.04 or Debian 12, as root)

```bash
apt-get update && apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/corey-bello/watchdesk-core/main/install.sh | bash
```

Then open `http://<server-ip>:8044` and create the station and admin login.

## Everyday

| Task | Command |
|---|---|
| Update to the latest version | `/opt/watchdesk/update.sh` |
| Is it running? | `systemctl status watchdesk` |
| Recent logs | `journalctl -u watchdesk -n 100` |
| Restart | `systemctl restart watchdesk` |
| Backups | nightly at 03:15 to `/var/lib/watchdesk/backups/` (30 days kept) |

Settings: `/etc/watchdesk/watchdesk.env` (data folder, port). Data: `/var/lib/watchdesk/` (database + secret key).

## How staffing is worked out

`watchdesk/staffing.py`. A unit is staffed when every required seat can be filled by a different person from who's in station: driver seats need a driver qual on that unit, crew seats need the seat's role (FF, EMT, either, anyone). The station band uses only primary units: RED nobody · YELLOW no primary unit · GREEN one primary at a time · BLUE all primaries at once.

## Development

```bash
python3 -m venv venv && . venv/bin/activate
pip install -r requirements.txt pytest
python -m pytest -q
WATCHDESK_DATA=./data flask --app watchdesk run --debug
```
