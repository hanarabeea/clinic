"""Two-step sign-in (docs/plan/15-enhancements.md §5.1): after the password, a 6-digit code from an authenticator app
(Google / Microsoft Authenticator...), TOTP per RFC 6238 (HMAC-SHA1, 30 s, 6 digits), written here so no new library
is needed. One step either side is accepted for a phone clock that is a little off, and a code is never accepted twice.

Who must use it: anyone on a clinic role with `require_two_factor`; anyone else may turn it on for themselves. A person
signed in with the password but not yet with the code is held on the code page by `TwoFactorMiddleware` (session flag
`SESSION_KEY`). Lost phone: one of the 8 recovery codes (each works once), or someone with user.manage switches it off.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.core.crypto import decrypt_json, encrypt_json

from .models import TwoFactor

SESSION_KEY = "two_factor_ok"
STEP = 30
DIGITS = 6
WINDOW = 1
RECOVERY_CODES = 8
MAX_TRIES = 5  # wrong codes in TRY_MINUTES before the session is signed out
TRY_MINUTES = 15


# --- the algorithm (RFC 4226 / 6238) ---------------------------------------------------------------------------


def new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _key(secret_b32: str) -> bytes:
    padded = secret_b32.upper() + "=" * (-len(secret_b32) % 8)
    return base64.b32decode(padded)


def hotp(key: bytes, counter: int, digits: int = DIGITS) -> str:
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    code = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code % 10**digits).zfill(digits)


def totp(secret_b32: str, at: float | None = None, digits: int = DIGITS) -> str:
    step = int((at if at is not None else time.time()) // STEP)
    return hotp(_key(secret_b32), step, digits)


def matching_step(secret_b32: str, code: str, at: float | None = None) -> int | None:
    """The time step the code belongs to (now, or one step either side), or None."""
    now = int((at if at is not None else time.time()) // STEP)
    key = _key(secret_b32)
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(hotp(key, step), code):
            return step
    return None


def setup_uri(secret_b32: str, account: str, issuer: str) -> str:
    return (
        f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret_b32}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DIGITS}&period={STEP}"
    )


def grouped(secret_b32: str) -> str:
    """ "ABCD EFGH ..." for typing by hand into the app."""
    return " ".join(secret_b32[i : i + 4] for i in range(0, len(secret_b32), 4))


# --- per user ---------------------------------------------------------------------------------------------------


def _clean(code: str) -> str:
    return "".join(ch for ch in (code or "").translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")) if ch.isalnum())


def _hash(code: str) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), code.upper().encode(), hashlib.sha256).hexdigest()


def secret_of(tf: TwoFactor) -> str:
    return decrypt_json(tf.secret).get("secret", "")


def state(user) -> TwoFactor | None:
    return TwoFactor.objects.filter(user=user).first()


def is_on(user) -> bool:
    tf = state(user)
    return bool(tf and tf.is_on)


def required(membership) -> bool:
    role = getattr(membership, "clinic_role", None) if membership else None
    return bool(role and role.require_two_factor)


def begin(user) -> TwoFactor:
    """A fresh secret waiting for its first code (any earlier unconfirmed one is replaced)."""
    tf = state(user)
    if tf and tf.is_on:
        return tf
    if tf is None:
        tf = TwoFactor(user=user)
    tf.secret = encrypt_json({"secret": new_secret()})
    tf.confirmed_at, tf.last_step, tf.recovery_hashes = None, 0, []
    tf.save()
    return tf


def _new_recovery_codes(tf) -> list[str]:
    codes = [secrets.token_hex(5).upper() for _ in range(RECOVERY_CODES)]
    tf.recovery_hashes = [_hash(c) for c in codes]
    return codes


@transaction.atomic
def confirm(user, code: str, at=None) -> list[str] | None:
    """The first code proves the app is set up: two-step sign-in is on. Returns the recovery codes (shown once), or None
    when the code is wrong."""
    tf = TwoFactor.objects.select_for_update().filter(user=user).first()
    if tf is None or tf.is_on:
        return None
    step = matching_step(secret_of(tf), _clean(code), at)
    if step is None:
        return None
    codes = _new_recovery_codes(tf)
    tf.confirmed_at, tf.last_step = timezone.now(), step
    tf.save(update_fields=["confirmed_at", "last_step", "recovery_hashes"])
    return codes


@transaction.atomic
def check(user, code: str, at=None) -> str:
    """ "code" / "recovery" when accepted, "" otherwise. A code already used is refused; a recovery code works once."""
    tf = TwoFactor.objects.select_for_update().filter(user=user).first()
    if tf is None or not tf.is_on:
        return ""
    clean = _clean(code)
    if len(clean) == DIGITS and clean.isdigit():
        step = matching_step(secret_of(tf), clean, at)
        if step is not None and step > tf.last_step:
            tf.last_step = step
            tf.save(update_fields=["last_step"])
            return "code"
        return ""
    hashed = _hash(clean)
    if hashed in tf.recovery_hashes:
        tf.recovery_hashes = [h for h in tf.recovery_hashes if h != hashed]
        tf.save(update_fields=["recovery_hashes"])
        return "recovery"
    return ""


def turn_off(user) -> bool:
    return TwoFactor.objects.filter(user=user).delete()[0] > 0


def new_recovery_codes(user) -> list[str]:
    tf = TwoFactor.objects.get(user=user)
    codes = _new_recovery_codes(tf)
    tf.save(update_fields=["recovery_hashes"])
    return codes


# --- wrong tries ------------------------------------------------------------------------------------------------


def _tries_key(user) -> str:
    return f"2fa-tries:{user.pk}"


def count_wrong(user) -> int:
    key = _tries_key(user)
    cache.add(key, 0, timeout=TRY_MINUTES * 60)
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=TRY_MINUTES * 60)
        return 1


def clear_wrong(user):
    cache.delete(_tries_key(user))


# --- holding a half-signed-in session on the code page ------------------------------------------------------------

STATE_KEY = "two_factor_state"  # "on" / "off", read at sign-in so a page load costs no query
EXEMPT = ("/accounts/two-factor/", "/accounts/logout/", "/static/", "/healthz/")


def remember_state(request, user):
    request.session[STATE_KEY] = "on" if is_on(user) else "off"
    request.session.pop(SESSION_KEY, None)


def _on_login(sender, request, user, **kwargs):
    if request is not None and hasattr(request, "session"):
        remember_state(request, user)


def connect():
    from django.contrib.auth.signals import user_logged_in

    user_logged_in.connect(_on_login, dispatch_uid="two-factor-state")


class TwoFactorMiddleware:
    """After CurrentOrganizationMiddleware: a signed-in person who has two-step sign-in on and hasn't given the code
    this session, or whose role requires it and hasn't set it up, can only reach the two-step pages and sign out."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        redirect_to = self._hold(request)
        if redirect_to:
            from django.http import HttpResponse, HttpResponseRedirect
            from django.urls import reverse

            url = reverse(redirect_to) + f"?next={quote(request.get_full_path())}"
            if request.headers.get("HX-Request"):
                resp = HttpResponse(status=204)
                resp["HX-Redirect"] = url
                return resp
            return HttpResponseRedirect(url)
        return self.get_response(request)

    def _hold(self, request) -> str:
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated or request.session.get(SESSION_KEY):
            return ""
        if request.path.startswith(EXEMPT):
            return ""
        current = request.session.get(STATE_KEY)
        if current is None:  # a session from before this feature
            remember_state(request, user)
            current = request.session[STATE_KEY]
        if current == "on":
            return "accounts:two_factor_verify"
        if required(getattr(request, "membership", None)):
            return "accounts:two_factor"
        return ""
