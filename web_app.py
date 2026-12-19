"""LabStock 網頁版（本地網頁）。

啟動：streamlit run web_app.py
      同一網路的其他電腦可用瀏覽器開啟 http://<這台電腦的 IP>:8501
示範：streamlit run web_app.py -- --data data/demo --load-sample
      （範例資料的日期會自動平移到今天；要重現報告截圖可加 --today 2026-11-27）

網頁版只是另一個「介面層」：所有計算都呼叫 labstock 套件裡的同一組函式，
所以文字選單與網頁看到的是同一份資料、同一套規則。
"""
from __future__ import annotations

import argparse
import html
import io
import sys
import uuid
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from labstock import __version__
from labstock.config import DEFAULT_DATA_DIR, EXPIRY_WARNING_DAYS, load_email_settings
from labstock.export import report_frame
from labstock.inventory import (CONTAINERS, COUNT_CHOICES, MEASURE_CHOICES, Inventory, InventoryError,
                                can_stock_whole, no_range, package_text, parse_date, q)
from labstock.notifier import Notifier, daily_reminder, low_stock_message, send_alerts
from labstock.search import SORT_KEYS, search, sort_summary, stats, stock_figure
from labstock.storage import Storage, load_sample

st.set_page_config(page_title="LabStock 實驗室試劑庫存", page_icon="🧪", layout="wide")


# ---------- 啟動參數與共用物件 ----------
@st.cache_resource
def setup(argv: tuple[str, ...]):
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA_DIR))
    ap.add_argument("--load-sample", action="store_true")
    ap.add_argument("--today")
    args, _ = ap.parse_known_args(list(argv))
    data_dir = Path(args.data)
    fixed = parse_date(args.today) if args.today else None
    if args.load_sample:
        load_sample(data_dir, fixed or date.today())
    return data_dir, fixed


DATA_DIR, FIXED_TODAY = setup(tuple(sys.argv[1:]))
# 沒有指定 --today 時，每次操作都重新取當天日期：網頁開著過了午夜，日期也會跟著換
inv = Inventory(Storage(DATA_DIR), FIXED_TODAY or date.today())
notifier = Notifier(load_email_settings(), DATA_DIR / "outbox")

# 數量一律和單位寫在同一格（例如「318 mL」），安全量也標單位（試用回饋）
SUMMARY_COLS = {"reagent_id": "編號", "name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                "packages": "在庫包裝", "package_detail": "包裝明細",
                "nearest_expiry": "最近效期", "location": "存放位置", "flag": "狀態"}
LOG_COLS = {"time": "時間", "user": "操作者", "action": "動作", "qty_text": "數量", "note": "備註"}


WRAP_COLS = {"試劑名稱", "備註", "存放位置"}
PHRASE_COLS = {"包裝明細": "、", "入庫內容": "，", "可否撤銷": "："}
TABLE_CSS = """<style>
.ls-wrap {overflow-x:auto; margin-bottom:1rem}
.ls-table {border-collapse:collapse; width:100%; font-size:0.95rem}
.ls-table th {background:#F7F8FA; color:#555; font-weight:500; text-align:left;
              padding:6px 10px; border-bottom:1px solid #DDD; white-space:nowrap}
.ls-table td {padding:6px 10px; border-bottom:1px solid #EEE; white-space:nowrap; vertical-align:top}
.ls-table .nb {white-space:nowrap}
</style>"""


