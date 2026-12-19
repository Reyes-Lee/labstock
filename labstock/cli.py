"""介面層：文字選單。只負責「問使用者、顯示結果」，所有運算都呼叫其他模組的函式。"""
from __future__ import annotations

import argparse
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from . import __version__
from .config import BASE_DIR, DEFAULT_DATA_DIR, EXPIRY_WARNING_DAYS, load_email_settings
from .export import export_bottles, export_report
from .inventory import (CONTAINERS, parse_date, COUNT_CHOICES, MEASURE_CHOICES, Inventory, InventoryError, can_stock_whole,
                        no_range, parse_date)
from .notifier import Notifier, daily_reminder, low_stock_message, send_alerts
from .search import SORT_KEYS, plot_stock, search, sort_summary, stats
from .storage import Storage, load_sample

OUTPUT_DIR = BASE_DIR / "output"
LINE = "─" * 60


# ---------- 顯示工具 ----------
def ask(prompt: str) -> str:
    """讀取輸入；若輸入來自檔案（自動測試／示範），把輸入內容印出，紀錄才看得到。"""
    text = input(prompt)
    if not sys.stdin.isatty():
        print(text)
    return text.strip()


def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(s))


def pad(s, w: int) -> str:
    s = str(s)
    return s + " " * max(0, w - width(s))


def table(df: pd.DataFrame, cols: dict[str, str]) -> str:
    """把 DataFrame 印成中英文對齊的表格；cols = {欄位: 標題}。"""
    if df.empty:
        return "  （沒有資料）"
    data = [[_fmt(v) for v in df[c]] for c in cols]
    ws = [max([width(h)] + [width(v) for v in col]) for h, col in zip(cols.values(), data)]
    out = ["  " + "  ".join(pad(h, w) for h, w in zip(cols.values(), ws)),
           "  " + "  ".join("-" * w for w in ws)]
    for row in zip(*data):
        out.append("  " + "  ".join(pad(v, w) for v, w in zip(row, ws)))
    return "\n".join(out)


def rel(p) -> str:
    """顯示相對於程式資料夾的路徑（截圖時不會露出電腦帳號名稱）。"""
    try:
        return str(Path(p).resolve().relative_to(BASE_DIR))
    except ValueError:
        return str(p)


def k_label(key: str) -> str:
    from .inventory import EDITABLE
    return EDITABLE.get(key, key)


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


