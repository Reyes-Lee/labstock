"""LabStock 測試案例。函式名稱前的 TCxx 對應 HW5 報告第 5 節的測試案例表。"""
import smtplib

import pandas as pd
import pytest

from labstock.config import EmailSettings, load_email_settings
from labstock.export import export_report
from labstock.inventory import Inventory, InventoryError
from labstock.notifier import Notifier, low_stock_message
from labstock.search import plot_stock, search, sort_summary
from labstock.storage import Storage


# ---------- F1 試劑資料管理 ----------
def test_TC01_新增試劑後可查到(inv):
    rid = inv.add_reagent("10X PBS", "mL", 200, "室溫櫃")
    s = inv.summary()
    assert rid == "R001"
    assert s.loc[0, "name"] == "10X PBS" and s.loc[0, "flag"] == "缺貨"


def test_TC02_重複名稱或空白名稱會被拒絕(inv):
    inv.add_reagent("10X PBS", "mL", 200)
    with pytest.raises(InventoryError, match="已經有"):
        inv.add_reagent("10x pbs", "mL", 100)   # 不分大小寫
    with pytest.raises(InventoryError, match="不可空白"):
        inv.add_reagent("  ", "mL", 100)
    with pytest.raises(InventoryError, match="不可小於 0"):
        inv.add_reagent("Tris", "g", -5)


def test_TC03_刪除品項後不顯示但保留紀錄(inv, taq):
    inv.deactivate_reagent(taq, user="測試")
    assert inv.summary().empty
    assert "刪除品項" in set(inv.history(taq).action)


# ---------- F2 入庫與瓶號 ----------
def test_TC04_入庫自動編號且第二批接續(inv, taq):
    ids = inv.stock_in(taq, 2, 50, "2027-12-31", user="測試")
    assert ids == ["R001-004", "R001-005"]
    assert inv.total_stock(taq) == 250


def test_TC05_入庫輸入錯誤會被拒絕(inv, taq):
    with pytest.raises(InventoryError, match="至少要 1"):
        inv.stock_in(taq, 0, 50, "2027-12-31")
    with pytest.raises(InventoryError, match="日期格式"):
        inv.stock_in(taq, 1, 50, "2027/12/31")
    with pytest.raises(InventoryError, match="效期早於"):
        inv.stock_in(taq, 1, 50, "2020-01-01")


# ---------- F3 領用扣量 ----------
def test_TC06_領用後剩量正確並寫入紀錄(inv, taq):
    res = inv.use(taq, 20, user="小林")
    assert (res.bottle_no, res.bottle_remaining, res.total_after) == (1, 30, 130)
    last = inv.history(taq, 1).iloc[0]
    assert (last.user, last.action, last.qty) == ("小林", "領用", 20)


def test_TC07_用量超過剩量或不是正數會被拒絕且資料不變(inv, taq):
    with pytest.raises(InventoryError, match="大於此瓶剩量"):
        inv.use(taq, 60)
    with pytest.raises(InventoryError, match="大於 0"):
        inv.use(taq, 0)
    with pytest.raises(InventoryError, match="必須是數字"):
        inv.use(taq, "abc")
    assert inv.total_stock(taq) == 150


def test_TC08_整瓶用完標記為用完並換下一瓶(inv, taq):
    inv.use_up(taq, "R001-001")
    b = inv.bottles_of(taq, include_empty=True)
    assert b.loc[b.bottle_id == "R001-001", "status"].item() == "用完"
    assert inv.suggest_bottle(taq).bottle_id == "R001-002"


# ---------- F6 先進先出 ----------
def test_TC09_先進先出建議最早到期且跳過已過期(inv, taq):
    inv.stock_in(taq, 1, 50, "2026-12-31", received_date="2026-11-20")   # 較早到期 → #4
    inv.stock_in(taq, 1, 50, "2026-11-25", received_date="2026-01-01")   # 已過期 → #5
    assert inv.suggest_bottle(taq).bottle_no == 4
    assert inv.total_stock(taq) == 200   # 過期的 #5 不算可用量