def show_table(df: pd.DataFrame, cols: dict[str, str], flag_col: str | None = None):
    if df.empty:
        st.info("沒有資料")
        return
    view = df[list(cols)].rename(columns=cols)

    def color(row):
        text = str(row.get(cols.get(flag_col, ""), "")) if flag_col else ""
        if "低庫存" in text or "缺貨" in text or "已過期" in text:
            return ["background-color: #FCE8E6; color: #A50E0E"] * len(row)
        if "有過期" in text or "即將到期" in text:
            return ["background-color: #FEF7E0; color: #7A4F01"] * len(row)
        return [""] * len(row)

    fmt = {c: (lambda v: f"{v:g}") for c in view.columns if pd.api.types.is_float_dtype(view[c])}
    # 自己產生 HTML 表格：數量、日期等短欄位不換行，名稱、明細、備註等長文字自動換行，
    # 整張表不會把字截斷（試用回饋：字被遮住）
    tid = f"t{uuid.uuid4().hex[:8]}"  # 每張表自己的 class，換行設定不會影響同頁其他表格
    css = ""
    for i, c in enumerate(view.columns):
        if c in PHRASE_COLS:  # 只在「、」「，」之後換行，不把「每瓶 500 mL 有 2 瓶」「序號 #1～#2」拆開
            sep = PHRASE_COLS[c]
            view[c] = [sep.join(f"<span class='nb'>{html.escape(x)}</span>" for x in str(v).split(sep))
                       for v in view[c]]
            css += f".{tid} td:nth-child({i + 1}){{white-space:normal;min-width:9em}}"
        elif c in WRAP_COLS:
            css += f".{tid} td:nth-child({i + 1}){{white-space:normal;min-width:8em}}"
    styler = (view.style.apply(color, axis=1).format(fmt).hide(axis="index")
              .set_table_attributes(f'class="ls-table {tid}"'))
    st.markdown(f"<style>{css}</style><div class='ls-wrap'>{styler.to_html()}</div>", unsafe_allow_html=True)


def describe(result: str) -> str:
    if result == "sent":
        return "已寄出電子郵件"
    if result.startswith("dry-run"):
        return "測試模式（尚未設定寄件帳號），信件內容已存到 outbox/"
    return "寄送失敗，信件已存到 outbox/，請檢查網路或 config.ini"


def reagent_picker(label: str, key: str) -> pd.Series | None:
    s = inv.summary()
    if s.empty:
        st.warning("目前沒有任何試劑，請先到「品項管理」新增。")
        return None
    options = {f"{r.reagent_id}｜{r['name']}（{r.location or '未填位置'}）": r.reagent_id for _, r in s.iterrows()}
    choice = st.selectbox(label, list(options), key=key, help="可直接打字搜尋")
    return s[s.reagent_id == options[choice]].iloc[0]


def flash(kind: str, msg: str) -> None:
    """操作成功後先記下訊息、重新整理頁面，讓表格與數字顯示最新狀態，再把訊息顯示出來。"""
    st.session_state.setdefault("flash", []).append((kind, msg))


def show_flash() -> None:
    for kind, msg in st.session_state.pop("flash", []):
        getattr(st, kind)(msg)


OTHER_UNIT = "其他（自行輸入）"


def unit_label(u: str) -> str:
    if u == OTHER_UNIT:
        return u
    return f"{u} — 容量／重量" if u in MEASURE_CHOICES else f"{u} — 以個計"


def unit_field(col_sel, col_other, label: str, key: str, current: str | None = None) -> str:
    """單位下拉選單（第三次試用回饋）：容量／重量單位與以個計的單位分開列出；
    清單沒有的單位選「其他」再自行輸入。回傳選好的單位，沒選回傳空字串。"""
    options = MEASURE_CHOICES + COUNT_CHOICES + [OTHER_UNIT]
    if current is not None and current not in options:
        options.insert(-1, current)
    pick = col_sel.selectbox(label, options, index=options.index(current) if current is not None else None,
                             format_func=unit_label, placeholder="請選擇單位", key=key)
    other = col_other.text_input("其他單位（選「其他」才填）", key=key + "_other", placeholder="例如 rxn、cm")
    return other.strip() if pick == OTHER_UNIT else (pick or "")


def need_user() -> bool:
    if not st.session_state.get("user"):
        st.warning("請先在左側輸入你的名字（記錄是誰操作）。")
        return True
    return False


# ---------- 側邊欄 ----------
with st.sidebar:
    st.title("🧪 LabStock")
    st.caption(f"實驗室試劑庫存管理 v{__version__}")
    st.text_input("操作者名字", key="user", placeholder="例如：小林")
    page = st.radio("功能", ["總覽", "查詢", "領用", "撤銷領用", "入庫", "品項管理", "提醒清單", "統計與匯出"])
    st.divider()
    st.caption(f"今天：{inv.today}")
    st.caption(f"資料夾：{DATA_DIR.name}/")

# 每天第一次開啟時自動寄每日提醒（整個伺服器每天一次）
if "daily_checked" not in st.session_state:
    st.session_state.daily_checked = True
    results = daily_reminder(inv, notifier, DATA_DIR / "notify_state.txt")
    if results:
        st.toast("今日第一次開啟，已自動寄出每日提醒：" + "、".join(f"{a}（{describe(b)}）" for a, b in results))

