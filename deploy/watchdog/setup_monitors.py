"""Create the Uptime Kuma admin (first run), the Watch Desk alert channel, and every monitor
in /etc/watchdog/monitors.json. Safe to run again: existing monitors (same name) are left alone.

Run inside the watchdog container:  kuma-setup
It asks for the Kuma login and the Watch Desk input token; neither is stored by this script
(Kuma keeps its own login; the token is saved in Kuma's webhook settings).
"""
import getpass
import json
import sys

from uptime_kuma_api import MonitorType, NotificationType, UptimeKumaApi

URL = "http://127.0.0.1:3001"
TYPES = {"http": MonitorType.HTTP, "keyword": MonitorType.KEYWORD, "port": MonitorType.PORT, "ping": MonitorType.PING}


def main():
    cfg = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "/etc/watchdog/monitors.json"))
    api = UptimeKumaApi(URL)
    user = input("Uptime Kuma username: ").strip()
    if api.need_setup():
        print("First run: this creates the Kuma admin login.")
        pw = getpass.getpass("New password (10+ characters): ")
        if len(pw) < 10 or pw != getpass.getpass("Same password again: "):
            sys.exit("Passwords too short or don't match.")
        api.setup(user, pw)
    else:
        pw = getpass.getpass("Password: ")
    api.login(user, pw)

    notes = {n["name"]: n for n in api.get_notifications()}
    alert = cfg.get("alert", {})
    if alert.get("url") and alert.get("name") not in notes:
        tok = getpass.getpass("Watch Desk input token (Integrations > Tokens, starts with wd_): ").strip()
        api.add_notification(name=alert["name"], type=NotificationType.WEBHOOK, isDefault=True, applyExisting=True,
                             webhookURL=alert["url"], webhookContentType="json",
                             webhookAdditionalHeaders=json.dumps({"Authorization": "Bearer " + tok}))
        print(f"+ alert channel: {alert['name']}")
    note_ids = [n["id"] for n in api.get_notifications()]

    have = {m["name"] for m in api.get_monitors()}
    for m in cfg["monitors"]:
        if m["name"] in have:
            print(f"= {m['name']} (already there)")
            continue
        kw = {k: v for k, v in m.items() if k not in ("name", "type")}
        kw.setdefault("interval", 60)
        kw.setdefault("retryInterval", 30)
        kw.setdefault("maxretries", 2)       # down only after 3 failed checks in a row (~2 min): no alerts for a blip
        api.add_monitor(type=TYPES[m["type"]], name=m["name"], notificationIDList=note_ids, **kw)
        print(f"+ {m['name']}")
    api.disconnect()
    print("Done. Open the Kuma dashboard to see them go green.")


if __name__ == "__main__":
    main()