# ---------- F4 低庫存與到期提醒 ----------
def test_TC10_跌破安全量時才觸發提醒且只觸發一次(inv, taq):
    r1 = inv.use(taq, 40)            # 150 → 110，仍高於 100
    r2 = inv.use(taq, 10)            # 110 → 100，等於安全量不提醒
    r3 = inv.use(taq, 5, bottle_id="R001-002")   # 100 → 95，剛跌破 → 提醒
    r4 = inv.use(taq, 5, bottle_id="R001-002")   # 95 → 90，已經在下方 → 不重複提醒
    assert [r.crossed_below_safety for r in (r1, r2, r3, r4)] == [False, False, True, False]
    assert list(inv.low_stock().reagent_id) == [taq]


def test_TC11_到期清單包含30天內與已過期(inv, taq):
    inv.stock_in(taq, 1, 50, "2026-12-20", received_date="2026-11-01")   # 23 天後
    inv.stock_in(taq, 1, 50, "2026-11-20", received_date="2026-01-01")   # 已過期 7 天
    e = inv.expiring(30)
    assert list(e.days_left) == [-7, 23]
    assert "R001-001" not in set(e.bottle_id)    # 2027 年到期的不在清單


def test_TC12_未設定帳號時以測試模式存到outbox(tmp_path, inv, taq):
    n = Notifier(EmailSettings(enabled=False), tmp_path / "outbox")
    result = n.send(*low_stock_message(inv.summary(), inv.today))
    assert result.startswith("dry-run")
    saved = list((tmp_path / "outbox").glob("*.txt"))[0].read_text(encoding="utf-8")
    assert "Taq DNA Polymerase" in saved and "低於安全庫存" in saved


