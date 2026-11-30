"""Bug reports, feature ideas and other messages from users, read by admins in the admin dashboard."""
import io
import json
import os
import tempfile
from pathlib import Path
import re
import time
import httpx
from PIL import Image, UnidentifiedImageError

import sqlalchemy as sa

from . import config, db, notices

KINDS = {"bug": "Bug report", "idea": "Feature idea", "other": "Message"}
STATUSES = ("new", "seen", "done")


class Refused(ValueError):
    pass


def submit(uid: str, kind: str, message: str, page: str = "", context: str = "") -> dict:
    kind = kind if kind in KINDS else "other"
    message = (message or "").strip()
    if len(message) < 3:
        raise Refused("Write a few words so we know what you mean.")
    if len(message) > 4000:
        raise Refused("That's a bit long. Keep it under 4,000 characters.")
    now = time.time()
    with db.engine.begin() as c:
        fid = c.execute(db.feedback.insert().values(user_id=uid, t=now, kind=kind, message=message,
                                                    page=(page or "")[:200], context=(context or "")[:1000],
                                                    status="new", updated_at=now)).inserted_primary_key[0]
        who = c.execute(sa.select(db.users.c.email).where(db.users.c.id == uid)).scalar() or "someone"
        admins = [r[0] for r in c.execute(sa.select(db.users.c.id).where(db.users.c.is_admin == sa.true(),
                                                                         db.users.c.disabled == sa.false()))]
        for a in admins:
            notices.add(a, "feedback", f"New {KINDS[kind].lower()} from {who}", message[:140], "/admin/feedback", conn=c)
    return {"id": fid}


PHOTO_LIMIT = 5 * 1024 * 1024


def prepare_photo(raw: bytes) -> bytes:
    if not raw or len(raw) > PHOTO_LIMIT:
        raise Refused("Фото должно быть не больше 5 МБ.")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in {"PNG", "JPEG", "WEBP"} or img.width * img.height > 16_000_000:
                raise Refused("Поддерживаются PNG, JPEG и WEBP до 16 мегапикселей.")
            img.thumbnail((1920, 1920))
            result = io.BytesIO()
            img.convert("RGB").save(result, "JPEG", quality=88)
            return result.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError):
        raise Refused("Не удалось прочитать фото.") from None


def photo_path(fid):
    return config.DATA_DIR / "feedback-photos" / f"{int(fid)}.jpg"


def _telegram_path():
    return config.DATA_DIR / "feedback-telegram.json"


def _telegram_settings():
    try:
        local = json.loads(_telegram_path().read_text(encoding="utf-8"))
        if isinstance(local, dict) and local.get("token") and local.get("chat"):
            return str(local["token"]), str(local["chat"])
    except (OSError, ValueError):
        pass
    return (config.env("CLIP_MAKER_FEEDBACK_BOT_TOKEN", "").strip(),
            config.env("CLIP_MAKER_FEEDBACK_CHAT_ID", "").strip())


def _valid_telegram(token, chat):
    return bool(re.fullmatch(r"\d{5,}:[\w-]{20,}", token) and re.fullmatch(r"-?\d{1,24}", chat))


def telegram_status():
    return {"configured": _valid_telegram(*_telegram_settings())}


def setup_telegram(token, chat):
    token = token.strip() or _telegram_settings()[0]
    chat = chat.strip()
    if not _valid_telegram(token, chat):
        raise Refused("Укажите токен бота и числовой ID личного чата.")
    try:
        response = httpx.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id": chat, "text": "Clip Maker: проверка доставки жалоб."},
                              timeout=8, follow_redirects=False)
        ok = response.is_success and response.json().get("ok") is True
    except (httpx.HTTPError, ValueError, AttributeError):
        ok = False
    if not ok:
        raise Refused("Telegram не доставил тест. Откройте чат с ботом, нажмите «Старт» и проверьте токен и ID чата.")
    path = _telegram_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as fp:
            tmp = Path(fp.name)
            json.dump({"token": token, "chat": chat}, fp)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return {"configured": True}


def forward_telegram(fid: int, kind: str, message: str, photo=None) -> str:
    """Forward the submitted description only; never send internal context or user details."""
    token, chat = _telegram_settings()
    if not token or not chat:
        return "not_configured"
    if not _valid_telegram(token, chat) and not (
        re.fullmatch(r"\d{5,}:[\w-]{20,}", token) and re.fullmatch(r"@[A-Za-z0-9_]{5,}", chat)
    ):
        return "failed"
    text = re.sub(r"\b(?:\d{5,}:[\w-]{20,}|dahl_[\w-]{12,}|sk-[\w-]{12,})\b", "[скрыто]", message)
    try:
        response = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": f"clip maker · обращение №{fid}\n\n{text[:3750]}",
                  "link_preview_options": {"is_disabled": True}},
            timeout=8, follow_redirects=False,
        )
        if not response.is_success or response.json().get("ok") is not True:
            return "failed"
        if photo:
            response = httpx.post(f"https://api.telegram.org/bot{token}/sendPhoto",
                                  data={"chat_id":chat, "caption":f"clip maker · фото к обращению №{fid}"},
                                  files={"photo":("report.jpg",photo,"image/jpeg")}, timeout=12, follow_redirects=False)
            if not response.is_success or response.json().get("ok") is not True:
                return "photo_failed"
        return "sent"
    except (httpx.HTTPError, ValueError, AttributeError):
        return "failed"


def listing(status: str = "") -> dict:
    f, u = db.feedback.c, db.users.c
    q = (sa.select(db.feedback, u.email, u.name).select_from(db.feedback.outerjoin(db.users, u.id == f.user_id))
         .order_by(f.t.desc()).limit(300))
    if status in STATUSES:
        q = q.where(f.status == status)
    with db.engine.connect() as c:
        rows = c.execute(q).all()
        counts = dict(c.execute(sa.select(f.status, sa.func.count()).group_by(f.status)).all())
    return {"items": [{"id": r.id, "t": r._mapping["t"], "kind": r.kind, "message": r.message, "page": r.page,
                       "context": r.context, "photo": photo_path(r.id).is_file(), "status": r.status, "email": r.email or "", "name": r.name or ""} for r in rows],
            "counts": {s: int(counts.get(s, 0)) for s in STATUSES}}


def set_status(fid: int, status: str):
    if status not in STATUSES:
        raise Refused("Unknown status.")
    with db.engine.begin() as c:
        done = c.execute(db.feedback.update().where(db.feedback.c.id == fid).values(status=status, updated_at=time.time()))
        if done.rowcount != 1:
            raise Refused("That message no longer exists.")
