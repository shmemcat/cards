from cards_accounts.deletions import is_deleting
import re
import os
import jwt
import secrets
from flask import Blueprint, request, jsonify, g, current_app
from datetime import timedelta
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError, NoResultFound
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

from cards_accounts.account_sessions import is_active_session_for_user
from cards_accounts.extensions import db, limiter
from cards_accounts.models import (
    User,
    PasswordResetToken,
    with_profile_preferences,
)
from cards_accounts.auth_utils import hash_password, verify_password
from cards_accounts.email_utils import (
    send_verification_email,
    send_password_reset_email,
    hash_token,
)
from cards_accounts.jwt_utils import get_current_user, require_jwt
from cards_accounts.time_utils import utcnow

auth_bp = Blueprint("auth", __name__)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,64}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 1024
MAX_EMAIL_LEN = 255
AUTH_LIMIT = "5 per minute"
EMAIL_LIMIT = "3 per minute;5 per hour"
_dummy_password_hash = None


def _json_body() -> dict | None:
    data = request.get_json(silent=True)
    if data is None:
        raw = request.get_data(cache=True)
        if not raw or not raw.strip():
            return {}
        return None
    return data if isinstance(data, dict) else None


def _string_field(data: dict, key: str) -> tuple[bool, str]:
    value = data.get(key)
    if value is None:
        return True, ""
    if not isinstance(value, str):
        return False, ""
    return True, value


def _validate_email(email: str) -> bool:
    if not isinstance(email, str):
        return False
    cleaned = email.strip()
    return bool(cleaned and len(cleaned) <= MAX_EMAIL_LEN and EMAIL_RE.match(cleaned))


def _validate_username(username: str) -> tuple[bool, str]:
    username = (username or "").strip()
    if not username:
        return False, "Username required"
    if not USERNAME_RE.match(username):
        return (
            False,
            "Username must be 3\u201364 characters, letters, numbers, and underscores only",
        )
    return True, ""


def _validate_password(password: str) -> tuple[bool, str]:
    if not password or len(password) < MIN_PASSWORD_LEN:
        return False, f"Password must be at least {MIN_PASSWORD_LEN} characters"
    return True, ""


@auth_bp.route("/register", methods=["POST"])
@limiter.limit("5 per minute;10 per hour")
def register():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_u, raw_username = _string_field(data, "username")
    ok_e, raw_email = _string_field(data, "email")
    ok_p, password = _string_field(data, "password")
    if not (ok_u and ok_e and ok_p):
        return jsonify({"error": "Username, email, and password must be strings"}), 400
    username = raw_username.strip()
    email = raw_email.strip().lower()

    ok, msg = _validate_username(username)
    if not ok:
        return jsonify({"error": msg}), 400
    if not _validate_email(email):
        return jsonify({"error": "Invalid email"}), 400
    ok, msg = _validate_password(password)
    if not ok or len(password) > MAX_PASSWORD_LEN:
        return jsonify({"error": msg or "Password is too long"}), 400

    if User.query.filter_by(username=username).first():
        return jsonify({"error": "Username already taken"}), 409
    if User.query.filter_by(email=email).first():
        return jsonify({"error": "Email already registered"}), 409

    user = User(
        username=username,
        email=email,
        password_hash=hash_password(password),
        email_verified=False,
    )
    verification_token = user.set_verification_token()
    try:
        db.session.add(user)
        db.session.flush()
        uid = user.id
        user_payload = user.to_dict(include_preferences=False)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Username or email already registered"}), 409

    send_verification_email(email, verification_token)

    return (
        jsonify(
            {
                "user": with_profile_preferences(user_payload, uid),
                "message": "Account created. Check your email to verify your account.",
            }
        ),
        201,
    )


