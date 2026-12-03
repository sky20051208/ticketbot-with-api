"""ibon_api.parsing / crypto 純函式測試（不連網、隨時可跑）。

fixtures/ibon/ 是 2026-09-21 從線上活動抓下來、只留解析用得到那幾段的頁面：
  utk0201_000_area.html  ONEW@TICC 的票區頁（29 區，19 區開放，含「熱賣中 / 數字 / 已售完」三種 AMOUNT）
  utk0201_001_qty.html   同場 4樓N1區 的電腦配位張數頁（H_AMOUNT / DataGrid / __doPostBack 目標）
  utk0202_qty.html       Taipei Toy Festival 的不劃位張數頁（四個日期票種，submit 目標名字不一樣）
  utk0205_seat.html      同場 3樓O6區 的自行選位頁（`var data` 座位陣列，只留前 5 排）
  access_denied.html     orders 自家 WAF 的 403 頁
ibon 改版時這組會最先壞 —— 尤其 `jsonData` / `var data` / `__doPostBack` 的按鈕名稱。
"""
import os

from ibon_api import crypto, parsing

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "ibon")


def _load(name: str) -> str:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


# --------------------------------------------------------- parse_activity_arg

def test_activity_arg_accepts_four_shapes():
    assert parsing.parse_activity_arg("39906")["activity_id"] == "39906"
    assert parsing.parse_activity_arg(
        "https://ticket.ibon.com.tw/ActivityInfo/Details/39906")["activity_id"] == "39906"
    assert parsing.parse_activity_arg("b0c7e5xx")["product_id"] == "B0C7E5XX"
    got = parsing.parse_activity_arg(
        "https://orders.ibon.com.tw/application/UTK02/UTK0201_000.aspx"
        "?PERFORMANCE_ID=B0C7GXO6&PRODUCT_ID=B0C7E5XX")
    assert (got["performance_id"], got["product_id"]) == ("B0C7GXO6", "B0C7E5XX")


def test_activity_arg_rejects_garbage():
    assert not any(parsing.parse_activity_arg("").values())
    assert not any(parsing.parse_activity_arg("這不是網址也不是代碼").values())


def test_parse_go_ticket_url_unwraps_goturl():
    href = ("/ActivityInfo/GoTicketURL?GoUrl=https%3A%2F%2Forders.ibon.com.tw%2Fapplication"
            "%2FUTK02%2FUTK0201_000.aspx%3FPERFORMANCE_ID%3DB0BZ9X6O%26PRODUCT_ID%3DB0BX5Z78"
            "&strItem=WEB%E7%B6%B2%E7%AB%99%E5%85%A5%E5%8F%A31")
    got = parsing.parse_go_ticket_url(href)
    assert got["page"] == "UTK0201_000"
    assert got["performance_id"] == "B0BZ9X6O"
    assert got["product_id"] == "B0BX5Z78"


def test_parse_go_ticket_url_marks_external_as_unsupported():
    """高鐵 / 旅遊商品連到 tour.ibon.com.tw，不是 UTK02 → page 空字串讓呼叫端擋掉。"""
    got = parsing.parse_go_ticket_url("https://tour.ibon.com.tw/event/602f84d1")
    assert got["page"] == ""


# --------------------------------------------------------- 票區頁

def test_parse_areas_reads_inline_jsondata():
    areas = parsing.parse_areas(_load("utk0201_000_area.html"))
    assert len(areas) == 29
    assert [a["sort"] for a in areas] == sorted(a["sort"] for a in areas)
    by_name = {a["name"]: a for a in areas}
    # 「熱賣中」= 有票但不給數字 → avail None、不算售完
    assert by_name["4樓N1區5800"]["avail"] is None
    assert by_name["4樓N1區5800"]["sold_out"] is False
    # 純數字 = 精確剩餘
    assert by_name["6樓包廂W4區3600"]["avail"] == 15
    # 「已售完」+ BACKGROUND_COLOR=disabled
    assert by_name["2M樓O1區6500"]["sold_out"] is True
    # GROUP_ID 的 `a` 前綴要脫掉（Send() 帶的是純數字）
    assert by_name["4樓N1區5800"]["group_id"] == "12"


def test_parse_areas_returns_empty_without_jsondata():
    assert parsing.parse_areas("<html>還沒開賣</html>") == []


