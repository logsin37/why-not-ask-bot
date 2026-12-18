from base64 import b64decode
from hmac import compare_digest


BASIC_CHALLENGE = 'Basic realm="Why Not Ask Bot", charset="UTF-8"'


def matches_basic(header: str, expected: bytes) -> bool:
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        supplied = b64decode(value.lstrip(" "), validate=True)
    except ValueError:
        return False
    return compare_digest(supplied, expected)
