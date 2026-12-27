"""The account service is the only owner of credential validation."""

import jwt
from flask import current_app, request

from cards_accounts import account_sessions
from cards_accounts.account_contracts import AccountIdentity, AccountSession
from cards_accounts.extensions import db
from cards_accounts.models import CardBackOption, User
from cards_accounts.card_backs import DEFAULT_CARD_BACKS
from cards_accounts.schema import has_optional_table
from sqlalchemy import select
from sqlalchemy.orm.exc import ObjectDeletedError


def identity(user, card_backs=None, *, deleting=None):
    if user is None:
        return None
    if deleting is None:
        from cards_accounts.deletions import is_deleting

        deleting = is_deleting(user.id)
    if deleting:
        return None
    if card_backs is None:
        card_backs = {}
        if has_optional_table("account_card_backs"):
            card_backs = dict(
                db.session.execute(
                    select(CardBackOption.game, CardBackOption.design).where(
                        CardBackOption.user_id == user.id
                    )
                ).all()
            )
    choices = DEFAULT_CARD_BACKS | card_backs
    return AccountIdentity(
        user.id, user.username, user.profile_icon, user.email_verified,
        choices["golf"], choices["handandfoot"], choices["blackjack"],
    )


class LocalAccounts:
    def session(self):
        row = account_sessions.current_session()
        if not row:
            return None
        try:
            csrf_token = row.csrf_token
        except ObjectDeletedError:
            db.session.rollback()
            request.environ["cards.session"] = None
            return None
        return AccountSession(csrf_token)

    def cookie_user(self):
        user = account_sessions.session_user()
        return identity(user, deleting=False) if user is not None else None

    def legacy_user(self, token):
        secret = current_app.config.get("JWT_SECRET")
        if not secret:
            return None
        try:
            payload = jwt.decode(token, secret, algorithms=["HS256"])
            av = payload.get("av", 0)
            if type(av) is not int:
                return None
            user = (
                User.query.populate_existing()
                .filter_by(id=int(payload.get("sub")))
                .one_or_none()
            )
            return (
                identity(user)
                if user and user.email_verified and av == user.auth_version
                else None
            )
        except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
            return None

    def public_profiles(self, ids):
        ids = set(ids)
        if not ids:
            return {}
        from cards_accounts.deletions import deleting_user_ids

        active_ids = ids - deleting_user_ids(ids)
        if not active_ids:
            return {}
        card_backs = {}
        if has_optional_table("account_card_backs"):
            for uid, game, design in db.session.execute(
                select(CardBackOption.user_id, CardBackOption.game, CardBackOption.design).where(
                    CardBackOption.user_id.in_(active_ids)
                )
            ).all():
                card_backs.setdefault(uid, {})[game] = design
        return {
            row.id: identity(row, card_backs.get(row.id, {}), deleting=False)
            for row in User.query.filter(User.id.in_(active_ids))
        }

    def valid_origin(self):
        return account_sessions.valid_origin()

    def valid_csrf(self):
        return account_sessions.valid_csrf(account_sessions.current_session())

    def refresh(self):
        request.environ.pop("cards.session", None)
        request.environ.pop("cards.session_raw", None)
        request.environ.pop("cards.session_source", None)
        request.environ.pop("cards.session_superseded", None)

    def delete_account(self, user_id, password):
        from cards_accounts.deletions import delete_account

        return delete_account(user_id, password)
