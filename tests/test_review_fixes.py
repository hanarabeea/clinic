"""Fixes from the system review after phase 33 (2026-12-02)."""

import httpx
import pytest
from django.core.cache import cache

from apps.messaging import whatsapp
from apps.prescriptions import speech


def _refusing(calls):
    def handler(request):
        calls.append(request.url.path)
        raise httpx.ConnectError("refused", request=request)

    return httpx.MockTransport(handler)


@pytest.mark.django_db
def test_a_gateway_that_is_off_is_asked_once_by_the_home_page(settings, make_org):
    org = make_org()
    calls = []
    settings.WA_GATEWAY_KEY = "k"
    settings.WA_GATEWAY_TRANSPORT = _refusing(calls)
    cache.delete(f"wa:offline:{org.pk}")
    assert whatsapp.status(org, cached=True)["state"] == "offline"
    assert whatsapp.status(org, cached=True)["state"] == "offline"
    assert len(calls) == 1  # the second page load did not wait for the gateway again
    whatsapp.status(org)  # the WhatsApp screen always asks (QR code, connecting)
    assert len(calls) == 2
    cache.delete(f"wa:offline:{org.pk}")


def test_connect_timeouts_are_short_for_the_local_services(settings):
    settings.WA_GATEWAY_TRANSPORT = None
    with whatsapp._client(timeout=90.0) as c:
        assert c.timeout.connect == whatsapp.CONNECT_TIMEOUT and c.timeout.read == 90.0
    settings.SPEECH_TRANSPORT = None
    with speech._client(timeout=3.0) as c:
        assert c.timeout.connect == speech.CONNECT_TIMEOUT


def test_a_speech_service_that_is_not_running_is_remembered_for_a_minute(settings, monkeypatch):
    calls = []
    settings.SPEECH_TRANSPORT = _refusing(calls)
    monkeypatch.setattr(speech, "_key", lambda: "k")
    stored = {}
    monkeypatch.setattr(speech.cache, "get", lambda key: None)
    monkeypatch.setattr(speech.cache, "set", lambda key, value, seconds: stored.update({key: seconds}))
    assert speech.status()["ready"] is False
    assert stored["speech:status"] == speech.STATUS_OFF_CACHE_SECONDS