def test_next_page_kind_follows_send_branches():
    html = _load("utk0201_000_area.html")
    # 這場 chooseType=2 且預設勾「電腦配位」→ 走 UTK0201_001
    assert parsing.next_page_kind(html, "B0C7GXO6") == parsing.AUTO_PAGE
    # 勾了自行選位 → UTK0205
    self_pick = html.replace('id="ctl00_ContentPlaceHolder1_BUY_TYPE_1"',
                             'id="ctl00_ContentPlaceHolder1_BUY_TYPE_1" checked="checked"')
    assert parsing.next_page_kind(self_pick, "B0C7GXO6") == parsing.SEAT_PAGE
    # SHOW_PLACE_MAP 沒有這場的 id → 不劃位
    assert parsing.next_page_kind(html, "OTHERID") == parsing.NOSEAT_PAGE


def test_select_area_keyword_priority_and_exclude():
    areas = parsing.parse_areas(_load("utk0201_000_area.html"))
    pick = parsing.select_area(areas, keyword="5800;4800", exclude="身障;輪椅", amount=2)
    assert pick["price"] == 5800
    pick = parsing.select_area(areas, keyword="4800", exclude="", amount=1)
    assert pick["price"] == 4800


def test_select_area_strict_drops_unmatched():
    areas = parsing.parse_areas(_load("utk0201_000_area.html"))
    assert parsing.select_area(areas, keyword="不存在的區", strict=True) is None
    # 沒關鍵字卻要嚴格 = 全部排除，會空轉 → 自動退回寬鬆
    assert parsing.select_area(areas, keyword="", strict=True) is not None


def test_select_area_skips_sold_out_and_honours_require_full():
    areas = parsing.parse_areas(_load("utk0201_000_area.html"))
    assert all(not a["sold_out"] for a in areas if a["name"] == "4樓N1區5800")
    assert parsing.select_area(areas, keyword="6500", exclude="", amount=1)["sold_out"] is False
    # 只剩 15 張的那區，要 20 張 + require_full → 不能選它
    only_w4 = [a for a in areas if a["name"] == "6樓包廂W4區3600"]
    assert parsing.select_area(only_w4, amount=20, require_full=True) is None
    assert parsing.select_area(only_w4, amount=20, require_full=False) is not None


def test_score_area_prefers_plenty_over_scarce_at_same_rank():
    """「熱賣中」(avail None) 代表庫存很多，不能被當成 0 而輸給剩 1 張的區。"""
    plenty = {"avail": None, "name": "A", "sort": 1}
    scarce = {"avail": 1, "name": "B", "sort": 2}
    assert parsing.score_area(plenty, 0, 1) > parsing.score_area(scarce, 0, 1)


# --------------------------------------------------------- 張數頁

def test_parse_qty_page_auto_seat():
    page = parsing.parse_qty_page(_load("utk0201_001_qty.html"))
    assert page["submit"] == "ctl00$ContentPlaceHolder1$A2"
    assert page["avail"] == 38            # H_AMOUNT：這頁才看得到精確剩餘
    assert page["has_not_consecutive"] is True
    assert len(page["rows"]) == 1
    row = page["rows"][0]
    assert row["name"] == "全票" and row["price"] == "6500" and row["max"] == 4
    assert row["select"].endswith("AMOUNT_DDL")
    # postback 要原封不動送回去的欄位
    for key in ("__VIEWSTATE", "__EVENTVALIDATION", "__VIEWSTATEGENERATOR"):
        assert key in page["fields"]


def test_parse_qty_page_no_seat_has_different_submit_name():
    """UTK0202 的「下一步」叫 AddShopingCart2，不是 A2 —— 所以不能硬寫按鈕名。"""
    page = parsing.parse_qty_page(_load("utk0202_qty.html"))
    assert page["submit"] == "ctl00$ContentPlaceHolder1$AddShopingCart2"
    assert [r["name"] for r in page["rows"]] == [
        "10月08日全票", "10月09日全票", "10月10日全票", "10月11日全票"]
    assert all(r["max"] == 8 for r in page["rows"])