@auth_bp.route("/login", methods=["POST"])
@limiter.limit(AUTH_LIMIT)
def login():
    global _dummy_password_hash
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_u, raw_username = _string_field(data, "username")
    ok_p, password = _string_field(data, "password")
    if not (ok_u and ok_p):
        return jsonify({"error": "Username and password must be strings"}), 400
    username = raw_username.strip()

    if not username or not password:
        return jsonify({"error": "Username or email and password required"}), 401
    if len(username) > MAX_EMAIL_LEN or len(password) > MAX_PASSWORD_LEN:
        return jsonify({"error": "Invalid username, email, or password"}), 401

    matched_email = None
    try:
        user = User.query.populate_existing().filter_by(username=username).first()
        if user is None and _validate_email(username):
            matched_email = username.lower()
            user = User.query.populate_existing().filter_by(email=matched_email).first()
        user_id = user.id if user else None
        verified_password_hash = user.password_hash if user else None
        # Release any read transaction before CPU-bound Argon2 verification.
        db.session.rollback()
    except Exception:
        db.session.rollback()
        return (
            jsonify({"error": "Unable to reach the server. Please try again later."}),
            503,
        )

    if _dummy_password_hash is None:
        _dummy_password_hash = hash_password(secrets.token_urlsafe(32))
    try:
        correct = verify_password(
            password, verified_password_hash or _dummy_password_hash
        )
    except Exception:
        correct = False
    if not user_id or not verified_password_hash or not correct:
        return jsonify({"error": "Invalid username, email, or password"}), 401

    try:
        user = (
            User.query.populate_existing()
            .filter_by(id=user_id)
            .with_for_update()
            .one_or_none()
        )
        if (
            user is None
            or (matched_email is not None and user.email != matched_email)
            or not secrets.compare_digest(
                (user.password_hash or "").encode("utf-8"),
                verified_password_hash.encode("utf-8"),
            )
        ):
            db.session.rollback()
            return jsonify({"error": "Invalid username, email, or password"}), 401

        if is_deleting(user.id):
            db.session.rollback()
            return (
                jsonify(
                    error="Account deletion is processing.", code="DELETION_PENDING"
                ),
                403,
            )

        if not user.email_verified:
            db.session.rollback()
            return (
                jsonify(
                    {
                        "error": "Please verify your email before signing in.",
                        "code": "EMAIL_NOT_VERIFIED",
                    }
                ),
                403,
            )

        uid = user.id
        auth_version = user.auth_version
        account_username = user.username
        account_email = user.email
        user_payload = user.to_dict(include_preferences=False)
        db.session.rollback()
    except (IntegrityError, NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        return jsonify({"error": "Invalid username, email, or password"}), 401

    secret = current_app.config.get("JWT_SECRET")
    payload = {
        "sub": str(uid),
        "av": auth_version,
        "username": account_username,
        "email": account_email,
        "exp": utcnow() + timedelta(days=7),
    }
    token = jwt.encode(payload, secret, algorithm="HS256") if secret else None

    return (
        jsonify(
            {
                "user": with_profile_preferences(user_payload, uid),
                "token": token,
            }
        ),
        200,
    )


@auth_bp.route("/verify-email", methods=["POST"])
@limiter.limit(AUTH_LIMIT)
def verify_email():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_t, raw_token = _string_field(data, "token")
    if not ok_t:
        return jsonify({"error": "Token must be a string"}), 400
    token = raw_token.strip()
    if not token:
        return jsonify({"error": "Token required"}), 400
    if len(token) > 256:
        return jsonify({"error": "Invalid or expired link"}), 400

    user = (
        User.query.populate_existing()
        .filter(User.verification_token.in_([hash_token(token), token]))
        .with_for_update(of=User)
        .first()
    )
    if not user or is_deleting(user.id):
        db.session.rollback()
        return jsonify({"error": "Invalid or expired link"}), 400
    if (
        user.verification_expires is None
        or user.verification_expires <= utcnow()
    ):
        db.session.rollback()
        return jsonify({"error": "Verification link expired"}), 400

    user.email_verified = True
    user.verification_token = None
    user.verification_expires = None
    uid = user.id
    try:
        user_payload = user.to_dict(include_preferences=False)
        db.session.commit()
    except (NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        return jsonify({"error": "Invalid or expired link"}), 400
    return (
        jsonify(
            {
                "message": "Email verified",
                "user": with_profile_preferences(user_payload, uid),
            }
        ),
        200,
    )


@auth_bp.route("/forgot-password", methods=["POST"])
@limiter.limit(EMAIL_LIMIT)
def forgot_password():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_e, raw_email = _string_field(data, "email")
    if not ok_e:
        return jsonify({"error": "Valid email required"}), 400
    email = raw_email.strip().lower()
    if not _validate_email(email):
        return jsonify({"error": "Valid email required"}), 400

    raw_token = None
    target_email = None
    try:
        user = (
            User.query.populate_existing()
            .filter_by(email=email)
            .with_for_update()
            .one_or_none()
        )
        if user is None or user.email != email or is_deleting(user.id):
            db.session.rollback()
        else:
            raw_token = secrets.token_urlsafe(32)
            target_email = user.email
            token_hash = hash_token(raw_token)
            reset = PasswordResetToken(
                user_id=user.id,
                token_hash=token_hash,
                expires_at=utcnow() + timedelta(hours=1),
            )
            db.session.add(reset)
            db.session.commit()
    except (IntegrityError, NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        raw_token = None
        target_email = None

    if raw_token and target_email:
        send_password_reset_email(target_email, raw_token)

    return (
        jsonify({"message": "If that email is registered, we sent a reset link."}),
        200,
    )


@auth_bp.route("/reset-password", methods=["POST"])
@limiter.limit(AUTH_LIMIT)
def reset_password():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_t, raw_token = _string_field(data, "token")
    ok_p, new_password = _string_field(data, "password")
    if not (ok_t and ok_p):
        return jsonify({"error": "Token and password must be strings"}), 400
    token = raw_token.strip()

    if not token:
        return jsonify({"error": "Token required"}), 400
    if len(token) > 256:
        return jsonify({"error": "Invalid or expired reset link"}), 400
    ok, msg = _validate_password(new_password)
    if not ok or len(new_password) > MAX_PASSWORD_LEN:
        return jsonify({"error": msg or "Password is too long"}), 400

    from cards_accounts.account_security import reset_password_with_token

    if not reset_password_with_token(token, new_password):
        return jsonify({"error": "Invalid or expired reset link"}), 400
    return jsonify({"message": "Password updated"}), 200


@auth_bp.route("/resend-verification", methods=["POST"])
@limiter.limit(EMAIL_LIMIT)
def resend_verification():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_e, raw_email = _string_field(data, "email")
    if not ok_e:
        return jsonify({"error": "Valid email required"}), 400
    email = raw_email.strip().lower()
    if not _validate_email(email):
        return jsonify({"error": "Valid email required"}), 400

    verification_token = None
    target_email = None
    try:
        user = (
            User.query.populate_existing()
            .filter_by(email=email)
            .with_for_update()
            .one_or_none()
        )
        if (
            user is None
            or user.email != email
            or user.email_verified
            or is_deleting(user.id)
        ):
            db.session.rollback()
        else:
            target_email = user.email
            verification_token = user.set_verification_token()
            db.session.commit()
    except (IntegrityError, NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        verification_token = None
        target_email = None

    if verification_token and target_email:
        send_verification_email(target_email, verification_token)

    return (
        jsonify(
            {
                "message": "If that email is registered and unverified, we sent a new verification link."
            }
        ),
        200,
    )


VALID_PROFILE_ICONS = {
    "user",
    # Animals
    "alicorn",
    "badger-honey",
    "bee",
    "bird",
    "bugs",
    "butterfly",
    "cat",
    "crab",
    "crow",
    "deer",
    "dinosaur",
    "dog",
    "dolphin",
    "dove",
    "dragon",
    "duck",
    "elephant",
    "feather",
    "fish",
    "frog",
    "hippo",
    "horse",
    "kiwi-bird",
    "lobster",
    "monkey",
    "narwhal",
    "otter",
    "owl",
    "paw-simple",
    "pig",
    "rabbit",
    "ram",
    "seal",
    "sheep",
    "shrimp",
    "snake",
    "spider",
    "squirrel",
    "turtle",
    "unicorn",
    "whale",
    "worm",
    # Card Game
    "cards",
    "club",
    "diamond",
    "spade",
    "heart",
    "dice",
    "crown",
    "chess-queen",
    "chess-rook",
    "chess-bishop",
    # Space & Weather
    "moon",
    "moon-stars",
    "sun-bright",
    "star",
    "meteor",
    "cloud-bolt",
    "snowflake",
    "rainbow",
    "rocket",
    "comet",
    # Nature
    "leaf",
    "seedling",
    "tree",
    "clover",
    "flower-tulip",
    "mountain-sun",
    "cactus",
    "mushroom",
    "tree-palm",
    "flower-daffodil",
    # Food & Drink
    "mug-hot",
    "pizza-slice",
    "cookie",
    "ice-cream",
    "lemon",
    "apple-whole",
    "pepper-hot",
    "martini-glass-citrus",
    "wine-glass",
    "ramen",
    "burger",
    "cheese",
    "cherries",
    "croissant",
    "cupcake",
    "egg",
    "grapes",
    "hotdog",
    "popcorn",
    "taco",
    "avocado",
    "bacon",
    "bagel",
    "baguette",
    "banana",
    "beer",
    "bread",
    "broccoli",
    "carrot",
    "chocolate",
    "coffee",
    "donut",
    "eggplant",
    "honey",
    "olive",
    "onion",
    "pancakes",
    "peanut",
    "pie",
    "potato",
    # Music & Art
    "music",
    "guitar",
    "drum",
    "palette",
    "paintbrush-fine",
    "headphones",
    "microphone-stand",
    "record-vinyl",
    "radio",
    "piano",
    # Fun Objects
    "hat-wizard",
    "wand-magic-sparkles",
    "gem",
    "fire",
    "bolt",
    "shield",
    "skull-crossbones",
    "binoculars",
    "compass",
    "anchor",
    "bomb",
    "swords",
    "axe-battle",
    "key",
    "dagger",
    "hourglass",
    "scroll",
    "ring",
    "flask",
    "telescope",
    # Cute
    "face-smile",
    "face-sunglasses",
    "face-cowboy-hat",
    "face-party",
    "cake-candles",
    "gift",
    "balloon",
    "sparkles",
    "face-laugh-beam",
    "treasure-chest",
    # Sports
    "futbol",
    "basketball",
    "bicycle",
    "person-skiing",
    "volleyball",
    "baseball-bat-ball",
    "tennis-ball",
    "table-tennis-paddle-ball",
    "person-swimming",
    "person-running",
    # Coding
    "code",
    "terminal",
    "laptop-code",
    "bug",
    "microchip",
    "binary",
    "database",
    "keyboard",
    "server",
    "brackets-curly",
    # Gaming
    "gamepad",
    "gamepad-modern",
    "chess-pawn",
    "chess-knight",
    "dice-d20",
    "sword-laser",
    "ufo",
    "joystick",
    "puzzle-piece",
    "bowling-ball",
    # Holiday
    "ghost",
    "jack-o-lantern",
    "candy-cane",
    "snowman",
    "gifts",
    "hat-santa",
    "cauldron",
    "bat",
    "gingerbread-man",
    "stocking",
    # Symbols
    "yin-yang",
    "peace",
    "infinity",
    "eye",
    "hand-spock",
    "alien-8bit",
    "user-astronaut",
    "user-ninja",
    "atom",
    "om",
}


def _current_auth_credential(user_id):
    auth_method = getattr(g, "current_auth_method", None)
    if auth_method == "cookie":
        current = request.environ.get("cards.session")
        session_token_hash = None
        if current is not None:
            identity = inspect(current).identity
            session_token_hash = identity[0] if identity else None
        if not session_token_hash:
            request.environ["cards.session"] = None
            return None
        return ("cookie", session_token_hash)
    if auth_method == "jwt":
        secret = current_app.config.get("JWT_SECRET")
        auth = request.headers.get("Authorization", "")
        if not secret or not auth.startswith("Bearer "):
            return None
        try:
            payload = jwt.decode(auth[7:].strip(), secret, algorithms=["HS256"])
            jwt_user_id = int(payload.get("sub"))
            jwt_av = payload.get("av", 0)
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
            return None
        if jwt_user_id != user_id or type(jwt_av) is not int:
            return None
        return ("jwt", jwt_av)
    return None


@auth_bp.route("/profile", methods=["PATCH"])
@require_jwt
@limiter.limit("30 per minute")
def update_profile():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400

    has_icon = "profile_icon" in data
    icon = None
    if has_icon:
        ok_i, raw_icon = _string_field(data, "profile_icon")
        if not ok_i:
            return jsonify({"error": "Invalid profile icon"}), 400
        icon = raw_icon.strip()
        if icon not in VALID_PROFILE_ICONS:
            return jsonify({"error": f"Invalid profile icon: {icon}"}), 400

    has_email = "email" in data
    new_email = None
    if has_email:
        ok_e, raw_email = _string_field(data, "email")
        if not ok_e:
            return jsonify({"error": "Invalid email"}), 400
        new_email = raw_email.strip().lower()
        if not _validate_email(new_email):
            return jsonify({"error": "Invalid email"}), 400

    user_id = g.current_user.id
    credential = _current_auth_credential(user_id)
    if credential is None:
        return jsonify({"error": "Authentication required"}), 401
    auth_method, auth_value = credential
    session_token_hash = auth_value if auth_method == "cookie" else None
    jwt_av = auth_value if auth_method == "jwt" else None

    changed = False
    email_changed = False
    verification_token = None
    target_email = None
    try:
        user = (
            User.query.populate_existing()
            .filter_by(id=user_id)
            .with_for_update()
            .one_or_none()
        )
        if user is None or is_deleting(user_id) or not user.email_verified:
            db.session.rollback()
            request.environ["cards.session"] = None
            return jsonify({"error": "Authentication required"}), 401
        if auth_method == "cookie":
            if not is_active_session_for_user(session_token_hash, user):
                db.session.rollback()
                request.environ["cards.session"] = None
                return jsonify({"error": "Authentication required"}), 401
        elif jwt_av != user.auth_version:
            db.session.rollback()
            return jsonify({"error": "Authentication required"}), 401

        if has_icon:
            user.profile_icon = icon
            changed = True

        if has_email and new_email != user.email:
            existing = User.query.filter_by(email=new_email).first()
            if existing and existing.id != user.id:
                db.session.rollback()
                return jsonify({"error": "Email already registered"}), 409
            from cards_accounts.account_security import change_email

            verification_token = change_email(user, new_email)
            email_changed = True
            target_email = new_email
            changed = True

        if not changed:
            db.session.rollback()
            return jsonify({"error": "No changes provided"}), 400

        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "Email already registered"}), 409
    except (NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        request.environ["cards.session"] = None
        return jsonify({"error": "Authentication required"}), 401

    if email_changed:
        send_verification_email(target_email, verification_token)

    try:
        user_payload = user.to_dict()
    except (NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        request.environ["cards.session"] = None
        return jsonify({"error": "Authentication required"}), 401

    return jsonify({"user": user_payload}), 200


@auth_bp.route("/me", methods=["GET"])
@require_jwt
def me():
    try:
        user = (
            User.query.populate_existing()
            .filter_by(id=g.current_user.id)
            .one_or_none()
        )
        if not user or is_deleting(user.id) or not user.email_verified:
            return jsonify({"error": "Authentication required"}), 401
        uid = user.id
        user_payload = user.to_dict(include_preferences=False)
    except (NoResultFound, StaleDataError, ObjectDeletedError):
        db.session.rollback()
        return jsonify({"error": "Authentication required"}), 401
    return jsonify({"user": with_profile_preferences(user_payload, uid)}), 200


@auth_bp.route("/account", methods=["DELETE"])
@require_jwt
@limiter.limit("3 per minute")
def delete_account():
    data = _json_body()
    if data is None:
        return jsonify({"error": "Invalid JSON object"}), 400
    ok_p, password = _string_field(data, "password")
    if not ok_p or len(password) > MAX_PASSWORD_LEN:
        return jsonify({"error": "Password required"}), 400
    credential = _current_auth_credential(g.current_user.id)
    if credential is None:
        return jsonify({"error": "Authentication required"}), 401
    auth_method, auth_value = credential
    return delete_user_account(
        g.current_user,
        password,
        session_token_hash=auth_value if auth_method == "cookie" else None,
        jwt_auth_version=auth_value if auth_method == "jwt" else None,
    )


def delete_user_account(
    user,
    password,
    *,
    session_token_hash=None,
    jwt_auth_version=None,
):
    if not user:
        return jsonify({"error": "Authentication required"}), 401
    from cards_accounts.deletions import delete_account

    result = delete_account(
        user.id,
        password,
        session_token_hash=session_token_hash,
        jwt_auth_version=jwt_auth_version,
    )
    if result.status_code == 401 and result.message == "Authentication required":
        request.environ["cards.session"] = None
    key = "message" if result.deleted or result.status_code == 202 else "error"
    return jsonify({key: result.message}), result.status_code
