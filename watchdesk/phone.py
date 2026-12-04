"""The phone app: installable web app (manifest, service worker, icons),
My notifications page, push subscribe / unsubscribe / test."""
import io
import json

from flask import (Blueprint, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, url_for)

from . import push
from .auth import check_csrf, login_required
from .db import audit, get_db

bp = Blueprint("phone", __name__)

SW = r"""
// Watch Desk service worker: shows pushes, opens the app when one is tapped.
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) { d = {body: e.data ? e.data.text() : ''}; }
  e.waitUntil(self.registration.showNotification(d.title || 'Watch Desk', {
    body: d.body || '', tag: d.tag || undefined, renotify: !!d.tag,
    icon: '/icon-192.png', badge: '/icon-192.png', data: {url: d.url || '/live'}
  }));
});
self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || '/live';
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(list => {
    for (const c of list) { if ('focus' in c) { c.navigate(url); return c.focus(); } }
    return self.clients.openWindow(url);
  }));
});
self.addEventListener('fetch', () => {});
"""


def _station():
    return get_db().execute("SELECT * FROM station WHERE id = 1").fetchone()


def _badge(st):
    import re
    short = (st["short_name"] or st["name"] or "WD") if st else "WD"
    digits = re.findall(r"\d+", short)
    return digits[-1][:3] if digits else "".join(w[0] for w in short.split()[:2]).upper()


@bp.route("/manifest.webmanifest")
def manifest():
    st = _station()
    name = (st["name"] if st else None) or "Watch Desk"
    body = {
        "name": name, "short_name": (st["short_name"] if st and st["short_name"] else name)[:12],
        "start_url": "/live", "scope": "/", "display": "standalone",
        "background_color": "#000000", "theme_color": (st["color_primary"] if st and st["color_primary"] else "#0b2545"),
        "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }
    return Response(json.dumps(body), mimetype="application/manifest+json")


@bp.route("/sw.js")
def service_worker():
    return Response(SW, mimetype="text/javascript", headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


_icon_cache = {}


@bp.route("/icon-<int:size>.png")
def icon(size):
    if size not in (180, 192, 512):
        abort(404)
    st = _station()
    bg = (st["color_primary"] if st and st["color_primary"] else "#0b2545")
    fg = (st["color_accent"] if st and st["color_accent"] else "#d4a017")
    text = _badge(st)
    key = (size, bg, fg, text)
    if key not in _icon_cache:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGB", (size, size), bg)
        d = ImageDraw.Draw(img)
        pad = int(size * 0.08)
        d.rounded_rectangle([pad, pad, size - pad, size - pad], radius=int(size * 0.14), outline=fg, width=max(3, size // 40))
        fsize = int(size * (0.46 if len(text) <= 2 else 0.34))
        try:
            font = ImageFont.load_default(size=fsize)
        except TypeError:
            font = ImageFont.load_default()
        box = d.textbbox((0, 0), text, font=font)
        d.text(((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]), text, fill=fg, font=font)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        _icon_cache[key] = buf.getvalue()
    return Response(_icon_cache[key], mimetype="image/png", headers={"Cache-Control": "max-age=86400"})


@bp.route("/me/notifications", methods=["GET", "POST"])
@login_required("viewer")
def my_notifications():
    db = get_db()
    uid = g.user["id"]
    if request.method == "POST":
        f = request.form
        if f.get("action") == "remove":
            db.execute("DELETE FROM devices WHERE id = ? AND user_id = ?", (int(f.get("device_id") or 0), uid))
            audit(g.user["username"], "phone_removed", f.get("device_id", ""))
            flash("Phone removed. It won't get pushes any more.")
        else:
            for k, _l, _d in push.KINDS:
                db.execute("INSERT INTO notify_prefs (user_id, kind, push) VALUES (?,?,?) "
                           "ON CONFLICT(user_id, kind) DO UPDATE SET push = excluded.push",
                           (uid, k, 1 if f.get(k) else 0))
            flash("Saved.")
        db.commit()
        return redirect(url_for("phone.my_notifications"))
    devices = db.execute("SELECT * FROM devices WHERE user_id = ? ORDER BY id", (uid,)).fetchall()
    return render_template("me_notifications.html", kinds=push.KINDS, prefs=push.prefs(uid),
                           devices=devices, public_key=push.keys()[1],
                           secure=request.is_secure or request.host.split(":")[0] in ("localhost", "127.0.0.1"))


def _json_user():
    if g.get("user") is None:
        abort(401)
    check_csrf()
    return request.get_json(silent=True) or {}


@bp.route("/api/push/subscribe", methods=["POST"])
def subscribe():
    data = _json_user()
    sub = data.get("subscription") or {}
    endpoint, keys = sub.get("endpoint", ""), sub.get("keys") or {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        abort(400, "Bad subscription")
    label = (data.get("label") or "Phone")[:40]
    db = get_db()
    db.execute("INSERT INTO devices (user_id, endpoint, p256dh, auth, label) VALUES (?,?,?,?,?) "
               "ON CONFLICT(endpoint) DO UPDATE SET user_id = excluded.user_id, p256dh = excluded.p256dh, "
               "auth = excluded.auth, label = excluded.label, last_error = ''",
               (g.user["id"], endpoint, keys["p256dh"], keys["auth"], label))
    did = db.execute("SELECT id FROM devices WHERE endpoint = ?", (endpoint,)).fetchone()["id"]
    audit(g.user["username"], "phone_added", label)
    db.commit()
    return jsonify(ok=True, device_id=did)


@bp.route("/api/push/unsubscribe", methods=["POST"])
def unsubscribe():
    data = _json_user()
    get_db().execute("DELETE FROM devices WHERE endpoint = ? AND user_id = ?", (data.get("endpoint", ""), g.user["id"]))
    get_db().commit()
    return jsonify(ok=True)


@bp.route("/api/push/test", methods=["POST"])
def test():
    data = _json_user()
    db = get_db()
    q = "SELECT id FROM devices WHERE user_id = ?"
    args = [g.user["id"]]
    if data.get("endpoint"):
        q += " AND endpoint = ?"
        args.append(data["endpoint"])
    ids = [r["id"] for r in db.execute(q, args)]
    if not ids:
        return jsonify(ok=False, detail="This phone isn't set up for notifications yet.")
    n, detail = push.send("test", f"Test notification for {g.user['username']}. Tap to open the station screen.",
                          device_ids=ids, wait=True)
    return jsonify(ok=n > 0, detail=detail)
