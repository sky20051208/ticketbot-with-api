import customer_form
import fb_login as fb


def test_classify():
    assert fb.classify("https://tixcraft.com/") == fb.OK
    assert fb.classify("https://tixcraft.com/login") == fb.UNKNOWN
    assert fb.classify("https://www.facebook.com/checkpoint/1234/?next=x") == fb.APPROVAL
    assert fb.classify("https://www.facebook.com/two_step_verification/authentication/") == fb.APPROVAL
    assert fb.classify("https://www.facebook.com/login/?x", "你輸入的密碼不正確") == fb.WRONG
    assert fb.classify("https://www.facebook.com/v2.0/dialog/oauth?x") == fb.CONSENT
    assert fb.classify("https://www.facebook.com/login.php?x") == fb.UNKNOWN


def test_customer_form_helpers():
    assert customer_form.is_fb({"登入方式": "拓元-fb"})
    assert customer_form.is_fb({"登入方式": "FB"})
    assert not customer_form.is_fb({"登入方式": "拓元-google"})
    assert not customer_form.is_fb(None)
    assert customer_form.login_pair({"帳號": " a ", "密碼": "p"}) == ("a", "p")
    assert customer_form.login_pair({"帳號": "a"}) is None
