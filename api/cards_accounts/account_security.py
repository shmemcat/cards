"""Credential changes shared by old Hearts clients and the Cards account API."""

import secrets
from datetime import timedelta

from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

from cards_accounts.extensions import db
from cards_accounts.models import PasswordResetToken, User
from cards_accounts.auth_utils import hash_password
from cards_accounts.email_utils import hash_token
from cards_accounts.time_utils import utcnow


def change_email(user, email, keep_session=None):
    from cards_accounts.account_sessions import AccountSession

    token = secrets.token_urlsafe(32)
    user.email = email
    user.email_verified = False
    user.verification_token = hash_token(token)
    user.verification_expires = utcnow() + timedelta(hours=24)
    user.auth_version += 1
    sessions = AccountSession.query.filter_by(user_id=user.id)
    if keep_session:
        sessions = sessions.filter(AccountSession.token_hash != keep_session)
    sessions.delete(synchronize_session=False)
    # Links delivered to the old email address must no longer reset the account.
    PasswordResetToken.query.filter_by(user_id=user.id).delete(
        synchronize_session=False
    )
    return token


def reset_password_with_token(token, password):
    from cards_accounts.account_sessions import AccountSession

    hashed = hash_token(token)
    reset = PasswordResetToken.query.filter_by(token_hash=hashed).first()
    if not reset or reset.expires_at <= utcnow():
        return False
    # Lock the user before rechecking the token: two valid links for one user
    # must not both succeed, including when consumed through different APIs.
    user = (
        User.query.populate_existing()
        .filter_by(id=reset.user_id)
        .with_for_update(of=User)
        .first()
    )
    from cards_accounts.deletions import is_deleting

    if not user or is_deleting(user.id):
        db.session.rollback()
        return False
    reset = (
        PasswordResetToken.query.populate_existing()
        .filter_by(token_hash=hashed)
        .with_for_update()
        .first()
    )
    if not reset or reset.expires_at <= utcnow():
        db.session.rollback()
        return False
    user.password_hash = hash_password(password)
    user.auth_version += 1
    PasswordResetToken.query.filter_by(user_id=user.id).delete(
        synchronize_session=False
    )
    AccountSession.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    try:
        db.session.commit()
    except (StaleDataError, ObjectDeletedError):
        db.session.rollback()
        return False
    return True
