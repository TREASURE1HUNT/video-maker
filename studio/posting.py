"""Post queue: decides when each finished clip goes to which account, posts it, and tracks views."""
import re
import secrets
import threading
import time
from pathlib import Path

import json

from . import accounts, alerts, config, creators, ctx, jobs, live, safe, topic_route

_lock = threading.RLock()
_FILE = config.DATA_DIR / "posts.json"
try:
    _posts: list = json.loads(_FILE.read_text(encoding="utf-8")) if _FILE.exists() else []
except ValueError:
    _posts = []


def _mine() -> list:
    u = ctx.uid()
    return [p for p in _posts if p.get("user") == u]
OPEN = ("scheduled", "posting")


def _save():
    with _lock:
        tmp = _FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_posts, indent=1), encoding="utf-8")
        tmp.replace(_FILE)


def forget(uid: str):
    """Drop everything queued or recorded for a deleted account, so nothing is posted or retried for it any more."""
    with _lock:
        for p in _posts:
            if p.get("user") == uid:
                p["status"] = "deleted"          # the posting loop may be holding this one already: it then skips it
        _posts[:] = [p for p in _posts if p.get("user") != uid]
        _save()


def _day(t):
    return time.strftime("%Y-%m-%d", time.localtime(t))


def _mirror(p):
    """Copy the post's state onto its clip so the clip card can show it."""
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    if clip is not None:
        clip.setdefault("posts", {})[p["id"]] = {k: p.get(k) for k in ("account", "account_name", "platform", "status", "url", "due_at", "error")}
        jobs.save(job)


def _next_slot(account_id, gap_min, cap):
    """Earliest time that respects the gap between posts and the daily cap for this account."""
    mine = [p for p in _mine() if p["account"] == account_id and p["status"] in OPEN + ("posted",)]
    t = max(time.time(), max((p.get("posted_at") or p["due_at"] for p in mine), default=0) + gap_min * 60)
    for _ in range(30):
        if sum(1 for p in mine if _day(p.get("posted_at") or p["due_at"]) == _day(t)) < cap:
            break
        lt = time.localtime(t + 86400)
        t = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 9, 0, 0, 0, 0, -1))  # 9:00 next day
    return t


def enqueue(job, clip, account_ids, now=False, tiktok=None) -> list:
    tiktok = tiktok or {}
    if not isinstance(tiktok, dict):
        raise ValueError("Неверные настройки TikTok.")
    checked = {}
    for aid in account_ids:
        acc = accounts.get(aid)
        if not acc or acc["platform"] != "tiktok":
            continue
        meta = tiktok.get(aid)
        if not isinstance(meta, dict) or meta.get("consent") is not True or meta.get("privacy") not in accounts.TT_LEVELS:
            raise ValueError("Выберите видимость и подтвердите отправку клипа в TikTok.")
        opts = accounts.tiktok_post_options(acc)
        if meta["privacy"] not in opts["privacy"]:
            raise ValueError("TikTok не разрешает эту видимость для выбранного аккаунта.")
        checked[aid] = {"privacy": meta["privacy"], **{k: meta.get(k) is True and not opts[k]
                                                         for k in ("comment", "duet", "stitch")}}
    c = creators.get(job["creator"]) or creators.DEFAULTS
    made = []
    with _lock:
        if clip.get("media_removed"):
            return made
        for aid in account_ids:
            acc = accounts.get(aid)
            if not acc:
                continue
            if any(p["job"] == job["id"] and p["clip"] == clip["id"] and p["account"] == aid
                   and p["status"] in OPEN + ("posted",) for p in _mine()):
                continue  # never post the same clip to the same account twice
            due = time.time() if now else _next_slot(aid, c["post_gap_min"], c["daily_cap"])
            p = {"id": secrets.token_hex(8), "user": ctx.uid(), "job": job["id"], "clip": clip["id"], "creator": job["creator"],
                 "account": aid, "account_name": acc["name"], "platform": acc["platform"], "status": "scheduled",
                 "due_at": due, "created": time.time(), "title": clip.get("title") or clip.get("hook") or "Clip",
                 "score": clip.get("score", 0), "tries": 0, "url": "", "remote_id": "", "error": None, "views": None}
            if aid in checked:
                p["tiktok_options"] = checked[aid]
            _posts.append(p)
            made.append(p)
        _save()
    for p in made:
        _mirror(p)
    return made