SUMMARY_COLS = {"reagent_id": "編號", "name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                "packages": "在庫包裝", "nearest_expiry": "最近效期", "location": "存放位置", "flag": "狀態"}
LOG_COLS = {"time": "時間", "user": "操作者", "action": "動作", "qty_text": "數量", "note": "備註"}


# ---------- 各功能畫面 ----------
class App:
    def __init__(self, inv: Inventory, notifier: Notifier, user: str):
        self.inv, self.notifier, self.user = inv, notifier, user

    def pick_reagent(self) -> pd.Series | None:
        kw = ask("輸入試劑關鍵字（名稱／類別／位置，直接 Enter 列出全部）：")
        found = search(self.inv, kw)
        if found.empty:
            print("  查無符合的試劑。若是新試劑，請用選單 4「新增試劑品項」。")
            return None
        if len(found) == 1:
            r = found.iloc[0]
            print(f"  找到：{r.reagent_id} {r['name']}")
            return r
        print(table(found, SUMMARY_COLS))
        rid = ask("輸入編號（例如 R001）：").upper()
        hit = found[found.reagent_id == rid]
        if hit.empty:
            print("  編號不在上面的清單中。")
            return None
        return hit.iloc[0]

    def show_bottles(self, rid: str) -> pd.DataFrame:
        b = self.inv.bottles_of(rid)
        b = b.assign(no=["#" + str(n) for n in b.bottle_no],
                     note=["已過期！" if d < 0 else ("即將到期" if d <= EXPIRY_WARNING_DAYS else "")
                           for d in b.days_left])
        print(table(b, {"no": "序號", "container": "包裝", "size_text": "原始容量", "remaining_text": "剩量",
                        "expiry_date": "效期", "days_left": "剩餘天數", "note": "備註"}))
        return b

    # 1 查詢
    def query(self):
        kw = ask("輸入關鍵字（直接 Enter 列出全部）：")
        found = search(self.inv, kw)
        print(f"\n  共 {len(found)} 項：")
        print(table(found, SUMMARY_COLS))
        if found.empty:
            return
        key = ask("排序方式 1名稱 2剩量 3最近效期 4最近入庫（Enter 跳過）：")
        if key in SORT_KEYS:
            print(f"\n  依「{SORT_KEYS[key][2]}」排序：")
            print(table(sort_summary(found, key), SUMMARY_COLS))
        rid = ask("輸入編號查看每個包裝的明細與紀錄（Enter 返回）：").upper()
        if rid in set(found.reagent_id):
            r = found[found.reagent_id == rid].iloc[0]
            print(f"\n  包裝明細：{r.package_detail or '（目前沒有在庫包裝）'}")
            print("\n  【各包裝（依先進先出排序）】")
            self.show_bottles(rid)
            print("\n  【最近紀錄】")
            print(table(self.inv.history(rid, 5), LOG_COLS))

    # 2 領用
    def use(self):
        r = self.pick_reagent()
        if r is None:
            return
        rid = r.reagent_id
        b = self.show_bottles(rid)
        if b.empty:
            print("  目前沒有在庫的包裝，請先入庫。")
            return
        pick = self.inv.suggest_bottle(rid)
        if pick is None:
            print("  所有在庫的包裝都已過期，請確認是否還能使用並處理過期試劑。")
            return
        c = pick.container
        print(f"\n  ▶ 建議使用 #{pick.bottle_no}（{c}，最早到期且未過期，效期 {pick.expiry_date}）")
        choice = ask(f"使用量（{r.unit}；輸入 a＝此{c}整{c}用完；輸入 #序號 可改用其他{c}）：")
        bottle_id = pick.bottle_id
        if choice.startswith("#"):
            no = choice[1:]
            hit = b[b.bottle_no.astype(str) == no]
            if hit.empty:
                print("  沒有這個序號。")
                return
            bottle_id = hit.iloc[0].bottle_id
            c = hit.iloc[0].container
            choice = ask(f"使用量（{r.unit}；a＝整{c}用完）：")
        if choice.lower() == "a":
            res = self.inv.use_up(rid, bottle_id, self.user)
        else:
            res = self.inv.use(rid, choice, self.user, bottle_id)
        print(f"\n  ✔ 已登錄：{res.name} #{res.bottle_no} 使用 {res.used:g} {res.unit}，"
              f"此{c}剩 {res.bottle_remaining:g} {res.unit}")
        print(f"  ✔ 可用總量：{res.total_before:g} → {res.total_after:g} {res.unit}"
              f"（安全量 {res.safety_stock:g} {res.unit}）")
        if res.crossed_below_safety:
            print("  ⚠ 已低於安全庫存量，自動寄出補貨提醒……")
            low = self.inv.low_stock()
            subject, body = low_stock_message(low[low.reagent_id == rid], self.inv.today)
            print("  " + self._describe(self.notifier.send(subject, body)))

    # 3 入庫
    def stock_in(self):
        r = self.pick_reagent()
        if r is None:
            return
        self._stock_in(r.reagent_id, r["name"], r.unit)

    def _stock_in(self, rid: str, name: str, unit: str):
        # 第五次試用回饋：先問「這次拿到什麼」，再問「要不要換成小包裝」，前後分清楚
        last = self.inv.get_reagent(rid).container
        choices = ([unit] if can_stock_whole(unit) else []) + [x for x in CONTAINERS if x != unit]
        default = last if last in choices else choices[0]
        print("  【① 這次拿到的貨】")
        gc = ask(f"這次拿到的貨品單位（{'／'.join(choices)}；直接 Enter＝{default}）：") or default
        gn = ask(f"這次總共拿到幾{gc}：")
        ge = None if gc == unit else ask(f"每{gc}有多少 {unit}：")
        default_exp = (self.inv.today + timedelta(days=365)).isoformat()
        while True:  # 效期當場檢查，不要等到確認入庫才發現打錯
            exp = ask(f"效期（YYYY-MM-DD；直接 Enter＝{default_exp}）：") or default_exp
            try:
                parse_date(exp)
                break
            except InventoryError as e:
                print(f"  ✘ {e}")
        ic = inn = ie = None
        if gc != unit:
            print("  【② 存放前，要不要換成小包裝？】例如 1 瓶 500 mL 換成 10 管 × 每管 50 mL")
            if ask("  1 不用，照拿到的樣子存放  2 要，換成小包裝（直接 Enter＝1）：") == "2":
                into = list(CONTAINERS)
                d2 = "管" if "管" in into else into[0]
                ic = ask(f"換成什麼包裝（{'／'.join(into)}；直接 Enter＝{d2}）：") or d2
                inn = ask(f"總共換成幾{ic}：")
                ie = None if ic == unit else ask(f"每{ic}有多少 {unit}：")
        packs, how, total = self.inv.plan_receive(rid, gc, gn, ge, ic, inn, ie)
        start = self.inv.next_no(rid)
        print(f"\n  將入庫「{name}」：{how}，序號 {no_range(start, start + len(packs) - 1)}")
        if ask("確認入庫？(y/n)：").lower() != "y":
            print("  已取消。")
            return
        self.inv.receive(rid, gc, gn, ge, exp, self.user, into_container=ic, into_n=inn, into_each=ie)
        print(f"\n  ✔ 已入庫「{name}」：{self.inv.history(rid, 1).iloc[0].note}。請在每個包裝貼上對應號碼。")
        print(f"  ✔ 可用總量：{self.inv.total_stock(rid):g} {unit}")

    # 4 新增
    def add(self):
        name = ask("試劑名稱：")
        print(f"  單位（數量與安全量都用這個單位）\n"
              f"    容量／重量（入庫時填每個包裝有多少）：{'、'.join(MEASURE_CHOICES)}\n"
              f"    以個計（入庫時可直接填拿到幾個）　　：{'、'.join(COUNT_CHOICES)}\n"
              f"    清單沒有的單位也可以直接輸入")
        unit = ask("單位：")
        safety = ask(f"安全庫存量（單位 {unit}；低於此數量就提醒）：")
        loc = ask("存放位置（例如 -20°C 冰箱 A 層）：")
        cat = ask("類別（可空白）：")
        vendor = ask("廠商（可空白）：")
        rid = self.inv.add_reagent(name, unit, safety, loc, cat, vendor, self.user)
        unit = self.inv.get_reagent(rid).unit  # 容量單位寫法已統一（例如 ml → mL）
        print(f"  ✔ 已新增 {rid}「{name}」，單位 {unit}。")
        if ask("要現在入庫嗎？(y/n)：").lower() == "y":
            self._stock_in(rid, name, unit)

    # 5 刪除
    def remove(self):
        r = self.pick_reagent()
        if r is None:
            return
        if ask(f"確定刪除「{r['name']}」？刪除後不再顯示，但保留歷史紀錄 (y/n)：").lower() == "y":
            self.inv.deactivate_reagent(r.reagent_id, self.user)
            print("  ✔ 已刪除。")
        else:
            print("  已取消。")

    # 9 撤銷領用
    def undo(self):
        recent = self.inv.recent_uses(10)
        print("\n  【最近的領用紀錄】（最新在上；已撤銷的不顯示）")
        r = recent.assign(no=["#" + str(int(n)) if str(n) != "nan" else "" for n in recent.bottle_no])
        print(table(r, {"log_id": "紀錄編號", "time": "時間", "user": "操作者", "name": "試劑名稱",
                        "no": "序號", "qty_text": "用量"}))
        if recent.empty:
            return
        log_id = ask("輸入要撤銷的紀錄編號（例如 L00012，Enter 取消）：").upper()
        if not log_id:
            print("  已取消。")
            return
        if ask(f"確定撤銷 {log_id}？用量會加回原本的包裝 (y/n)：").lower() != "y":
            print("  已取消。")
            return
        res = self.inv.undo_use(log_id, self.user)
        print(f"  ✔ 已撤銷 {res.log_id}：{res.name} #{res.bottle_no} 加回 {res.qty:g} {res.unit}，"
              f"此{res.container}現在剩 {res.bottle_remaining:g} {res.unit}；可用總量 {res.total_after:g} {res.unit}")

    # 11 撤銷入庫（第二次試用回饋：入庫數量輸錯時要能改）
    def undo_stock_in(self):
        recent = self.inv.recent_stock_ins(10)
        print("\n  【最近的入庫紀錄】（最新在上；已撤銷的不顯示）")
        print(table(recent, {"log_id": "紀錄編號", "time": "時間", "user": "操作者", "name": "試劑名稱",
                             "note": "入庫內容", "undo_text": "可否撤銷"}))
        if recent.empty:
            return
        log_id = ask("輸入要撤銷的紀錄編號（例如 L00012，Enter 取消）：").upper()
        if not log_id:
            print("  已取消。")
            return
        if ask(f"確定撤銷 {log_id}？這批包裝會從庫存移除 (y/n)：").lower() != "y":
            print("  已取消。")
            return
        res = self.inv.undo_stock_in(log_id, self.user)
        nos = f"#{res.first_no}" if res.first_no == res.last_no else f"#{res.first_no}～#{res.last_no}"
        print(f"  ✔ 已撤銷 {res.log_id}：「{res.name}」移除 {res.packages}（{nos}{'' if res.container == res.unit else f'，共 {res.qty:g} {res.unit}'}）；"
              f"可用總量 {res.total_after:g} {res.unit}。請用選單 3 重新入庫正確的數量。")

    # 12 全部清空（第五次試用回饋）
    def clear_all(self):
        n_items, n_logs = len(self.inv.summary()), len(self.inv.storage.load("usage_log"))
        print(f"  ⚠ 會刪除全部 {n_items} 個品項、所有包裝和 {n_logs} 筆操作紀錄。"
              "清空前會自動備份到資料夾裡的 backup/清空前_日期時間/。")
        if ask("確定要清空請輸入「全部清空」（其他輸入＝取消）：") != "全部清空":
            print("  已取消。")
            return
        folder = Path(self.inv.clear_all(self.user))
        print(f"  ✔ 已清空全部資料；清空前的資料備份在 backup/{folder.name}/。可用選單 4 開始新增品項。")

    # 10 編輯品項
    def edit(self):
        r = self.pick_reagent()
        if r is None:
            return
        print("  每一項直接 Enter＝不修改。")
        changes = {}
        for key, label in [("name", "名稱"), ("safety_stock", f"安全庫存量（{r.unit}）"), ("location", "存放位置"),
                           ("unit", "單位"), ("category", "類別"), ("vendor", "廠商")]:
            cur = f"{r[key]:g}" if key == "safety_stock" else r[key]
            changes[key] = ask(f"{label}［目前：{cur or '（空白）'}］：")
        diff = self.inv.edit_reagent(r.reagent_id, self.user, **changes)
        for k, (a, b) in diff.items():
            u = f" {r.unit}" if k == "safety_stock" else ""
            print(f"  ✔ {k_label(k)}：{_fmt(a)} → {_fmt(b)}{u}")

    # 6 提醒清單
    def alerts(self, interactive: bool = True):
        low, exp = self.inv.low_stock(), self.inv.expiring()
        print(f"\n  【低於安全庫存】{len(low)} 項")
        print(table(low, {"reagent_id": "編號", "name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                          "packages": "在庫包裝", "location": "存放位置", "flag": "狀態"}))
        print(f"\n  【{EXPIRY_WARNING_DAYS} 天內到期或已過期】{len(exp)} 件")
        e = exp.assign(no=["#" + str(n) for n in exp.bottle_no],
                       note=["已過期" if d < 0 else "" for d in exp.days_left]) if len(exp) else exp
        print(table(e, {"name": "試劑名稱", "no": "序號", "remaining_text": "剩量",
                        "expiry_date": "效期", "days_left": "剩餘天數", "note": "備註"}))
        if interactive and (len(low) or len(exp)) and ask("\n要寄出提醒信嗎？(y/n)：").lower() == "y":
            self.send_alerts(low, exp)

    def send_alerts(self, low=None, exp=None):
        for label, result in send_alerts(self.inv, self.notifier):
            print(f"  {label}：" + self._describe(result))

    # 7 統計
    def report_stats(self):
        st = stats(self.inv)
        for k, v in st.items():
            if isinstance(v, dict):
                v = "、".join(f"{c or '未分類'} {n}" for c, n in v.items())
            print(f"  {k}：{v}")
        p = plot_stock(self.inv, OUTPUT_DIR / f"庫存圖表_{self.inv.today:%Y%m%d}.png")
        print(f"  ✔ 庫存圖表已存到 {rel(p)}")

    # 8 匯出
    def export(self):
        p1 = export_report(self.inv, OUTPUT_DIR / f"庫存報表_{self.inv.today:%Y%m%d}.csv")
        p2 = export_bottles(self.inv, OUTPUT_DIR / f"包裝明細_{self.inv.today:%Y%m%d}.csv")
        print(f"  ✔ 已匯出：{rel(p1)}\n  ✔ 已匯出：{rel(p2)}\n  （可直接用 Excel 開啟）")

    @staticmethod
    def _describe(result: str) -> str:
        if result == "sent":
            return "✔ 已寄出電子郵件"
        if result.startswith("dry-run"):
            return f"（測試模式，未設定寄件帳號）信件內容已存到 {rel(result.split(': ', 1)[1])}"
        return f"✘ 寄送失敗 {result.split(': ', 1)[1]}，請檢查網路或 config.ini"

    def daily_check(self, state_file: Path):
        """每天第一次開啟程式時，若有低庫存或到期品項，自動寄一封每日摘要。"""
        low, exp = self.inv.low_stock(), self.inv.expiring()
        if not (len(low) or len(exp)):
            return
        print(f"  ⚠ 提醒：{len(low)} 項低於安全庫存、{len(exp)} 件 {EXPIRY_WARNING_DAYS} 天內到期或已過期（選單 6 查看）")
        results = daily_reminder(self.inv, self.notifier, state_file)
        if results:
            print("  今日第一次開啟，自動寄出每日提醒：")
            for label, result in results:
                print(f"  {label}：" + self._describe(result))

MENU = """
{line}
 LabStock 實驗室試劑庫存管理    操作者：{user}    日期：{today}
{line}
 1. 查詢／搜尋試劑            6. 低庫存與到期清單／寄提醒
 2. 領用試劑（扣量）          7. 庫存統計與圖表
 3. 入庫（自動編序號）        8. 匯出庫存報表（CSV）
 4. 新增試劑品項              9. 撤銷領用紀錄
 5. 刪除試劑品項             10. 編輯試劑品項
 0. 離開                     11. 撤銷入庫紀錄
                             12. 全部清空（重新開始）
{line}"""


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="LabStock 實驗室試劑庫存管理")
    ap.add_argument("--data", default=str(DEFAULT_DATA_DIR), help="資料夾位置（預設 data/lab）")
    ap.add_argument("--load-sample", action="store_true", help="把範例資料複製到資料夾（會覆蓋）")
    ap.add_argument("--today", help="指定今天日期 YYYY-MM-DD（示範與測試用）")
    args = ap.parse_args(argv)

    data_dir = Path(args.data)
    today = parse_date(args.today) if args.today else date.today()
    if args.load_sample:
        load_sample(data_dir, today)
        print(f"已載入範例資料到 {data_dir}（日期已平移到 {today}）")

    inv = Inventory(Storage(data_dir), today)
    notifier = Notifier(load_email_settings(), data_dir / "outbox")

    for stream in (sys.stdout, sys.stderr):  # Windows 主控台遇到無法顯示的符號時以 ? 取代，不會當掉
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    print(f"LabStock v{__version__}")
    user = ask("請輸入你的名字（記錄操作者用）：") or "未填"
    app = App(inv, notifier, user)
    app.daily_check(data_dir / "notify_state.txt")

    actions = {"1": app.query, "2": app.use, "3": app.stock_in, "4": app.add, "5": app.remove,
               "6": app.alerts, "7": app.report_stats, "8": app.export, "9": app.undo, "10": app.edit,
               "11": app.undo_stock_in, "12": app.clear_all}
    while True:
        print(MENU.format(line=LINE, user=user, today=today))
        try:
            choice = ask("請選擇功能：")
        except EOFError:
            break
        if choice == "0":
            print("再見！")
            break
        fn = actions.get(choice)
        if fn is None:
            print("  請輸入 0～12。")
            continue
        try:
            fn()
        except InventoryError as e:
            print(f"  ✘ {e}")
        except EOFError:
            break
