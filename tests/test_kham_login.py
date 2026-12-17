"""寬宏帳密存取 + 自動登入的重試判斷（不連網）。"""
import asyncio
import sys

import pytest

from kham_api import browser_session, credentials


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI 只有 Windows")
def test_credentials_roundtrip_is_encrypted(tmp_path):
    d = str(tmp_path / "p")
    assert credentials.load(d) is None
    credentials.save(d, "A123456789", "pässw0rd!")
    assert credentials.load(d) == ("A123456789", "pässw0rd!")
    raw = (tmp_path / "p" / credentials.FILENAME).read_bytes()
    assert b"A123456789" not in raw


def _run(monkeypatch, outcomes):
    calls = []

    async def fake_attempt(tab, account, password, dialogs):
        calls.append(1)
        return outcomes[len(calls) - 1]

    class _Tab:
        handlers = {}

        def add_handler(self, event, fn):
            self.handlers.setdefault(event, []).append(fn)

    monkeypatch.setattr(browser_session, "_login_attempt", fake_attempt)
    tab = _Tab()
    ok = asyncio.run(browser_session.auto_login(tab, "a", "b"))
    assert not any(tab.handlers.values())   # 對話框攔截一定要拆掉
    return ok, len(calls)


def test_retries_only_on_captcha_error(monkeypatch):
    assert _run(monkeypatch, [(False, "驗證碼錯誤"), (True, "")]) == (True, 2)


def test_wrong_password_is_not_retried(monkeypatch):
    assert _run(monkeypatch, [(False, "密碼錯誤")]) == (False, 1)


def test_unknown_failure_is_not_retried(monkeypatch):
    assert _run(monkeypatch, [(False, "")]) == (False, 1)


def test_relogin_cooldown_and_giveup(monkeypatch):
    import asyncio
    from kham_api import __main__ as km

    calls = []

    async def fake_relogin(tab, udd):
        calls.append(1)
        return False

    async def fake_goto(tab, url, settle=0.6):
        pass

    monkeypatch.setattr(km, "relogin", fake_relogin)
    monkeypatch.setattr(km, "goto", fake_goto)
    state = {"date_url": "x"}
    assert asyncio.run(km._relogin(None, state)) is False
    assert asyncio.run(km._relogin(None, state)) is False   # 冷卻中，不再打
    assert len(calls) == 1
    state["relogin_at"] = -1e9
    state["relogin_fails"] = km.RELOGIN_MAX_FAILS
    assert asyncio.run(km._relogin(None, state)) is False   # 已放棄
    assert len(calls) == 1

    async def ok(tab, udd):
        return True

    monkeypatch.setattr(km, "relogin", ok)
    state = {"date_url": "x", "relogin_fails": 2, "login_warned": True}
    assert asyncio.run(km._relogin(None, state)) is True
    assert state["relogin_fails"] == 0 and state["login_warned"] is False