def topic_targets(topic, rows):
    return [a["id"] for a in rows if a["platform"] in ("youtube", "instagram")
            and topic in a.get("topics", [])]


def on_clip_ready(job, clip):
    if job.get("retry_without_posting"):
        return
    opts = job.get("options", {})
    if job.get("kind") == "live" and job.get("creator"):
        # Streamer-specific destinations are an explicit allow-list. Never fall through
        # to a topic route if this creator has no eligible selected accounts.
        c = creators.get(job["creator"])
        if opts.get("autopost_disabled") or not c or not c["autopost"]:
            return
        if clip.get("local_selection"):
            if not opts.get("no_ai") or opts.get("autopost_disabled") is not False:
                return
        elif clip.get("review_required") or opts.get("no_ai") or clip.get("score", 0) < c["post_min_score"]:
            return
        ids = [aid for aid in dict.fromkeys(c["accounts"])
               if (accounts.get(aid) or {}).get("platform") in ("youtube", "instagram")]
        if ids:
            enqueue(job, clip, ids)
        return
    if clip.get("local_selection"):
        if opts.get("autopost_disabled") is not False:
            return
        if opts.get("topic") or opts.get("topic_auto"):
            if not opts.get("topic_autopost"):
                return
            topic = opts.get("topic") or topic_route.detect_local(job.get("title"))
            if topic:
                ids = topic_targets(topic, accounts.list_accounts())
                if ids:
                    enqueue(job, clip, ids)
                return
        creator = creators.get(job["creator"])
        if creator:
            ids = [aid for aid in creator["accounts"] if (accounts.get(aid) or {}).get("platform") in ("youtube","instagram")]
            if ids:
                enqueue(job, clip, ids)
        return
    if clip.get("review_required") or opts.get("no_ai"):
        return
    topic = opts.get("topic")
    if not topic and opts.get("topic_auto"):
        if job.get("kind") == "live" and "topic_detected" not in job:
            detected = topic_route.detect(job.get("title"), clip.get("title") or clip.get("description"))
            jobs._set(job, topic_detected=detected)
        topic = job.get("topic_detected")
    if topic or opts.get("topic_auto"):
        # Never leak clips into unrelated author routes, even when no account matches.
        if not opts.get("autopost_disabled") and topic and opts.get("topic_autopost") and clip.get("score", 0) > 0:
            ids = topic_targets(topic, accounts.list_accounts())
            if ids:
                enqueue(job, clip, ids)
        return
    c = creators.get(job["creator"])
    if opts.get("autopost_disabled") or not c or not c["autopost"] or not c["accounts"]:
        return
    if clip.get("score", 0) < c["post_min_score"]:
        return  # includes hand-made clips (score 0): those wait for you to press Post
    # TikTok requires explicit per-video consent and privacy selection.
    others = [aid for aid in c["accounts"] if (accounts.get(aid) or {}).get("platform") not in (None, "tiktok")]
    if not others:
        return
    made = enqueue(job, clip, others)
    if made:
        creators.log(c["id"], f"Queued for {len(made)} account(s): {clip.get('title') or clip.get('hook')}")


def _caption(clip, creator):
    return "\n\n".join(x for x in (clip.get("description", ""), creator.get("post_footer", "")) if x)


