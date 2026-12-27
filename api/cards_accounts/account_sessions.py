"""Shared Cards sessions. The cookie contains only an opaque random identifier."""

import hashlib
import secrets
import time
from datetime import timedelta
from urllib.parse import urlsplit

from flask import current_app, jsonify, request
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError
from cards_accounts.extensions import db
from cards_accounts.models import User, with_profile_preferences
from cards_accounts.time_utils import utcnow


class AccountSession(db.Model):
    __tablename__ = "account_sessions"

    token_hash = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    csrf_token = db.Column(db.String(64), nullable=False)
    credential_hash = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_seen_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)


SIGNED_IN_SESSION_DAYS = 400
SIGNED_IN_SESSION_TTL = timedelta(days=SIGNED_IN_SESSION_DAYS)
SIGNED_IN_COOKIE_MAX_AGE = SIGNED_IN_SESSION_DAYS * 24 * 3600
ANONYMOUS_SESSION_TTL = timedelta(minutes=30)
ANONYMOUS_COOKIE_MAX_AGE = 1800
SESSION_REFRESH_INTERVAL = timedelta(days=1)
EXPIRED_SESSION_SWEEP_INTERVAL = 60.0


def _should_sweep_expired():
    now = time.monotonic()
    last = current_app.extensions.get("cards.last_session_sweep", 0.0)
    if now - last < EXPIRED_SESSION_SWEEP_INTERVAL:
        return False
    current_app.extensions["cards.last_session_sweep"] = now
    return True


