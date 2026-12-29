"""Best-effort in-memory rate limits of the authentication routes (per process, per client IP).

Demo login caps refresh-token churn from abuse, the auth buckets slow password guessing, the connect-request
buckets keep the public form from flooding the inbox it mails.
No dependency, no shared state.
"""

from __future__ import annotations

import logging
import time

from fastapi import HTTPException, Request

from auth_service import normalize_email
from auth_sessions import client_ip
from config import (
    AUTH_RATE_LIMIT_IP_MAX_REQUESTS,
    AUTH_RATE_LIMIT_MAX_REQUESTS,
    AUTH_RATE_LIMIT_WINDOW_SECONDS,
)

logger = logging.getLogger('yclients.auth')

AUTH_RATE_LIMIT_ROUTES = {
    'login': '/auth/login',
    'register': '/auth/register',
    'forgot_password': '/auth/forgot-password',
    'reset_password': '/auth/reset-password',
    'change_password': '/auth/change-password',
}

_DEMO_LOGIN_WINDOW_SECONDS = 60.0
_DEMO_LOGIN_MAX_PER_WINDOW = 10
# The form of the selling page mails the platform admins: a person sends one request, so a few per address an hour
# is plenty, and the ceiling for every caller together bounds a flood from many addresses. The price of the ceiling:
# whoever fills it keeps the form shut for real visitors until the hour passes; the inbox gets the ceiling at most.
_CONNECT_REQUEST_WINDOW_SECONDS = 3600.0
_CONNECT_REQUEST_MAX_PER_IP = 3
_CONNECT_REQUEST_MAX_TOTAL = 30
_EVERY_CALLER = '*'  # not an address: the bucket all callers share
_RATE_LIMIT_SWEEP_INTERVAL_SECONDS = 60.0
_demo_login_hits: dict[str, list[float]] = {}
_connect_request_hits: dict[str, list[float]] = {}
_auth_rate_limit_hits: dict[tuple[str, str, str, str], list[float]] = {}
_last_rate_limit_sweep = 0.0


def _sweep_idle_rate_limit_keys(now: float) -> None:
    """Drop keys whose every hit left the window; touched keys are pruned on access instead."""
    global _last_rate_limit_sweep
    if now - _last_rate_limit_sweep < _RATE_LIMIT_SWEEP_INTERVAL_SECONDS:
        return
    _last_rate_limit_sweep = now
    for hits, window_seconds in (
        (_auth_rate_limit_hits, float(AUTH_RATE_LIMIT_WINDOW_SECONDS)),
        (_demo_login_hits, _DEMO_LOGIN_WINDOW_SECONDS),
        (_connect_request_hits, _CONNECT_REQUEST_WINDOW_SECONDS),
    ):
        for key in [key for key, stamps in hits.items() if not stamps or now - stamps[-1] >= window_seconds]:
            del hits[key]


def _auth_rate_limit_client_ip(request: Request) -> str:
    return client_ip(request) or 'unknown'


def _check_rate_limit_bucket(
    key: tuple[str, str, str, str],
    max_requests: int,
    window_seconds: float,
    now: float,
) -> None:
    if max_requests <= 0:
        return
    recent = [ts for ts in _auth_rate_limit_hits.get(key, ()) if now - ts < window_seconds]
    if len(recent) >= max_requests:
        _auth_rate_limit_hits[key] = recent
        retry_after = max(1, int(window_seconds - (now - recent[0])))
        logger.warning('auth rate limit hit route=%s bucket=%s', key[1], key[0])
        raise HTTPException(
            status_code=429,
            detail='Too many authentication attempts, try again shortly',
            headers={'Retry-After': str(retry_after)},
        )
    recent.append(now)
    _auth_rate_limit_hits[key] = recent


def enforce_auth_rate_limit(request: Request, route: str, email: str | None = None) -> None:
    max_email_requests = int(AUTH_RATE_LIMIT_MAX_REQUESTS)
    max_ip_requests = int(AUTH_RATE_LIMIT_IP_MAX_REQUESTS)
    window_seconds = float(AUTH_RATE_LIMIT_WINDOW_SECONDS)
    if (max_email_requests <= 0 and max_ip_requests <= 0) or window_seconds <= 0:
        return

    now = time.monotonic()
    _sweep_idle_rate_limit_keys(now)
    ip = _auth_rate_limit_client_ip(request)
    _check_rate_limit_bucket(('ip', route, ip, ''), max_ip_requests, window_seconds, now)
    if email:
        _check_rate_limit_bucket(
            ('email_ip', route, ip, normalize_email(email)),
            max_email_requests,
            window_seconds,
            now,
        )


def demo_login_allowed(ip: str | None) -> bool:
    now = time.monotonic()
    _sweep_idle_rate_limit_keys(now)
    key = ip or 'unknown'
    recent = [ts for ts in _demo_login_hits.get(key, ()) if now - ts < _DEMO_LOGIN_WINDOW_SECONDS]
    if len(recent) >= _DEMO_LOGIN_MAX_PER_WINDOW:
        _demo_login_hits[key] = recent
        logger.warning('auth rate limit hit route=demo-login bucket=ip')
        return False
    recent.append(now)
    _demo_login_hits[key] = recent
    return True


def connect_request_allowed(ip: str | None) -> bool:
    """Count the request against its address and against everybody, only when both still have room.

    A refused request counts nowhere: a visitor turned away by the shared ceiling keeps their own share for later.
    """
    now = time.monotonic()
    _sweep_idle_rate_limit_keys(now)
    buckets = (
        ('ip', ip or 'unknown', _CONNECT_REQUEST_MAX_PER_IP),
        ('total', _EVERY_CALLER, _CONNECT_REQUEST_MAX_TOTAL),
    )
    recent = {
        key: [ts for ts in _connect_request_hits.get(key, ()) if now - ts < _CONNECT_REQUEST_WINDOW_SECONDS]
        for _, key, _ in buckets
    }
    for bucket, key, max_per_window in buckets:
        if len(recent[key]) >= max_per_window:
            logger.warning('auth rate limit hit route=connect-request bucket=%s', bucket)
            return False
    for key, stamps in recent.items():
        stamps.append(now)
        _connect_request_hits[key] = stamps
    return True