def _post(p):
    job = jobs.get(p["job"])
    clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
    acc = accounts.get(p["account"])
    version = clip.get("version") if clip else None
    try:
        if not clip or clip.get("status") != "done" or clip.get("media_removed"):
            raise RuntimeError("The clip no longer exists or is not finished.")
        if not acc:
            raise RuntimeError("That account was disconnected.")
        path = Path(job["dir"]) / "clips" / clip["file"]
        creator = creators.get(job["creator"]) or dict(creators.DEFAULTS, name="clips")
        text = jobs.clip_labels(job, clip)
        title, cap = text["title"], _caption(text, creator)
        # Each platform gets the same sanitized clip labels, without automatic hashtags.
        if acc["platform"] == "youtube":
            rid, url = accounts.youtube_upload(acc, path, title, cap, [], creator["privacy"])
        elif acc["platform"] == "instagram":
            rid, url = accounts.instagram_upload(acc, path, f"{title}\n\n{cap}", job["id"])
        elif acc["platform"] == "tiktok":
            selected = p.get("tiktok_options") or {}
            if selected.get("privacy") not in accounts.TT_LEVELS:
                raise RuntimeError("Откройте клип и вручную выберите видимость TikTok.")
            rid, url = accounts.tiktok_upload(acc, path, f"{title}\n\n{cap}", selected["privacy"], selected)
        else:
            raise RuntimeError("That kind of account is no longer supported.")
        p.update(status="posted", posted_at=time.time(), remote_id=rid, url=url, error=None)
        creators.log(p["creator"], f"Posted to {acc['name']}: {title}")
    except Exception as e:  # noqa: BLE001
        p["tries"] += 1
        raw = str(e)
        permanent = bool(re.search(r"\((?:400|401|403|404)\)|invalid_grant|invalid token|permission|disconnect|видимость|длиннее|проверку приложения|no longer exists", raw, re.I))
        reason = safe.friendly(e, 300)
        if re.search(r"\((?:401|403)\)|invalid_grant|invalid token", raw, re.I):
            reason = "Платформа отклонила доступ. Проверьте разрешения аккаунта или подключите его заново. " + reason
        p["error"] = reason
        if p["tries"] < 3 and clip and acc and not permanent:
            p.update(status="scheduled", due_at=time.time() + 600)  # try again in 10 minutes
        else:
            p["status"] = "failed"
            creators.log(p["creator"], f"Post failed on {p['account_name']}: {p['error']}")
            alerts.notify(f"post failed on {p['account_name']} ({p['title']}): {p['error'][:200]}", kind="post")
    with _lock:
        _save()
        _mirror(p)
        if p["status"] == "posted" and clip:
            posts = [item for item in _mine() if item["job"] == p["job"] and item["clip"] == p["clip"]]
            posted = {item["account"] for item in posts if item["status"] == "posted"}
            if not any(item["status"] in OPEN or (item["status"] == "failed" and item["account"] not in posted)
                       for item in posts):
                jobs.remove_posted_media(job, clip, version)


def _run():
    while True:
        time.sleep(15)
        due = [p for p in list(_posts) if p["status"] == "scheduled" and p["due_at"] <= time.time() and p.get("user")]
        for p in due:
            try:
                with ctx.as_user(p["user"]):
                    if accounts.settings()["paused"]:
                        continue
                    with _lock:
                        if p["status"] != "scheduled":
                            continue
                        p["status"] = "posting"
                    _post(p)
            except Exception:  # noqa: BLE001
                pass


def _stats_for(recent):
    for aid in {p["account"] for p in recent if p["platform"] == "youtube"}:
        acc = accounts.get(aid)
        if acc:
            views = accounts.youtube_views(acc, [p["remote_id"] for p in recent if p["account"] == aid])
            for p in recent:
                if p["account"] == aid and p["remote_id"] in views:
                    p["views"] = views[p["remote_id"]]
    for p in recent:
        acc = accounts.get(p["account"]) if p["platform"] == "instagram" else None
        if acc:
            v = accounts.instagram_views(acc, p["remote_id"])
            if v is not None:
                p["views"] = v


def _stats():
    while True:
        for uid in {p.get("user") for p in _posts if p.get("user")}:
            try:
                with ctx.as_user(uid):
                    _stats_for([p for p in _mine() if p["status"] == "posted" and time.time() - p["posted_at"] < 14 * 86400])
            except Exception:  # noqa: BLE001
                pass
        _save()
        time.sleep(1800)


def cancel(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] != "scheduled":
            raise ValueError("Only posts that are still waiting can be cancelled.")
        p["status"] = "cancelled"
        _save()
    _mirror(p)


def retry(pid):
    with _lock:
        p = next((p for p in _mine() if p["id"] == pid), None)
        if not p or p["status"] not in ("failed", "cancelled"):
            raise ValueError("Only failed or cancelled posts can be retried.")
        job = jobs.get(p["job"])
        clip = next((c for c in job["clips"] if c["id"] == p["clip"]), None) if job else None
        if clip and clip.get("media_removed"):
            raise ValueError("Make this clip again before retrying: its local video was removed after posting.")
        p.update(status="scheduled", due_at=time.time(), tries=0, error=None)
        _save()
    _mirror(p)