def test_TC13_寄信失敗時不中斷並改存outbox(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise smtplib.SMTPAuthenticationError(535, b"bad password")
    monkeypatch.setattr(smtplib, "SMTP", broken)
    s = EmailSettings(enabled=True, sender="lab@example.com", password="x", recipients=["a@example.com"])
    result = Notifier(s, tmp_path / "outbox").send("主旨", "內容")
    assert result.startswith("failed: SMTPAuthenticationError")
    assert len(list((tmp_path / "outbox").glob("*.txt"))) == 1


def test_TC14_設定檔讀取(tmp_path):
    ini = tmp_path / "config.ini"
    ini.write_text("[email]\nenabled = true\nsender = lab@example.com\napp_password = abcd\n"
                   "recipients = a@example.com, b@example.com\n", encoding="utf-8")
    s = load_email_settings(ini)
    assert s.enabled and s.recipients == ["a@example.com", "b@example.com"]
    assert load_email_settings(tmp_path / "不存在.ini").enabled is False


# ---------- F5 搜尋、排序、統計、圖表 ----------
def test_TC15_關鍵字搜尋不分大小寫並可搜位置(inv, taq):
    inv.add_reagent("10X PBS", "mL", 200, "室溫櫃", "緩衝液")
    assert list(search(inv, "taq").name) == ["Taq DNA Polymerase"]
    assert list(search(inv, "冰箱").name) == ["Taq DNA Polymerase"]
    assert len(search(inv, "")) == 2
    assert search(inv, "不存在的東西").empty


def test_TC16_依剩量排序(inv, taq):
    rid = inv.add_reagent("10X PBS", "mL", 200)
    inv.stock_in(rid, 1, 500, "2028-01-01")
    assert list(sort_summary(inv.summary(), "2").name) == ["Taq DNA Polymerase", "10X PBS"]


def test_TC17_產生庫存圖表(tmp_path, inv, taq):
    p = plot_stock(inv, tmp_path / "chart.png")
    assert p.exists() and p.stat().st_size > 5000


# ---------- 資料保存與匯出 ----------
def test_TC18_資料存檔後重新開啟仍在且有備份(tmp_path, inv, taq):
    inv.use(taq, 10)
    again = Inventory(Storage(tmp_path / "data"), today=inv.today)
    assert again.total_stock(taq) == 140
    assert any((tmp_path / "data" / "backup").glob("bottles_*.csv"))


def test_TC19_匯出中文欄位CSV(tmp_path, inv, taq):
    p = export_report(inv, tmp_path / "報表.csv")
    df = pd.read_csv(p, encoding="utf-8-sig")
    assert list(df.columns[:3]) == ["編號", "試劑名稱", "類別"]
    assert p.read_bytes().startswith(b"\xef\xbb\xbf")   # 有 BOM，Excel 開啟不亂碼


# ---------- 新增功能：編輯品項、撤銷領用、包裝單位 ----------
def test_TC20_編輯品項並留下紀錄(inv, taq):
    diff = inv.edit_reagent(taq, user="測試", safety_stock=150, location="-80°C 冰箱", vendor="")
    assert diff == {"safety_stock": (100.0, 150.0), "location": ("-20°C 冰箱", "-80°C 冰箱")}
    r = inv.get_reagent(taq)
    assert (r.safety_stock, r.location) == (150, "-80°C 冰箱")
    assert inv.history(taq, 1).iloc[0].note == "安全庫存量 100→150；存放位置 -20°C 冰箱→-80°C 冰箱"
    assert list(inv.low_stock().reagent_id) == []          # 150 ≥ 150，剛好不算低庫存
    inv.edit_reagent(taq, safety_stock=200)
    assert list(inv.low_stock().reagent_id) == [taq]      # 改安全量後立即反映


def test_TC21_編輯不合理會被拒絕(inv, taq):
    inv.add_reagent("10X PBS", "mL", 200)
    with pytest.raises(InventoryError, match="已經有"):
        inv.edit_reagent(taq, name="10x pbs")
    with pytest.raises(InventoryError, match="還有庫存"):
        inv.edit_reagent(taq, unit="mL")
    with pytest.raises(InventoryError, match="沒有任何修改"):
        inv.edit_reagent(taq, location="-20°C 冰箱")
    with pytest.raises(InventoryError, match="不可小於 0"):
        inv.edit_reagent(taq, safety_stock=-1)


def test_TC22_撤銷領用恢復剩量與用完狀態(inv, taq):
    inv.use_up(taq, "R001-001", user="小林")             # #1 用完
    log_id = inv.recent_uses(1).iloc[0].log_id
    res = inv.undo_use(log_id, user="小林")
    assert (res.bottle_no, res.qty, res.bottle_remaining, res.total_after) == (1, 50, 50, 150)
    b = inv.bottles_of(taq)
    assert b.loc[b.bottle_id == "R001-001", "status"].item() == "在庫"
    assert inv.recent_uses().empty                       # 已撤銷的不再列出


def test_TC23_不能重複撤銷或撤銷非領用紀錄(inv, taq):
    inv.use(taq, 10)
    log_id = inv.recent_uses(1).iloc[0].log_id
    inv.undo_use(log_id)
    with pytest.raises(InventoryError, match="已經撤銷過"):
        inv.undo_use(log_id)
    with pytest.raises(InventoryError, match="只能撤銷領用"):
        inv.undo_use("L00001")                            # 第一筆是「新增品項」
    with pytest.raises(InventoryError, match="找不到"):
        inv.undo_use("L99999")
    assert inv.total_stock(taq) == 150


def test_TC24_包裝單位在入庫時指定且與舊資料相容(tmp_path, inv):
    rid = inv.add_reagent("50 mL 離心管", "支", 50)
    inv.stock_in(rid, 2, 25, "2030-12-31", container="包")
    assert inv.get_reagent(rid).container == "包"           # 記住上一次的包裝，下次預設帶入
    inv.stock_in(rid, 1, 25, "2030-12-31")                  # 沒指定 → 沿用「包」
    assert list(inv.bottles_of(rid).container) == ["包", "包", "包"]
    assert inv.history(rid, 1).iloc[0].note == "1 包 × 每包 25 支，序號 #3"
    # 模擬舊版資料（品項與包裝都沒有包裝單位欄位）→ 讀取時自動補「瓶」
    for table in ["reagents", "bottles"]:
        p = tmp_path / "data" / f"{table}.csv"
        df = pd.read_csv(p, encoding="utf-8-sig").drop(columns=["container"])
        df.to_csv(p, index=False, encoding="utf-8-sig")
    assert inv.get_reagent(rid).container == "瓶"
    assert set(inv.bottles_of(rid).container) == {"瓶"}


def test_TC25_一百五十種試劑仍可在一秒內完成查詢與領用(inv):
    import time
    for i in range(150):
        rid = inv.add_reagent(f"試劑{i:03d}", "mL", 100)
        inv.stock_in(rid, 3, 50, "2028-01-01")
    search(inv, "試劑000")  # 先熱身一次：第一次呼叫會載入函式庫，電腦忙時可能超過 1 秒
    start = time.perf_counter()
    search(inv, "試劑149")
    inv.use("R150", 10)
    inv.low_stock()
    assert time.perf_counter() - start < 1.0


# ---------- 試用回饋後的修改 ----------
def test_TC26_同一試劑有不同容量的包裝時列出各有幾個(inv):
    rid = inv.add_reagent("ddH2O", "mL", 30)
    inv.stock_in(rid, 10, 10, "2027-11-27", container="管")
    inv.stock_in(rid, 5, 20, "2027-11-27", container="管")
    r = inv.summary().iloc[0]
    assert (r.total_text, r.safety_text, r.packages) == ("200 mL", "30 mL", "15 管")
    assert r.package_detail == "10 管 × 每管 10 mL、5 管 × 每管 20 mL"
    inv.stock_in(rid, 1, 500, "2027-11-27", container="瓶")   # 同一品項也可以有不同包裝
    assert inv.summary().iloc[0].packages == "15 管、1 瓶"


def test_TC27_已刪除品項的領用紀錄不能撤銷也不列出(inv, taq):
    inv.use(taq, 10)
    log_id = inv.recent_uses(1).iloc[0].log_id
    inv.deactivate_reagent(taq)
    assert inv.recent_uses().empty
    with pytest.raises(InventoryError, match="已經被刪除"):
        inv.undo_use(log_id)


def test_TC28_紀錄的數量與備註都有單位(inv, taq):
    inv.use(taq, 10)
    h = inv.history(taq, 3)
    assert list(h.qty_text) == ["10 μL", "150 μL", ""]      # 領用、入庫、新增品項（沒有數量）
    assert h.note[1] == "3 瓶 × 每瓶 50 μL，序號 #1～#3"
    assert inv.recent_uses(1).iloc[0].qty_text == "10 μL"
    from labstock.search import stats
    assert "在庫包裝數" not in stats(inv)                     # 不同包裝相加沒有意義，總覽不再顯示


# ---------- 第二次試用回饋 ----------
def test_TC29_拿到以個計的東西直接入庫(inv):
    bs = inv.add_reagent("BS 菌株", "支", 10)
    kit = inv.add_reagent("KIT", "盒", 5)
    ids = inv.stock_in_whole(bs, 10, "2027-11-27")
    inv.stock_in_whole(kit, 1, "2027-11-27")
    assert len(ids) == 10 and inv.get_reagent(bs).container == "支"
    s = inv.summary().set_index("name")
    assert tuple(s.loc["BS 菌株", ["total_text", "packages", "package_detail"]]) == ("10 支", "10 支", "10 支")
    assert tuple(s.loc["KIT", ["total_text", "packages", "package_detail", "flag"]]) == ("1 盒", "1 盒", "1 盒", "低庫存")
    assert inv.history(bs, 1).iloc[0].note == "10 支，序號 #1～#10"
    inv.use(bs, 1)                                            # 用掉 1 支 → 剩 9 支、9 個包裝
    assert inv.summary().set_index("name").loc["BS 菌株", "packages"] == "9 支"


def test_TC30_以個計與容量單位的不合理輸入會被拒絕(inv):
    bs = inv.add_reagent("BS 菌株", "支", 10)
    water = inv.add_reagent("Q水", "mL", 30)
    with pytest.raises(InventoryError, match="每支就是 1 支"):  # 不會出現「1 支 × 每支 10 支」
        inv.stock_in(bs, 1, 10, "2027-11-27", container="支")
    with pytest.raises(InventoryError, match="要填每個包裝有多少"):  # mL 這類容量單位一定要填每個有多少
        inv.stock_in_whole(water, 1, "2027-11-27")
    assert inv.bottles_of(bs).empty and inv.bottles_of(water).empty


def test_TC31_入庫輸錯可撤銷後重新入庫且序號沿用(inv):
    water = inv.add_reagent("Q水", "mL", 30)
    inv.stock_in(water, 10, 10, "2027-11-27", container="管")
    inv.stock_in(water, 5, 21, "2027-11-27", container="管")   # 20 mL 輸成 21 mL
    wrong = inv.recent_stock_ins(1).iloc[0]
    assert wrong.can_undo
    res = inv.undo_stock_in(wrong.log_id)
    assert (res.removed, res.qty, res.first_no, res.last_no, res.total_after) == (5, 105, 11, 15, 100)
    inv.stock_in(water, 5, 20, "2027-11-27", container="管")
    assert list(inv.bottles_of(water).bottle_no[-5:]) == [11, 12, 13, 14, 15]
    assert inv.summary().iloc[0].package_detail == "10 管 × 每管 10 mL、5 管 × 每管 20 mL"
    assert wrong.log_id not in set(inv.recent_stock_ins().log_id)
    with pytest.raises(InventoryError, match="已經撤銷過"):
        inv.undo_stock_in(wrong.log_id)


def test_TC32_已有領用的入庫不能撤銷且資料不變(inv, taq):
    inv.use(taq, 10)
    rec = inv.recent_stock_ins(1).iloc[0]
    assert not rec.can_undo and "#1" in rec.undo_text
    with pytest.raises(InventoryError, match="已有領用"):
        inv.undo_stock_in(rec.log_id)
    assert inv.total_stock(taq) == 140
    with pytest.raises(InventoryError, match="只能撤銷入庫"):
        inv.undo_stock_in(inv.recent_uses(1).iloc[0].log_id)


def test_TC33_單位清單分容量與個數且寫法統一(inv):
    from labstock.inventory import COUNT_CHOICES, MEASURE_CHOICES, can_stock_whole
    assert not any(can_stock_whole(u) for u in MEASURE_CHOICES)      # 容量／重量：要填每個有多少
    assert all(can_stock_whole(u) for u in COUNT_CHOICES)            # 個數：可直接以個計
    water = inv.add_reagent("Q水", "ml", 30)                         # 小寫 ml 統一成 mL
    assert inv.get_reagent(water).unit == "mL"
    plate = inv.add_reagent("96 孔盤", "片", 2)                       # 清單以外的個數單位也可以直接以個計
    inv.stock_in_whole(plate, 3, "2027-11-27")
    assert inv.summary().set_index("reagent_id").loc[plate].package_detail == "3 片"
    inv.edit_reagent(water, unit="ul")                               # 編輯時也統一（沒有庫存才能改）
    assert inv.get_reagent(water).unit == "μL"


def test_TC34_包裝明細寫清楚每個包裝有多少(inv):
    tube = inv.add_reagent("50 mL 離心管", "支", 50)
    inv.stock_in(tube, 3, 25, "2027-11-27", container="包")
    inv.stock_in(tube, 1, 50, "2027-11-27", container="箱")
    r = inv.summary().set_index("reagent_id").loc[tube]
    assert r.total_text == "125 支"                                  # 3 包 × 25 支 + 1 箱 × 50 支
    assert r.package_detail == "3 包 × 每包 25 支、1 箱 × 每箱 50 支"  # 不會誤會成總共 25 支


# ---------- 第五次試用回饋：先寫拿到什麼、再寫換成什麼；全部清空；日期跟著當天 ----------
def test_TC35_拿到的貨換成小包裝(inv):
    fbs = inv.add_reagent("FBS", "mL", 50)
    ids = inv.receive(fbs, "瓶", 1, 500, "2027-11-27", into_container="管", into_n=10, into_each=50)
    assert len(ids) == 10
    r = inv.summary().set_index("reagent_id").loc[fbs]
    assert (r.total_text, r.packages, r.package_detail) == ("500 mL", "10 管", "10 管 × 每管 50 mL")
    assert inv.history(fbs, 1).iloc[0].note == "拿到 1 瓶 × 每瓶 500 mL，換成 10 管 × 每管 50 mL，序號 #1～#10"
    assert inv.get_reagent(fbs).container == "瓶"                  # 下次預設帶入「拿到的貨品單位」


def test_TC36_沒換完的量留在原包裝且換太多會被拒絕(inv):
    fbs = inv.add_reagent("FBS", "mL", 50)
    with pytest.raises(InventoryError, match="比拿到的 500 mL 還多"):
        inv.receive(fbs, "瓶", 1, 500, "2027-11-27", into_container="管", into_n=11, into_each=50)
    assert inv.bottles_of(fbs).empty                               # 被拒絕時什麼都沒寫入
    inv.receive(fbs, "瓶", 1, 500, "2027-11-27", into_container="管", into_n=9, into_each=50)
    r = inv.summary().set_index("reagent_id").loc[fbs]
    assert (r.total_text, r.packages) == ("500 mL", "9 管、1 瓶")
    assert r.package_detail == "1 瓶 × 每瓶 50 mL、9 管 × 每管 50 mL"
    res = inv.undo_stock_in(inv.recent_stock_ins(1).iloc[0].log_id)  # 撤銷時連剩下的那瓶一起移除
    assert (res.removed, res.packages, res.qty) == (10, "9 管、1 瓶", 500)
    assert inv.bottles_of(fbs).empty


def test_TC37_全部清空前會備份(inv, taq):
    from pathlib import Path
    folder = Path(inv.clear_all("測試"))
    assert sorted(p.name for p in folder.iterdir()) == ["bottles.csv", "reagents.csv", "usage_log.csv"]
    assert inv.summary().empty and inv.storage.load("bottles").empty
    log = inv.storage.load("usage_log")
    assert list(log.action) == ["全部清空"] and folder.name in log.note.iloc[0]
    assert inv.add_reagent("Q水", "mL", 30) == "R001"              # 清空後重新從 R001 開始


def test_TC38_範例資料的日期平移到今天(tmp_path):
    from datetime import date
    from labstock.storage import load_sample
    base, later = tmp_path / "base", tmp_path / "later"
    load_sample(base, date(2026, 11, 27))
    load_sample(later, date(2026, 12, 20))                         # 晚 23 天開啟
    a = Inventory(Storage(base), today=date(2026, 11, 27))
    b = Inventory(Storage(later), today=date(2026, 12, 20))
    assert list(a.expiring().days_left) == list(b.expiring().days_left)  # 到期情況和範例設計的一樣
    assert b.history(None, 1).iloc[0].time.startswith("2026-12-19")      # 範例紀錄是「前一天」做的，不會比今天的操作晚
