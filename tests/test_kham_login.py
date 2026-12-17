"""寬宏客人帳密 + 自動登入的重試判斷（不連網）。"""
import asyncio

import customer_form
from kham_api import browser_session, credentials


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

    async def fake_relogin(tab, login):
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

    async def ok(tab, login):
        return True

    monkeypatch.setattr(km, "relogin", ok)
    state = {"date_url": "x", "relogin_fails": 0, "login_warned": True}
    assert asyncio.run(km._relogin(None, state)) is True
    assert state["relogin_fails"] == 0 and state["login_warned"] is False


def test_from_customer(monkeypatch):
    import config

    class R:
        def __init__(s, data): s.data = data
        def raise_for_status(s): pass
        def json(s): return s.data

    kham = lambda pid, acc: {"活動網址": f"https://kham.com.tw/application/UTK02/UTK0201_.aspx?PRODUCT_ID={pid}",
                             "帳號": acc, "密碼": "pw"}
    tix = {"活動網址": "https://tixcraft.com/activity/detail/26_a", "帳號": "fb1", "密碼": "q"}
    data = [{"user_id": "U1", "orders": [{"id": 1, "form": tix}, {"id": 2, "form": kham("PA", "A1")},
                                          {"id": 3, "form": kham("PB", "B1")}], "form": kham("PB", "B1")},
            {"user_id": "U2", "form": {"帳號": "B"}}, {"user_id": "U3", "form": None},
            {"user_id": "U4", "form": kham("PC", " C1 ")}]       # 舊資料：只有 form 沒有 orders
    monkeypatch.setattr(config, "LINE_WORKER_URL", "https://w")
    monkeypatch.setattr(customer_form.requests, "get", lambda *a, **k: R(data))
    assert credentials.from_customer("U1") == ("A1", "pw")            # 挑寬宏那筆，不是拓元
    assert credentials.from_customer("U1", "PB") == ("B1", "pw")      # 多場寬宏：PRODUCT_ID 對得上的優先
    assert credentials.from_customer("U2") is None
    assert credentials.from_customer("U3") is None
    assert credentials.from_customer("U4") == ("C1", "pw")
    assert credentials.from_customer("") is None
    assert credentials.from_customer("nope") is None
    assert customer_form.pick(customer_form.fetch("U1"), "tixcraft") == tix


def test_profile_owner_roundtrip(tmp_path):
    d = str(tmp_path / "p")
    assert customer_form.read_owner(d) == ""
    customer_form.write_owner(d, "U123")
    assert customer_form.read_owner(d) == "U123"
    assert "pw" not in (tmp_path / "p" / customer_form.OWNER_FILE).read_text(encoding="utf-8")
