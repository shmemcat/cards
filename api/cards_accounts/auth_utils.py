from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()


def hash_password(plain: str) -> str:
    return _hasher.hash(plain)


def verify_password(plain: str, password_hash: str) -> bool:
    if not isinstance(plain, str) or not isinstance(password_hash, str):
        return False
    try:
        _hasher.verify(password_hash, plain)
        return True
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False