st.markdown(TABLE_CSS, unsafe_allow_html=True)
user = st.session_state.get("user", "").strip()
low, exp = inv.low_stock(), inv.expiring()
show_flash()

# ---------- 各頁面 ----------
if page == "總覽":
    st.header("庫存總覽")
    if len(low) or len(exp):
        st.error(f"⚠ {len(low)} 項低於安全庫存、{len(exp)} 件 {EXPIRY_WARNING_DAYS} 天內到期或已過期，請到「提醒清單」查看。")
    stt = stats(inv)
    c = st.columns(5)
    c[0].metric("品項數", stt["品項數"])
    c[1].metric("正常", stt["正常品項"])
    c[2].metric("低庫存", stt["低庫存品項"])
    c[3].metric("缺貨", stt["缺貨品項"])
    c[4].metric("30 天內到期", stt["30 天內到期（含已過期）件數"])
    left, right = st.columns([1, 1])
    with left:
        st.subheader("各試劑庫存狀態")
        if inv.summary().empty:
            st.info("目前沒有任何品項，請先到「品項管理」新增。")
        else:
            st.pyplot(stock_figure(inv), use_container_width=True)
    with right:
        st.subheader("需要注意")
        show_table(low, {"name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                         "packages": "在庫包裝", "flag": "狀態"}, "flag")
        if len(exp):
            e = exp.assign(note=["已過期" if d < 0 else "即將到期" for d in exp.days_left],
                           no=["#" + str(int(n)) for n in exp.bottle_no])
            show_table(e, {"name": "試劑名稱", "no": "序號", "expiry_date": "效期", "days_left": "剩餘天數",
                           "note": "備註"}, "note")
    st.subheader("全部品項")
    show_table(inv.summary(), {"name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                               "packages": "在庫包裝", "package_detail": "包裝明細",
                               "location": "存放位置", "flag": "狀態"}, "flag")

elif page == "查詢":
    st.header("查詢／搜尋試劑")
    a, b = st.columns([3, 2])
    kw = a.text_input("關鍵字（名稱、類別、存放位置、廠商；空白＝全部）", placeholder="例如：taq、冰箱、耗材")
    sort_key = b.selectbox("排序", list(SORT_KEYS), format_func=lambda k: SORT_KEYS[k][2])
    found = sort_summary(search(inv, kw), sort_key)
    st.caption(f"共 {len(found)} 項")
    show_table(found, SUMMARY_COLS, "flag")
    if not found.empty:
        rid = st.selectbox("查看明細", found.reagent_id, format_func=lambda r: f"{r}｜{found.set_index('reagent_id').loc[r, 'name']}")
        st.subheader("各包裝（依先進先出排序）")
        bt = inv.bottles_of(rid)
        bt = bt.assign(no=["#" + str(n) for n in bt.bottle_no],
                       note=["已過期" if d < 0 else ("即將到期" if d <= EXPIRY_WARNING_DAYS else "") for d in bt.days_left])
        show_table(bt, {"no": "序號", "container": "包裝", "size_text": "原始容量", "remaining_text": "剩量",
                        "expiry_date": "效期", "days_left": "剩餘天數", "note": "備註"}, "note")
        st.subheader("最近紀錄")
        show_table(inv.history(rid, 8), LOG_COLS)

elif page == "領用":
    st.header("領用試劑（扣量）")
    r = reagent_picker("要領用的試劑", "use_pick")
    if r is not None:
        bt = inv.bottles_of(r.reagent_id)
        pick = inv.suggest_bottle(r.reagent_id)
        if bt.empty:
            st.warning("目前沒有在庫的包裝，請先入庫。")
        elif pick is None:
            st.error("所有在庫的包裝都已過期，請確認是否還能使用並處理過期試劑。")
        else:
            c = pick.container
            st.info(f"▶ 建議使用 **#{pick.bottle_no}**（{c}，最早到期且未過期，效期 {pick.expiry_date}，剩 {pick.remaining_text}）")
            usable = bt[bt.days_left >= 0].set_index("bottle_no")
            with st.form("use_form"):
                no = st.selectbox("使用哪一個包裝（序號）", list(usable.index),
                                  format_func=lambda n: f"#{n}（{usable.loc[n, 'container']}，剩 {usable.loc[n, 'remaining_text']}，效期 {usable.loc[n, 'expiry_date']}）")
                qty = st.number_input(f"使用量（{r.unit}）", min_value=0.0, step=1.0, format="%g")
                all_used = st.checkbox("這個包裝已整個用完（忽略上面的使用量）")
                ok = st.form_submit_button("登錄領用", type="primary")
            if ok and not need_user():
                bid = usable.loc[no, "bottle_id"]
                try:
                    res = inv.use_up(r.reagent_id, bid, user) if all_used else inv.use(r.reagent_id, qty, user, bid)
                    c = res.container
                    flash("success", f"已登錄：{res.name} #{res.bottle_no} 使用 {res.used:g} {res.unit}，此{c}剩 "
                          f"{res.bottle_remaining:g} {res.unit}；可用總量 {res.total_before:g} → {res.total_after:g} "
                          f"{res.unit}（安全量 {res.safety_stock:g} {res.unit}）")
                    if res.crossed_below_safety:
                        l2 = inv.low_stock()
                        result = notifier.send(*low_stock_message(l2[l2.reagent_id == r.reagent_id], inv.today))
                        flash("warning", f"⚠ 已低於安全庫存量，自動寄出補貨提醒：{describe(result)}")
                    st.rerun()
                except InventoryError as e:
                    st.error(str(e))

elif page == "撤銷領用":
    st.header("撤銷領用紀錄")
    st.caption("登錄錯誤時使用：用量會加回原本的包裝，並留下一筆「撤銷領用」紀錄。入庫輸入錯誤請到「入庫」頁下方撤銷。")
    only_me = st.checkbox("只看我的紀錄", value=False)
    recent = inv.recent_uses(15, user if only_me and user else None)
    recent = recent.assign(no=["#" + str(int(n)) for n in recent.bottle_no]) if len(recent) else recent
    show_table(recent, {"log_id": "紀錄編號", "time": "時間", "user": "操作者", "name": "試劑名稱",
                        "no": "序號", "qty_text": "用量"})
    if len(recent):
        with st.form("undo_form"):
            lid = st.selectbox("要撤銷的紀錄", recent.log_id, format_func=lambda l: (
                lambda x: f"{l}｜{x['time']} {x['user']} {x['name']} {x['no']} 用 {x['qty_text']}")(
                recent.set_index('log_id').loc[l]))
            sure = st.checkbox("我確定要撤銷這筆紀錄")
            ok = st.form_submit_button("撤銷", type="primary")
        if ok and not need_user():
            if not sure:
                st.warning("請先勾選確認。")
            else:
                try:
                    res = inv.undo_use(lid, user)
                    flash("success", f"已撤銷 {res.log_id}：{res.name} #{res.bottle_no} 加回 {res.qty:g} {res.unit}，"
                          f"此{res.container}現在剩 {res.bottle_remaining:g} {res.unit}；可用總量 {res.total_after:g} {res.unit}")
                    st.rerun()
                except InventoryError as e:
                    st.error(str(e))

elif page == "入庫":
    st.header("入庫")
    st.caption("先填「這次拿到的貨」，再決定要不要換成小包裝（例如 1 瓶 500 mL 換成 10 管 × 每管 50 mL）。"
               "每個包裝都會自動編序號，下方會先顯示將入庫的內容，確認無誤再按「確認入庫」。")
    r = reagent_picker("入庫的試劑", "in_pick")
    if r is not None:
        rid, unit = r.reagent_id, r.unit
        ver = st.session_state.get(f"in_ver_{rid}", 0)  # 入庫完成後加 1，表單就換成全新的空白欄位
        k = lambda name: f"in_{name}_{rid}_{ver}"  # noqa: E731  每個品項各自記住填到一半的內容
        last = inv.get_reagent(rid).container
        # 第五次試用回饋：原本只問「分裝成什麼、分裝幾管」，看不出拿到的貨和放進冰箱的包裝是哪一個。
        # 改成兩步：① 這次拿到什麼 ② 要不要換成小包裝；「分裝」一詞改成「換成」
        got_choices = ([unit] if can_stock_whole(unit) else []) + [x for x in CONTAINERS if x != unit]
        st.subheader("① 這次拿到的貨")
        a, b = st.columns(2)
        c3, d = st.columns(2)
        gc = a.selectbox("這次拿到的貨品單位", got_choices, key=k("gc"),
                         index=got_choices.index(last) if last in got_choices else 0,
                         help="拿到 2 罐就選「罐」；預設帶入這個品項上一次入庫時的單位")
        gn = b.number_input(f"這次總共拿到幾{gc}", min_value=1, max_value=200, value=1, step=1, key=k("gn"))
        if gc == unit:
            ge = 1.0
            c3.markdown(f"<div style='padding-top:2.1rem;color:#666'>以「{unit}」計：每{unit}就是 1 {unit}，不用另外填數量</div>",
                        unsafe_allow_html=True)
        else:
            ge = c3.number_input(f"每{gc}有多少 {unit}", min_value=0.0, value=None, step=1.0, format="%g",
                                 placeholder="例如 500", key=k("ge"))
        exp_d = d.date_input("效期", value=inv.today + timedelta(days=365), key=k("exp"))

        ic = inn = ie = None
        if gc != unit:
            st.subheader("② 存放前，要不要換成小包裝？")
            NO, YES = "不用，照拿到的樣子存放", "要，換成小包裝"
            conv = st.radio("要不要換成小包裝", [NO, YES], horizontal=True, key=k("conv"),
                            label_visibility="collapsed")
            if conv == YES:
                into_choices = list(CONTAINERS)  # 也可以換成同一種包裝，例如 1 管 500 μL 換成 10 管 × 50 μL
                a, b, c3 = st.columns(3)
                ic = a.selectbox("換成什麼包裝", into_choices, key=k("ic"),
                                 index=into_choices.index("管") if "管" in into_choices else 0)
                inn = b.number_input(f"總共換成幾{ic}", min_value=1, max_value=200, value=1, step=1, key=k("inn"))
                if ic == unit:
                    ie = 1.0
                    c3.markdown(f"<div style='padding-top:2.1rem;color:#666'>每{unit}就是 1 {unit}</div>",
                                unsafe_allow_html=True)
                else:
                    ie = c3.number_input(f"每{ic}有多少 {unit}", min_value=0.0, value=None, step=1.0, format="%g",
                                         placeholder="例如 50", key=k("ie"))
                st.caption(f"沒換完的量會留在原本的{gc}裡，一樣入庫並編號。")

        st.subheader("③ 確認入庫" if gc != unit else "② 確認入庫")
        plan = None
        if ge is None or (ic is not None and ie is None):
            st.info("請先填好上面的數量，這裡會顯示將入庫的內容。")
        else:
            try:
                packs, how, total = inv.plan_receive(rid, gc, gn, ge, ic, inn, ie)
                start = inv.next_no(rid)
                nos = no_range(start, start + len(packs) - 1)
                after = package_text(pd.DataFrame({"container": [c for c, _ in packs],
                                                   "initial_qty": [v for _, v in packs], "unit": unit}))[0]
                st.info(f"將入庫「{r['name']}」：{how}。\n\n"
                        f"這次共入庫 {after}{'' if after == q(total, unit) else f'（合計 {q(total, unit)}）'}，"
                        f"序號 {nos}，請在每個包裝貼上對應號碼。")
                plan = True
            except InventoryError as e:
                st.warning(str(e))
        if st.button("確認入庫", type="primary", disabled=plan is None, key=k("ok")) and not need_user():
            try:
                ids = inv.receive(rid, gc, gn, ge, exp_d.isoformat(), user, into_container=ic, into_n=inn, into_each=ie)
                note = inv.history(rid, 1).iloc[0].note
                flash("success", f"已入庫「{r['name']}」：{note}。請在每個包裝貼上對應號碼。"
                      f"可用總量：{q(inv.total_stock(rid), unit)}")
                st.session_state[f"in_ver_{rid}"] = ver + 1  # 清空表單，避免同一批重複入庫
                st.rerun()
            except InventoryError as e:
                st.error(str(e))

    # 入庫輸入錯誤時撤銷整批（第二次試用回饋：輸錯容量只能全部重來）
    st.divider()
    st.subheader("入庫輸入錯誤？撤銷入庫")
    st.caption("整批包裝會從庫存移除並留下「撤銷入庫」紀錄，再用上面的表單重新入庫即可（序號會沿用，標籤不用重貼）。"
               "已經有人領用的批次不能撤銷。")
    ins = inv.recent_stock_ins(10)
    show_table(ins, {"log_id": "紀錄編號", "time": "時間", "user": "操作者", "name": "試劑名稱",
                     "note": "入庫內容", "undo_text": "可否撤銷"})
    ok_ins = ins[ins.can_undo] if len(ins) else ins
    if len(ok_ins):
        with st.form("undo_in_form"):
            lid = st.selectbox("要撤銷的入庫紀錄", ok_ins.log_id, format_func=lambda l: (
                lambda x: f"{l}｜{x['time']} {x['user']} {x['name']} {x['note']}")(ok_ins.set_index("log_id").loc[l]))
            sure = st.checkbox("我確定要撤銷這批入庫")
            ok = st.form_submit_button("撤銷入庫")
        if ok and not need_user():
            if not sure:
                st.warning("請先勾選確認。")
            else:
                try:
                    res = inv.undo_stock_in(lid, user)
                    nos = f"#{res.first_no}" if res.first_no == res.last_no else f"#{res.first_no}～#{res.last_no}"
                    flash("success", f"已撤銷 {res.log_id}：「{res.name}」移除 {res.removed} {res.container}（{nos}"
                          f"{'' if res.container == res.unit else f'，共 {res.qty:g} {res.unit}'}）；可用總量 {res.total_after:g} {res.unit}。請重新入庫正確的數量。")
                    st.rerun()
                except InventoryError as e:
                    st.error(str(e))

elif page == "品項管理":
    st.header("品項管理")
    mode = st.radio("動作", ["新增品項", "編輯品項", "刪除品項", "全部清空"], horizontal=True, key="item_mode",
                    label_visibility="collapsed")
    if mode == "新增品項":
        with st.form("add_form"):
            name = st.text_input("試劑名稱 *")
            a, b = st.columns([3, 2])
            unit = unit_field(a, b, "單位 *（數量、安全量都用這個單位）", "add_unit")
            a, b, c3 = st.columns(3)
            safety = a.number_input("安全庫存量 *（單位同上；低於此數量就提醒）", min_value=0.0, step=1.0, format="%g")
            loc = b.text_input("存放位置", placeholder="-20°C 冰箱 A 層")
            cat = c3.text_input("類別", placeholder="酵素、耗材…")
            vendor = st.text_input("廠商")
            st.caption("單位分兩類：mL、g 這類容量／重量單位，入庫時要填每個包裝有多少（例如每瓶 500 mL）；"
                       "支、管、盒、片…這類以個計的單位，入庫時可以直接填拿到幾個（例如 10 支菌株）。"
                       "清單沒有的單位請選「其他」自行輸入。包裝單位（瓶、管…）在入庫時再依每批實際情況選擇。")
            ok = st.form_submit_button("新增", type="primary")
        if ok and not need_user():
            try:
                rid = inv.add_reagent(name, unit, safety, loc, cat, vendor, user)
                flash("success", f"已新增 {rid}「{name}」，可到「入庫」登錄第一批。")
                st.rerun()
            except InventoryError as e:
                st.error(str(e))
    if mode == "編輯品項":
        r = reagent_picker("要編輯的試劑", "edit_pick")
        if r is not None:
            with st.form("edit_form"):
                a, b, c3 = st.columns(3)
                v_name = a.text_input("名稱", r["name"])
                v_safety = b.number_input(f"安全庫存量（{r.unit}）", min_value=0.0, value=float(r.safety_stock), step=1.0, format="%g")
                v_loc = c3.text_input("存放位置", r.location)
                a, b = st.columns([3, 2])
                v_unit = unit_field(a, b, "單位（有庫存時不能改）", f"edit_unit_{r.reagent_id}", r.unit)
                v_cat = st.text_input("類別", r.category)
                v_vendor = st.text_input("廠商", r.vendor)
                ok = st.form_submit_button("儲存修改", type="primary")
            if ok and not need_user():
                try:
                    diff = inv.edit_reagent(r.reagent_id, user, name=v_name, safety_stock=v_safety, location=v_loc,
                                            unit=v_unit, category=v_cat, vendor=v_vendor)
                    from labstock.inventory import EDITABLE
                    flash("success", "已修改：" + "；".join(
                        f"{EDITABLE[k]} {a:g} → {b:g} {r.unit}" if k == "safety_stock" else f"{EDITABLE[k]} {a} → {b}"
                        for k, (a, b) in diff.items()))
                    st.rerun()
                except InventoryError as e:
                    st.error(str(e))
    if mode == "刪除品項":
        r = reagent_picker("要刪除的試劑", "del_pick")
        if r is not None:
            st.caption("刪除＝停用：清單不再顯示，但保留所有歷史紀錄。")
            sure = st.checkbox(f"我確定要刪除「{r['name']}」")
            if st.button("刪除", type="primary", disabled=not sure) and not need_user():
                inv.deactivate_reagent(r.reagent_id, user)
                flash("success", f"已刪除「{r['name']}」（歷史紀錄保留）。")
                st.rerun()
    if mode == "全部清空":
        # 第五次試用回饋：試用完範例資料後，要能一次清空、重新輸入實驗室的實際品項
        n_items = len(inv.summary())
        n_logs = len(inv.storage.load("usage_log"))
        if n_items == 0 and inv.storage.load("bottles").empty:
            st.info("目前沒有任何品項，不需要清空。可以到「新增品項」開始輸入。")
        else:
            st.warning(f"會刪除全部 {n_items} 個品項、所有包裝和 {n_logs} 筆操作紀錄，清空後畫面上就沒有任何資料。")
            st.caption("清空前會自動把整份資料備份到資料夾裡的 backup/清空前_日期時間/，按錯時可以請負責人把備份檔複製回來。"
                       "用範例資料示範時（--load-sample），重新啟動網頁會再載入一次範例資料。")
            ver = st.session_state.get("clear_ver", 0)
            word = st.text_input("請輸入「全部清空」四個字確認", key=f"clear_word_{ver}")
            if st.button("全部清空", type="primary", disabled=word.strip() != "全部清空") and not need_user():
                folder = inv.clear_all(user)
                st.session_state["clear_ver"] = ver + 1
                flash("success", f"已清空全部資料。清空前的資料備份在 {Path(folder).relative_to(DATA_DIR)}/。"
                      "可以到「新增品項」開始輸入實際品項。")
                st.rerun()

elif page == "提醒清單":
    st.header("低庫存與到期清單")
    st.subheader(f"低於安全庫存（{len(low)} 項）")
    show_table(low, {"reagent_id": "編號", "name": "試劑名稱", "total_text": "可用量", "safety_text": "安全量",
                     "packages": "在庫包裝", "location": "存放位置", "flag": "狀態"}, "flag")
    st.subheader(f"{EXPIRY_WARNING_DAYS} 天內到期或已過期（{len(exp)} 件）")
    if len(exp):
        e = exp.assign(no=["#" + str(int(n)) for n in exp.bottle_no],
                       note=["已過期" if d < 0 else "即將到期" for d in exp.days_left])
        show_table(e, {"name": "試劑名稱", "no": "序號", "remaining_text": "剩量",
                       "expiry_date": "效期", "days_left": "剩餘天數", "note": "備註"}, "note")
    else:
        st.info("沒有資料")
    if (len(low) or len(exp)) and st.button("寄出提醒信給負責採購者", type="primary"):
        for label, result in send_alerts(inv, notifier):
            flash("success", f"{label}：{describe(result)}")
        st.rerun()

elif page == "統計與匯出":
    st.header("統計與匯出")
    stt = stats(inv)
    st.write("、".join(f"{k}：{v}" for k, v in stt.items() if not isinstance(v, dict)))
    st.write("各類別品項數：" + "、".join(f"{c or '未分類'} {n}" for c, n in stt["各類別品項數"].items()))
    fig = stock_figure(inv)
    st.pyplot(fig, use_container_width=True)
    png = io.BytesIO()
    fig.savefig(png, dpi=150)
    report = report_frame(inv).to_csv(index=False).encode("utf-8-sig")
    a, b = st.columns(2)
    a.download_button("下載庫存報表（CSV，Excel 可開）", report, f"庫存報表_{inv.today:%Y%m%d}.csv", "text/csv")
    b.download_button("下載庫存圖表（PNG）", png.getvalue(), f"庫存圖表_{inv.today:%Y%m%d}.png", "image/png")