def test_parse_form_fields_skips_unchecked_checkbox():
    """沒勾的 checkbox 瀏覽器不會送，我們也不能送（送了等於幫使用者勾下去）。"""
    fields = parsing.parse_form_fields(_load("utk0201_001_qty.html"))
    assert "ctl00$ContentPlaceHolder1$notConsecutive" not in fields


def test_select_qty_row_by_keyword():
    rows = parsing.parse_qty_page(_load("utk0202_qty.html"))["rows"]
    assert parsing.select_qty_row(rows, keyword="10月10日")["name"] == "10月10日全票"
    assert parsing.select_qty_row(rows, keyword="不存在")["name"] == "10月08日全票"  # 退回第一個
    assert parsing.select_qty_row(rows, exclude="10月08日")["name"] == "10月09日全票"


# --------------------------------------------------------- 選位頁

def test_parse_seat_page():
    page = parsing.parse_seat_page(_load("utk0205_seat.html"))
    assert page["price_types"] == [{"id": "B0C7H1BQ", "label": "全票-NT$6,500"}]
    assert page["fields"]["ctl00$ContentPlaceHolder1$PRICE_AREA_ID"] == "B0C7H1BP"
    assert len(page["rows"]) == 5
    assert any(s["status"] == 1 for r in page["rows"] for s in r["seats"])


def test_pick_seats_prefers_same_row_run():
    page = parsing.parse_seat_page(_load("utk0205_seat.html"))
    picked = parsing.pick_seats(page["rows"], 2)
    assert len(picked) == 2
    # 兩個都必須是同一排、且在陣列上相鄰（座位號不能拿來判斷相鄰）
    for row in page["rows"]:
        ids = [s["id"] for s in row["seats"]]
        if picked[0] in ids:
            assert ids.index(picked[1]) - ids.index(picked[0]) == 1
            break
    else:
        raise AssertionError("挑出來的位子不在任何一排裡")


def test_seats_param_prefixes_every_seat_with_comma():
    """官方是 `seatData.push(',' + id)` 再 join("")，開頭那個逗號也在。"""
    assert parsing.seats_param(["A-1", "A-2"]) == ",A-1,A-2"
    assert parsing.seats_param([]) == ""


# --------------------------------------------------------- 回應判讀

def test_cart_from_js():
    assert parsing.cart_from_js("location.href='UTK0206_.aspx';").endswith("UTK0206_.aspx")
    assert parsing.cart_from_js("alert('該票區已售完');") == ""


def test_page_message_reads_alert():
    assert parsing.page_message("alert('該票區已售完, 請選擇其它票區!!');") == "該票區已售完, 請選擇其它票區!!"
    assert parsing.page_message("<font id=\"action\" color=\"red\">尚未開賣</font>") == "尚未開賣"


def test_access_denied_detects_waf_page():
    assert parsing.access_denied(_load("access_denied.html")) is True
    assert parsing.access_denied(_load("utk0201_001_qty.html")) is False


def test_needs_recaptcha_is_false_when_script_absent():
    """GOOGLEV3_TOKEN 欄位一直都在，不能拿它當「有沒有開 reCAPTCHA」的判準。"""
    html = _load("utk0201_001_qty.html")
    assert "GOOGLEV3_TOKEN" in html
    assert parsing.needs_recaptcha(html) is False
    assert parsing.needs_recaptcha(html + "<script src='recaptcha/api.js'></script>") is True


# --------------------------------------------------------- Rush 模式加密

def test_crypto_round_trip():
    iv = "1290620220260921"
    assert crypto.decrypt(crypto.encrypt("hello 中文", iv), iv) == "hello 中文"
    assert crypto.unseal(crypto.seal("{\"a\":1}")) == "{\"a\":1}"


def test_encrypt_order_matches_js_json_stringify():
    """JSON.stringify 沒有空白；有空白不會壞但就跟瀏覽器送的不一樣了。"""
    order = {"Performance_Id": "X", "OrdersItems_Info": [{"Quantity": 2}]}
    iv = "1290620220260921"
    assert crypto.decrypt(crypto.encrypt_order(order, iv), iv) == \
        '{"Performance_Id":"X","OrdersItems_Info":[{"Quantity":2}]}'


def test_encrypt_rejects_bad_iv():
    try:
        crypto.encrypt("x", "too-short")
    except ValueError:
        return
    raise AssertionError("IV 長度不對時應該要 raise")