def fingerprint(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def cookie_name():
    if current_app.config.get("CARDS_COOKIE_NAME"):
        return current_app.config["CARDS_COOKIE_NAME"]
    if current_app.config["CARDS_COOKIE_SECURE"]:
        if current_app.config.get("CARDS_COOKIE_DOMAIN"):
            return "__Secure-cards_session"
        return "__Host-cards_session"
    return "cards_session"


LEGACY_HOST_COOKIE_NAME = "__Host-cards_session"


def _legacy_host_cookie_enabled():
    return bool(
        not current_app.config.get("CARDS_COOKIE_NAME")
        and current_app.config["CARDS_COOKIE_SECURE"]
        and current_app.config.get("CARDS_COOKIE_DOMAIN")
    )


def _legacy_cookie_present():
    return _legacy_host_cookie_enabled() and LEGACY_HOST_COOKIE_NAME in request.cookies


def _session_cookie_values():
    primary = request.cookies.get(cookie_name(), "")
    legacy = (
        request.cookies.get(LEGACY_HOST_COOKIE_NAME, "")
        if _legacy_host_cookie_enabled()
        else ""
    )
    return primary, legacy


def _presented_cookie_hashes():
    primary, legacy = _session_cookie_values()
    hashes = set()
    for raw in (primary, legacy):
        if raw and len(raw) <= 128:
            hashes.add(fingerprint(raw))
    return hashes


def _delete_token_hashes(token_hashes, *, expunge_rows=()):
    hashes = {token_hash for token_hash in token_hashes if token_hash}
    for row in expunge_rows:
        if row is not None and row in db.session:
            db.session.expunge(row)
    if not hashes:
        return
    try:
        AccountSession.query.filter(
            AccountSession.token_hash.in_(hashes)
        ).delete(synchronize_session=False)
        db.session.commit()
    except (StaleDataError, ObjectDeletedError):
        db.session.rollback()


def _delete_legacy_host_cookie(response):
    response.delete_cookie(
        LEGACY_HOST_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=True,
        samesite="Lax",
    )


def clear_legacy_session_cookie(response):
    if not _legacy_cookie_present():
        return response
    primary_raw, legacy_raw = _session_cookie_values()
    if legacy_raw and len(legacy_raw) <= 128 and legacy_raw != primary_raw:
        _delete_token_hashes((fingerprint(legacy_raw),))
    _delete_legacy_host_cookie(response)
    return response


def _read_session_cookie():
    resolved = request.environ.get("cards.session_raw")
    if resolved:
        return resolved
    primary, legacy = _session_cookie_values()
    return primary or legacy


def _load_valid_session(raw, now):
    if not raw or len(raw) > 128:
        return None
    row = db.session.get(AccountSession, fingerprint(raw))
    if not row:
        return None
    user = db.session.get(User, row.user_id) if row.user_id else None
    from cards_accounts.deletions import is_deleting

    invalid_user = row.user_id and (
        not user
        or is_deleting(row.user_id)
        or not user.email_verified
        or not secrets.compare_digest(
            (row.credential_hash or "").encode("utf-8"),
            fingerprint(user.password_hash).encode("utf-8"),
        )
    )
    if row.expires_at <= now or invalid_user:
        _delete_token_hashes((row.token_hash,), expunge_rows=(row,))
        return None
    return row


def current_session():
    if "cards.session" in request.environ:
        return request.environ["cards.session"]
    request.environ["cards.session"] = None
    request.environ["cards.session_raw"] = None
    request.environ["cards.session_source"] = None
    request.environ["cards.session_superseded"] = ()
    if not current_app.config.get("CARDS_ACCOUNT_ENABLED"):
        return None

    primary_raw, legacy_raw = _session_cookie_values()
    if not primary_raw and not legacy_raw:
        return None

    now = utcnow()
    primary_hash = (
        fingerprint(primary_raw) if primary_raw and len(primary_raw) <= 128 else None
    )
    legacy_hash = (
        fingerprint(legacy_raw) if legacy_raw and len(legacy_raw) <= 128 else None
    )
    primary_row = _load_valid_session(primary_raw, now)
    primary_user_id = primary_row.user_id if primary_row is not None else None
    same_token = bool(primary_hash and legacy_hash and primary_hash == legacy_hash)

    chosen_row = None
    chosen_raw = None
    source = None
    superseded = []

    if primary_row is not None and primary_user_id is not None:
        chosen_row = primary_row
        chosen_raw = primary_raw
        source = "primary"
        if legacy_hash and not same_token:
            superseded.append((legacy_hash, None))
    else:
        legacy_row = (
            primary_row
            if same_token
            else _load_valid_session(legacy_raw, now)
        )
        legacy_user_id = legacy_row.user_id if legacy_row is not None else None
        if legacy_row is not None and legacy_user_id is not None:
            chosen_row = legacy_row
            chosen_raw = legacy_raw
            source = "legacy"
            if primary_row is not None and primary_hash != legacy_hash:
                superseded.append((primary_hash, primary_row))
        elif primary_row is not None:
            chosen_row = primary_row
            chosen_raw = primary_raw
            source = "primary"
            if legacy_row is not None and legacy_hash != primary_hash:
                superseded.append((legacy_hash, legacy_row))
        elif legacy_row is not None:
            chosen_row = legacy_row
            chosen_raw = legacy_raw
            source = "legacy"

    if chosen_row is None:
        return None

    try:
        if chosen_row.last_seen_at < now - timedelta(minutes=1):
            chosen_row.last_seen_at = now
            db.session.commit()
    except (StaleDataError, ObjectDeletedError):
        db.session.rollback()
        return None

    request.environ["cards.session"] = chosen_row
    request.environ["cards.session_raw"] = chosen_raw
    request.environ["cards.session_source"] = source
    request.environ["cards.session_superseded"] = tuple(superseded)
    return chosen_row


def session_user():
    row = current_session()
    if not row:
        return None
    try:
        user_id = row.user_id
    except ObjectDeletedError:
        db.session.rollback()
        request.environ["cards.session"] = None
        return None
    return db.session.get(User, user_id) if user_id else None


def is_active_session_for_user(token_hash, user):
    if not token_hash or user is None or not user.email_verified:
        return False
    row = (
        AccountSession.query.populate_existing()
        .filter_by(token_hash=token_hash, user_id=user.id)
        .with_for_update()
        .one_or_none()
    )
    if row is None or row.expires_at <= utcnow():
        return False
    return secrets.compare_digest(
        (row.credential_hash or "").encode("utf-8"),
        fingerprint(user.password_hash).encode("utf-8"),
    )


def valid_origin():
    origin = request.headers.get("Origin")
    public = urlsplit(current_app.config["CARDS_PUBLIC_URL"])
    allowed = {f"{public.scheme}://{public.netloc}"}
    extra = current_app.config.get("CARDS_EXTRA_ORIGINS", "")
    if isinstance(extra, str):
        extra = extra.split(",")
    for value in extra or ():
        parsed = urlsplit(str(value).strip().rstrip("/"))
        if parsed.scheme == "https" and parsed.netloc and not parsed.path:
            allowed.add(f"{parsed.scheme}://{parsed.netloc}")
    if public.hostname in {"localhost", "127.0.0.1"}:
        allowed.update(
            f"http://{host}:{port}"
            for host in ("localhost", "127.0.0.1")
            for port in range(3000, 3020)
        )
        # Disposable development stacks use explicitly configured loopback ports.
        origins = current_app.config.get("CORS_ORIGINS", [])
        if isinstance(origins, str):
            origins = origins.split(",")
        allowed.update(
            value.strip().rstrip("/")
            for value in origins
            if urlsplit(value.strip()).scheme == "http"
            and urlsplit(value.strip()).hostname in {"localhost", "127.0.0.1"}
        )
    return origin in allowed


def valid_csrf(row):
    token = request.headers.get("X-CSRF-Token", "")
    if not row or not token or not valid_origin():
        return False
    try:
        expected = row.csrf_token
    except ObjectDeletedError:
        db.session.rollback()
        request.environ["cards.session"] = None
        return False
    return secrets.compare_digest(expected.encode("utf-8"), token.encode("utf-8"))


def new_session(user=None):
    user_id = user.id if user else None
    credential_hash = fingerprint(user.password_hash) if user else None
    old = current_session()
    hashes_to_delete = _presented_cookie_hashes()
    if old is not None:
        identity = inspect(old).identity
        if identity and identity[0]:
            hashes_to_delete.add(identity[0])
        if old in db.session:
            db.session.expunge(old)
    for sup_hash, sup_row in request.environ.get("cards.session_superseded", ()):
        if sup_hash:
            hashes_to_delete.add(sup_hash)
        if sup_row is not None and sup_row in db.session:
            db.session.expunge(sup_row)
    now = utcnow()
    if hashes_to_delete:
        AccountSession.query.filter(
            AccountSession.token_hash.in_(hashes_to_delete)
        ).delete(synchronize_session=False)
    if _should_sweep_expired():
        AccountSession.query.filter(AccountSession.expires_at <= now).delete(
            synchronize_session=False
        )
    raw = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    row = AccountSession(
        token_hash=fingerprint(raw),
        user_id=user_id,
        csrf_token=csrf_token,
        credential_hash=credential_hash,
        created_at=now,
        last_seen_at=now,
        expires_at=now + (SIGNED_IN_SESSION_TTL if user_id else ANONYMOUS_SESSION_TTL),
    )
    db.session.add(row)
    try:
        db.session.commit()
    except (StaleDataError, ObjectDeletedError):
        db.session.rollback()
        if user_id is not None:
            raise
        if hashes_to_delete:
            AccountSession.query.filter(
                AccountSession.token_hash.in_(hashes_to_delete)
            ).delete(synchronize_session=False)
        db.session.add(row)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise
    row._csrf_token = csrf_token
    request.environ["cards.session"] = row
    request.environ["cards.session_raw"] = raw
    request.environ["cards.session_source"] = "primary"
    request.environ["cards.session_superseded"] = ()
    return row, raw


def session_response(rotate=False, user=None, user_data=None):
    row = None if rotate else current_session()
    raw = None
    if row is None and user is not None:
        # Caller holds the User row lock and handles commit-time races.
        row, raw = new_session(user)
    legacy_cookie_present = _legacy_cookie_present()
    promote_legacy = (
        row is not None
        and raw is None
        and request.environ.get("cards.session_source") == "legacy"
    )
    superseded = (
        request.environ.get("cards.session_superseded", ())
        if raw is None and not rotate
        else ()
    )
    try:
        if row is None:
            row, raw = new_session()
        elif raw is None:
            if row.user_id:
                now = utcnow()
                if (
                    row.expires_at
                    < now + SIGNED_IN_SESSION_TTL - SESSION_REFRESH_INTERVAL
                ):
                    row.expires_at = now + SIGNED_IN_SESSION_TTL
                    db.session.commit()
                    raw = _read_session_cookie()
                elif promote_legacy:
                    raw = _read_session_cookie()
            elif promote_legacy:
                raw = _read_session_cookie()
        user_id, csrf_token = row.user_id, row.csrf_token
        active_token_hash = row.token_hash
    except (StaleDataError, ObjectDeletedError):
        db.session.rollback()
        request.environ["cards.session"] = None
        row, raw = new_session()
        user_id = None
        user_data = None
        csrf_token = getattr(row, "_csrf_token", None) or row.csrf_token
        active_token_hash = None
        superseded = ()
    if superseded:
        superseded_hashes = [
            sup_hash for sup_hash, _ in superseded if sup_hash and sup_hash != active_token_hash
        ]
        superseded_rows = [
            sup_row
            for sup_hash, sup_row in superseded
            if sup_hash and sup_hash != active_token_hash and sup_row is not None
        ]
        if superseded_hashes:
            _delete_token_hashes(superseded_hashes, expunge_rows=superseded_rows)
        request.environ["cards.session_superseded"] = ()
    data = None
    if user_id:
        if user_data is not None:
            data = (
                dict(user_data)
                if "preferences" in user_data
                else with_profile_preferences(user_data, user_id)
            )
        else:
            try:
                account_user = db.session.get(User, user_id)
                if account_user is not None and account_user.email_verified:
                    data = account_user.to_dict()
            except (NoResultFound, StaleDataError, ObjectDeletedError):
                db.session.rollback()
                data = None
    if data:
        data["id"] = str(data["id"])
    response = jsonify(user=data, csrf_token=csrf_token)
    if raw:
        cookie_kwargs = dict(
            httponly=True,
            secure=current_app.config["CARDS_COOKIE_SECURE"],
            samesite="Lax",
            path="/",
            max_age=(
                SIGNED_IN_COOKIE_MAX_AGE if data else ANONYMOUS_COOKIE_MAX_AGE
            ),
        )
        domain = current_app.config.get("CARDS_COOKIE_DOMAIN") or None
        if domain:
            cookie_kwargs["domain"] = domain
        response.set_cookie(cookie_name(), raw, **cookie_kwargs)
    if legacy_cookie_present:
        _delete_legacy_host_cookie(response)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Vary"] = "Cookie"
    return response


def protect_cookie_requests():
    """Compatibility alias for the injected account guard."""
    from cards_accounts.account_http import protect_cookie_requests as protect

    return protect()