def clean_published_clips():
    """Free local MP4s whose publication succeeded; keep unposted or pending work."""
    freed, count = 0, 0
    with _lock:
        groups = {}
        for post in _mine():
            groups.setdefault((post["job"], post["clip"]), []).append(post)
        for (jid, cid), group in groups.items():
            if not any(p["status"] == "posted" for p in group):
                continue
            if any(p["status"] in OPEN or p["status"] == "failed" for p in group):
                continue
            job = jobs.get(jid)
            if not job or job.get("status") != "done":
                continue
            clip = next((c for c in job["clips"] if c["id"] == cid), None)
            if clip:
                size = jobs.remove_posted_media(job, clip, clip.get("version"), explicit=True)
                count += bool(size)
                freed += size
    return {"count": count, "bytes": freed}


def overview() -> dict:
    today = _day(time.time())
    _posts = _mine()  # everything below is about the signed-in user only
    rows = []
    all_cs, all_js = creators.all_creators(), jobs.list_jobs()
    for c in all_cs:
        js = [j for j in all_js if j["creator"] == c["id"]]
        clips = [k for j in js for k in j["clips"] if k.get("status") == "done"]
        ps = [p for p in _posts if p["creator"] == c["id"]]
        views = sum(p["views"] or 0 for p in ps)
        rows.append({
            "id": c["id"], "name": c["name"],
            "state": "recording" if live.active_for(c["id"]) else "waiting" if c["auto_watch"] and c["channel"] else "idle",
            "autopost": c["autopost"] and bool(c["accounts"]),
            "clips_today": sum(1 for k in clips if _day(k.get("made_at", 0)) == today), "clips_total": len(clips),
            "posted_today": sum(1 for p in ps if p["status"] == "posted" and _day(p["posted_at"]) == today),
            "posted_total": sum(1 for p in ps if p["status"] == "posted"),
            "queued": sum(1 for p in ps if p["status"] in OPEN), "failed": sum(1 for p in ps if p["status"] == "failed"),
            "views": views, "earnings": round(views / 1000 * c["rate_per_1k"], 2)})
    names = {c["id"]: c["name"] for c in all_cs}
    queue = sorted((p for p in _posts if p["status"] in OPEN), key=lambda p: p["due_at"])
    done = sorted((p for p in _posts if p["status"] in ("posted", "failed")), key=lambda p: -(p.get("posted_at") or p["due_at"]))[:15]
    show = [{**{k: v for k, v in p.items() if k != "user"}, "creator_name": names.get(p["creator"], "")} for p in queue + done]
    # last 14 days, oldest first, for the home graph
    days = [_day(time.time() - 86400 * i) for i in range(13, -1, -1)]
    made, posted, views = {d: 0 for d in days}, {d: 0 for d in days}, {d: 0 for d in days}
    for j in all_js:
        for k in j["clips"]:
            d = _day(k.get("made_at") or j["created"])
            if k.get("status") == "done" and d in made:
                made[d] += 1
    for p in _posts:
        if p["status"] == "posted" and _day(p["posted_at"]) in posted:
            posted[_day(p["posted_at"])] += 1
            views[_day(p["posted_at"])] += p["views"] or 0
    daily = [{"day": d, "clips": made[d], "posted": posted[d], "views": views[d]} for d in days]
    return {"paused": accounts.settings()["paused"], "creators": rows, "posts": show, "daily": daily,
            "alerts": alerts.configured(), "recording": len(live.active_mine())}


def digest_text() -> str:
    o = overview()
    lines = ["PeakCut daily summary"]
    for r in o["creators"]:
        lines.append(f"- {r['name']}: {r['state']}, {r['clips_today']} clips today, {r['posted_today']} posted today, "
                     f"{r['queued']} waiting, {r['failed']} failed, {r['views']} views")
    if not o["creators"]:
        lines.append("No creators set up yet.")
    if o["paused"]:
        lines.append("Posting is paused.")
    return "\n".join(lines)


def start():
    with _lock:
        for p in _posts:
            if p["status"] == "posting":  # interrupted mid-upload last time
                p.update(status="failed", error="The studio closed during this upload. Check the account, then retry.")
        _save()
    jobs.on_clip_ready.append(on_clip_ready)
    threading.Thread(target=_run, daemon=True).start()
    threading.Thread(target=_stats, daemon=True).start()
    threading.Thread(target=alerts.digest_loop, args=(digest_text,), daemon=True).start()
    threading.Thread(target=alerts.keep_awake_loop,
                     args=(lambda: bool(live.active()) or any(p["status"] in OPEN for p in _posts),), daemon=True).start()
