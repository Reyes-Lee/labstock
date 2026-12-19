"""核心邏輯模組：試劑管理（F1）、入庫編號（F2）、領用扣量（F3）、先進先出（F6）、
低庫存與到期判斷（供 F4 使用）。

所有對外功能都是 Inventory 類別的方法，介面層（cli.py）只呼叫這些方法，
不直接碰 CSV；資料存取全部交給 storage.Storage。
"""
from __future__ import annotations

import functools
import shutil
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pandas as pd

from .config import EXPIRY_WARNING_DAYS
from .storage import Storage

IN_STOCK = "在庫"
EMPTY = "用完"
CONTAINERS = ["瓶", "管", "盒", "包", "罐", "箱", "袋", "支"]
# 容量／重量單位：入庫時要填「每個包裝有多少」；其他單位（支、盒、片…）是以「個」計，
# 拿到的貨品單位和品項單位相同時（例如拿到 10 支菌株），每個就算 1 個，不用再填
MEASURE_UNITS = {"ml", "l", "μl", "µl", "ul", "nl", "g", "mg", "kg", "μg", "µg", "ug", "ng", "u", "ku"}
# 新增品項時可直接選的單位（第三次試用回饋：只寫「支、盒」看起來選項太少）
MEASURE_CHOICES = ["mL", "μL", "L", "g", "mg", "μg", "kg", "U"]
COUNT_CHOICES = ["支", "管", "盒", "瓶", "包", "片", "個", "組", "套", "盤", "袋", "罐", "箱", "張", "卷", "顆"]
# 容量單位的大小寫、寫法統一（ml → mL、ul → μL），避免同一單位有兩種寫法
_CANONICAL = {"ml": "mL", "l": "L", "μl": "μL", "µl": "μL", "ul": "μL", "nl": "nL", "g": "g", "mg": "mg",
              "kg": "kg", "μg": "μg", "µg": "μg", "ug": "μg", "ng": "ng", "u": "U", "ku": "kU"}
# 包裝單位不在品項資料裡修改：每次入庫時再選這次拿到的貨品單位（試用回饋後的修改）
EDITABLE = {"name": "名稱", "unit": "單位", "safety_stock": "安全庫存量",
            "location": "存放位置", "category": "類別", "vendor": "廠商"}

_LOCK = threading.RLock()


def locked(fn):
    """會寫入資料的操作一次只允許一個執行（網頁版多人同時操作時避免互相覆蓋）。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)
    return wrapper


class InventoryError(ValueError):
    """使用者輸入不合理或操作無法執行時拋出，訊息直接顯示給使用者。"""


@dataclass
class UseResult:
    reagent_id: str
    name: str
    unit: str
    bottle_id: str
    bottle_no: int
    used: float
    bottle_remaining: float
    total_before: float
    total_after: float
    safety_stock: float
    crossed_below_safety: bool  # 這次領用讓總量「剛好跌破」安全量 → 要寄提醒
    container: str = "瓶"


@dataclass
class UndoStockInResult:
    log_id: str
    reagent_id: str
    name: str
    unit: str
    removed: int          # 移除了幾個包裝
    qty: float            # 移除的總量
    first_no: int
    last_no: int
    total_after: float
    container: str = "瓶"
    packages: str = ""    # 移除的包裝，例如「10 管、1 瓶」


@dataclass
class UndoResult:
    log_id: str
    reagent_id: str
    name: str
    unit: str
    bottle_no: int
    qty: float
    bottle_remaining: float
    total_after: float
    container: str = "瓶"


def q(value: float, unit: str) -> str:
    """數量加上單位，例如 q(30, "mL") → "30 mL"。"""
    return f"{value:g} {unit}".strip()


def is_whole(container: str, size: float, unit: str) -> bool:
    """以「個」計的包裝：包裝單位就是品項單位，每個剛好 1 個（例如 1 支細菌、1 盒 KIT）。"""
    return container == unit and abs(float(size) - 1) < 1e-9


def can_stock_whole(unit: str) -> bool:
    """單位是「個數」（支、盒、片…）時，拿到的貨可以直接用這個單位計（每個 1 個）；
    mL、g 這類容量／重量單位一定要填每個包裝有多少。"""
    return unit.strip().lower() not in MEASURE_UNITS


def normalize_unit(unit: str) -> str:
    """統一容量單位寫法：normalize_unit("ml") → "mL"；個數單位（支、盒…）原樣保留。"""
    unit = str(unit).strip()
    return _CANONICAL.get(unit.lower(), unit)


def unit_kind(unit: str) -> str:
    """說明這個單位入庫時要填什麼（新增品項時的提示文字）。"""
    if can_stock_whole(unit):
        return "個數單位：入庫時直接填拿到幾個"
    return "容量／重量單位：入庫時要填每個包裝有多少"


def batch_text(n: int, container: str, size: float, unit: str) -> str:
    """一組包裝的寫法：「4 管 × 每管 25 mL」；以個計的直接寫「10 支」。
    包裝明細、入庫紀錄都用這個寫法（第五次試用回饋：統一成入庫紀錄的描述方式）。"""
    if is_whole(container, size, unit):
        return f"{n} {container}"
    return f"{n} {container} × 每{container} {q(size, unit)}"


def package_text(b: pd.DataFrame) -> tuple[str, str]:
    """把一種試劑的在庫包裝整理成兩段文字：
    ("15 管", "10 管 × 每管 10 mL、5 管 × 每管 20 mL")。b 需含 container、initial_qty 欄位與 unit 欄位。
    先寫有幾個、再寫每個有多少，看得出總共有多少（第四、五次試用回饋）；以個計的直接寫「10 支」。"""
    if b.empty:
        return "0", ""
    count = b.groupby("container", sort=False).size()
    total = "、".join(f"{n} {c}" for c, n in count.items())
    unit = b.unit.iloc[0]
    size = b.groupby(["initial_qty", "container"], sort=True).size()
    detail = "、".join(batch_text(n, c, v, unit) for (v, c), n in size.items())
    return total, detail


def no_range(a: int, b: int) -> str:
    """序號範圍：no_range(3, 12) → "#3～#12"；只有一個時 → "#3"。"""
    return f"#{a}" if a == b else f"#{a}～#{b}"


def parse_date(text: str) -> date:
    try:
        return datetime.strptime(str(text).strip(), "%Y-%m-%d").date()
    except ValueError:
        raise InventoryError(f"日期格式錯誤：「{text}」，請用 YYYY-MM-DD，例如 2027-03-31")


class Inventory:
    def __init__(self, storage: Storage, today: date | None = None):
        self.storage = storage
        self.today = today or date.today()

    # ---------- 共用 ----------
    def _tables(self):
        s = self.storage
        reagents, bottles = s.load("reagents"), s.load("bottles")
        blank = bottles.container.str.strip() == ""
        if blank.any():  # 舊資料的包裝沒有記包裝單位 → 沿用品項的預設包裝單位
            default = reagents.set_index("reagent_id").container
            bottles.loc[blank, "container"] = bottles.loc[blank, "reagent_id"].map(default).fillna("瓶")
        return reagents, bottles, s.load("usage_log")

    def _log(self, log: pd.DataFrame, user: str, action: str, reagent_id: str,
             bottle_id: str = "", qty: float = 0, note: str = "") -> pd.DataFrame:
        now = datetime.now()  # 示範時用 --today 指定日期，紀錄的日期也跟著用那一天
        row = {
            "log_id": f"L{len(log) + 1:05d}",
            "time": f"{self.today.isoformat()} {now:%H:%M}",
            "user": user or "未填", "action": action, "reagent_id": reagent_id,
            "bottle_id": bottle_id, "qty": qty, "note": note,
        }
        return pd.concat([log, pd.DataFrame([row])], ignore_index=True)

    def get_reagent(self, reagent_id: str) -> pd.Series:
        reagents = self.storage.load("reagents")
        hit = reagents[(reagents.reagent_id == reagent_id) & reagents.active]
        if hit.empty:
            raise InventoryError(f"找不到試劑編號 {reagent_id}")
        return hit.iloc[0]

    # ---------- F1 試劑資料管理 ----------
    @locked
    def add_reagent(self, name: str, unit: str, safety_stock: float, location: str = "",
                    category: str = "", vendor: str = "", user: str = "", container: str = "瓶") -> str:
        name, unit = name.strip(), normalize_unit(unit)
        if not name:
            raise InventoryError("試劑名稱不可空白")
        if not unit:
            raise InventoryError("單位不可空白（請選擇或輸入單位，例如 mL、g、支、管）")
        try:
            safety_stock = float(safety_stock)
        except (TypeError, ValueError):
            raise InventoryError("安全庫存量必須是數字")
        if safety_stock < 0:
            raise InventoryError("安全庫存量不可小於 0")
        reagents, _, log = self._tables()
        active = reagents[reagents.active]
        if (active["name"].str.lower() == name.lower()).any():
            raise InventoryError(f"已經有名為「{name}」的試劑，請改用入庫功能")
        new_id = f"R{len(reagents) + 1:03d}"
        row = {"reagent_id": new_id, "name": name, "category": category.strip(), "unit": unit,
               "container": container.strip() or "瓶",
               "location": location.strip(), "safety_stock": safety_stock,
               "vendor": vendor.strip(), "active": True,
               "created_at": self.today.isoformat()}
        reagents = pd.concat([reagents, pd.DataFrame([row])], ignore_index=True)
        self.storage.save("reagents", reagents)
        self.storage.save("usage_log", self._log(log, user, "新增品項", new_id, note=name))
        return new_id

    @locked
    def edit_reagent(self, reagent_id: str, user: str = "", **changes) -> dict:
        """修改品項資料；回傳 {欄位: (舊值, 新值)}。空字串或 None 代表不修改。"""
        old = self.get_reagent(reagent_id)
        unknown = set(changes) - set(EDITABLE)
        if unknown:
            raise InventoryError(f"不能修改的欄位：{', '.join(unknown)}")
        new = {k: (str(v).strip() if k != "safety_stock" else v) for k, v in changes.items()
               if v is not None and str(v).strip() != ""}
        if "unit" in new:
            new["unit"] = normalize_unit(new["unit"])
        if "safety_stock" in new:
            try:
                new["safety_stock"] = float(new["safety_stock"])
            except (TypeError, ValueError):
                raise InventoryError("安全庫存量必須是數字")
            if new["safety_stock"] < 0:
                raise InventoryError("安全庫存量不可小於 0")
        diff = {k: (old[k], v) for k, v in new.items() if str(old[k]) != str(v) and old[k] != v}
        if not diff:
            raise InventoryError("沒有任何修改")
        reagents, bottles, log = self._tables()
        if "name" in diff:
            others = reagents[reagents.active & (reagents.reagent_id != reagent_id)]
            if (others["name"].str.lower() == diff["name"][1].lower()).any():
                raise InventoryError(f"已經有名為「{diff['name'][1]}」的試劑")
        if "unit" in diff:
            has_stock = ((bottles.reagent_id == reagent_id) & (bottles.status == IN_STOCK)
                         & (bottles.remaining_qty > 0)).any()
            if has_stock:
                raise InventoryError("此試劑還有庫存，不能修改單位（會讓既有數量的意義改變）；"
                                     "請等用完後再改，或另建新品項")
        idx = reagents.index[reagents.reagent_id == reagent_id][0]
        for k, (_, v) in diff.items():
            reagents.at[idx, k] = v
        note = "；".join(f"{EDITABLE[k]} {a:g}→{b:g}" if k == "safety_stock" else f"{EDITABLE[k]} {a}→{b}"
                        for k, (a, b) in diff.items())
        self.storage.save("reagents", reagents)
        self.storage.save("usage_log", self._log(log, user, "編輯品項", reagent_id, note=note))
        return diff

    @locked
    def deactivate_reagent(self, reagent_id: str, user: str = "") -> None:
        """刪除品項＝停用：從清單隱藏，但保留歷史紀錄（實作時修改的需求）。"""
        reagent = self.get_reagent(reagent_id)
        reagents, _, log = self._tables()
        reagents.loc[reagents.reagent_id == reagent_id, "active"] = False
        self.storage.save("reagents", reagents)
        self.storage.save("usage_log", self._log(log, user, "刪除品項", reagent_id, note=reagent["name"]))

    # ---------- F2 入庫與序號 ----------
    def plan_receive(self, reagent_id: str, got_container: str, got_n, got_each=None,
                     into_container: str | None = None, into_n=None, into_each=None):
        """檢查入庫內容並算出要建立哪些包裝（不寫入資料；入庫頁的預覽也用這個）。
        回傳 (包裝清單 [(包裝單位, 每個的量)…], 入庫內容的文字, 拿到的總量)。"""
        reagent = self.get_reagent(reagent_id)
        unit = reagent["unit"]
        gc = (got_container or "").strip() or reagent["container"]
        got_n = self._count(got_n, gc, "拿到")
        got_each = self._size(1 if gc == unit and got_each in (None, "") else got_each, gc, unit)
        total = got_n * got_each
        packs = [(gc, got_each)] * got_n
        how = batch_text(got_n, gc, got_each, unit)
        if into_container:
            ic = into_container.strip()
            into_n = self._count(into_n, ic, "換成")
            into_each = self._size(1 if ic == unit and into_each in (None, "") else into_each, ic, unit)
            used = into_n * into_each
            if used > total + 1e-9:
                raise InventoryError(f"換成的總量 {q(used, unit)}（{batch_text(into_n, ic, into_each, unit)}）"
                                     f"比拿到的 {q(total, unit)} 還多，請確認數字")
            left = round(total - used, 9)
            packs = [(ic, into_each)] * into_n
            how = f"拿到 {how}，換成 {batch_text(into_n, ic, into_each, unit)}"
            if left > 1e-9:  # 沒換完的量留在原本的包裝，一樣入庫
                if gc == unit:
                    if abs(left - round(left)) > 1e-9:
                        raise InventoryError(f"換完剩下 {q(left, unit)}，不是整數個，請確認數字")
                    packs += [(gc, 1.0)] * int(round(left))
                    how += f"，剩下 {q(left, unit)} 不換"
                else:
                    packs += [(gc, left)]
                    how += f"，剩下的 {q(left, unit)} 留在 1 {gc}裡"
        if len(packs) > 200:
            raise InventoryError(f"這次會建立 {len(packs)} 個包裝，一次最多 200 個，請確認數字")
        return packs, how, total

    @locked
    def receive(self, reagent_id: str, got_container: str, got_n, got_each=None,
                expiry_date: str = "", user: str = "", received_date: str | None = None,
                into_container: str | None = None, into_n=None, into_each=None) -> list[str]:
        """入庫一次拿到的貨（第五次試用回饋：先寫「這次拿到什麼」，要換成小包裝時再寫「換成什麼」）。

        拿到的貨：got_n 個 got_container，每個 got_each（貨品單位和品項單位相同時每個就是 1，可不填）。
        換成小包裝（選填）：例如拿到 1 瓶 500 mL，換成 10 管 × 每管 50 mL；
        沒換完的量留在原本的包裝裡一起入庫。每個包裝自動編序號；回傳新包裝的編號。"""
        packs, how, total = self.plan_receive(reagent_id, got_container, got_n, got_each,
                                              into_container, into_n, into_each)
        reagent = self.get_reagent(reagent_id)
        gc = (got_container or "").strip() or reagent["container"]
        exp = parse_date(expiry_date)
        rec = parse_date(received_date) if received_date else self.today
        if exp < rec:
            raise InventoryError("效期早於入庫日期，請確認效期是否輸入錯誤")

        reagents, bottles, log = self._tables()
        mine = bottles[bottles.reagent_id == reagent_id]
        start = int(mine.bottle_no.max()) + 1 if not mine.empty else 1  # 序號接續編號
        rows, ids = [], []
        for i, (c, v) in enumerate(packs):
            no = start + i
            bid = f"{reagent_id}-{no:03d}"
            ids.append(bid)
            rows.append({"bottle_id": bid, "reagent_id": reagent_id, "bottle_no": no, "container": c,
                         "initial_qty": v, "remaining_qty": v,
                         "received_date": rec.isoformat(), "expiry_date": exp.isoformat(),
                         "status": IN_STOCK})
        bottles = pd.concat([bottles, pd.DataFrame(rows)], ignore_index=True)
        self.storage.save("bottles", bottles)
        if reagent["container"] != gc:  # 記住這次拿到的貨品單位，下次入庫預設帶入
            reagents.loc[reagents.reagent_id == reagent_id, "container"] = gc
            self.storage.save("reagents", reagents)
        log = self._log(log, user, "入庫", reagent_id, qty=total,
                        note=f"{how}，序號 {no_range(start, start + len(packs) - 1)}")
        self.storage.save("usage_log", log)
        return ids

    @staticmethod
    def _count(n, c: str, verb: str) -> int:
        try:
            n = float(n)
        except (TypeError, ValueError):
            raise InventoryError(f"{verb}幾{c}必須是數字")
        if n != int(n):
            raise InventoryError(f"{verb}幾{c}必須是整數")
        if n < 1:
            raise InventoryError(f"{verb}的{c}數至少要 1")
        if n > 200:
            raise InventoryError(f"一次最多 200 {c}，請確認是否輸入錯誤")
        return int(n)

    @staticmethod
    def _size(v, c: str, unit: str) -> float:
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise InventoryError(f"每{c}有多少 {unit} 必須是數字")
        if v <= 0:
            raise InventoryError(f"每{c}有多少 {unit} 必須大於 0")
        if c == unit and abs(v - 1) > 1e-9:
            # 避免「10 支 × 每支 10 支」這種看不懂的寫法（第二次試用回饋）
            raise InventoryError(f"包裝單位和品項單位都是「{c}」時，每{c}就是 1 {unit}；"
                                 f"如果一{c}裡面有好幾{unit}，請把包裝單位改成盒、包…")
        return v

    def next_no(self, reagent_id: str) -> int:
        """下一個包裝的序號（入庫前預覽用）。"""
        b = self.storage.load("bottles")
        mine = b[b.reagent_id == reagent_id]
        return int(mine.bottle_no.max()) + 1 if not mine.empty else 1

    def stock_in(self, reagent_id: str, n_bottles: int, qty_per_bottle: float,
                 expiry_date: str, user: str = "", received_date: str | None = None,
                 container: str | None = None) -> list[str]:
        """入庫 n_bottles 個 container，每個 qty_per_bottle（不換包裝）。"""
        return self.receive(reagent_id, container or "", n_bottles, qty_per_bottle, expiry_date, user,
                            received_date)

    def stock_in_whole(self, reagent_id: str, n: int, expiry_date: str, user: str = "",
                       received_date: str | None = None) -> list[str]:
        """以個計入庫：拿到 10 支細菌、1 盒 KIT 這類東西，每一個就是一個包裝、數量 1。"""
        unit = self.get_reagent(reagent_id)["unit"]
        if not can_stock_whole(unit):
            raise InventoryError(f"單位是 {unit} 的試劑要填每個包裝有多少 {unit}")
        return self.receive(reagent_id, unit, n, 1, expiry_date, user, received_date)

    # ---------- 撤銷入庫（第二次試用回饋：入庫數量輸錯時要能改） ----------
    def _undone(self, log: pd.DataFrame, action: str) -> set[str]:
        return set(log[log.action == action].note.str.extract(r"^撤銷 (L\d+)")[0].dropna())

    def _batch(self, rec: pd.Series, bottles: pd.DataFrame) -> pd.DataFrame:
        """一筆入庫紀錄對應到的包裝（由備註的「序號 #a～#b」找出）。"""
        m = pd.Series([rec.note]).str.extract(r"序號 #(\d+)(?:～#(\d+))?").iloc[0]
        if pd.isna(m[0]):
            raise InventoryError(f"{rec.log_id} 沒有序號資料，無法撤銷")
        a = int(m[0])
        b = a if pd.isna(m[1]) else int(m[1])
        return bottles[(bottles.reagent_id == rec.reagent_id) & bottles.bottle_no.between(a, b)]

    def _batch_problem(self, batch: pd.DataFrame) -> str:
        """這批包裝不能撤銷的原因；可以撤銷時回傳空字串。"""
        if batch.empty:
            return "找不到這批包裝"
        used = batch[(batch.status != IN_STOCK) | (batch.remaining_qty < batch.initial_qty - 1e-9)]
        if len(used):
            return "已有領用（" + "、".join(f"#{n}" for n in used.bottle_no) + "）"
        return ""

    def recent_stock_ins(self, limit: int = 10) -> pd.DataFrame:
        """最近的入庫紀錄（已撤銷、已刪除品項的不列出），最新的在最上面；
        can_undo＝這批包裝都還沒被領用，可以撤銷。"""
        reagents, bottles, log = self._tables()
        active = set(reagents[reagents.active].reagent_id)
        u = log[(log.action == "入庫") & ~log.log_id.isin(self._undone(log, "撤銷入庫"))
                & log.reagent_id.isin(active)]
        u = u.tail(limit).iloc[::-1].copy()
        names = reagents.set_index("reagent_id")
        u["name"] = u.reagent_id.map(names["name"])
        u["unit"] = u.reagent_id.map(names["unit"])
        u["qty_text"] = [q(a, b) for a, b in zip(u.qty, u.unit)]
        problems = []
        for _, rec in u.iterrows():
            try:
                problems.append(self._batch_problem(self._batch(rec, bottles)))
            except InventoryError as e:
                problems.append(str(e))
        u["problem"] = problems
        u["can_undo"] = [p == "" for p in problems]
        u["undo_text"] = ["可撤銷" if p == "" else f"不能撤銷：{p}" for p in problems]
        return u.reset_index(drop=True)

    @locked
    def undo_stock_in(self, log_id: str, user: str = "") -> UndoStockInResult:
        """撤銷一筆入庫：把這批包裝從庫存移除（必須都還沒被領用），留下「撤銷入庫」紀錄。
        移除後序號空出來，重新入庫時會再用同樣的號碼，已貼好的標籤不用重貼。"""
        reagents, bottles, log = self._tables()
        hit = log[log.log_id == log_id.strip().upper()]
        if hit.empty:
            raise InventoryError(f"找不到紀錄 {log_id}")
        rec = hit.iloc[0]
        if rec.action != "入庫":
            raise InventoryError(f"{rec.log_id} 是「{rec.action}」紀錄，這裡只能撤銷入庫")
        if rec.log_id in self._undone(log, "撤銷入庫"):
            raise InventoryError(f"{rec.log_id} 已經撤銷過了")
        if not reagents[(reagents.reagent_id == rec.reagent_id) & reagents.active].shape[0]:
            raise InventoryError(f"{rec.log_id} 的試劑已經被刪除，不能撤銷")
        reagent = self.get_reagent(rec.reagent_id)
        batch = self._batch(rec, bottles)
        problem = self._batch_problem(batch)
        if problem:
            raise InventoryError(f"{rec.log_id} 這批{problem}，不能撤銷；請先撤銷那幾筆領用，或用領用登錄實際用量")
        bottles = bottles.drop(batch.index)
        self.storage.save("bottles", bottles)
        nos = sorted(int(n) for n in batch.bottle_no)
        note = f"撤銷 {rec.log_id}（{rec.time} {rec.user} 入庫 {rec.note}）"
        self.storage.save("usage_log", self._log(log, user, "撤銷入庫", rec.reagent_id, "",
                                                  float(batch.initial_qty.sum()), note))
        return UndoStockInResult(rec.log_id, rec.reagent_id, reagent["name"], reagent["unit"], len(batch),
                                 float(batch.initial_qty.sum()), nos[0], nos[-1],
                                 self.total_stock(rec.reagent_id, bottles), container=batch.container.iloc[0],
                                 packages=package_text(batch.assign(unit=reagent["unit"]))[0])

    # ---------- 全部清空（第五次試用回饋） ----------
    @locked
    def clear_all(self, user: str = "") -> str:
        """清空所有品項、包裝與紀錄，重新開始（例如試用完範例資料後改輸入實際品項）。
        清空前把三個資料表整份複製到 backup/清空前_日期時間/，萬一按錯還能找回；回傳備份資料夾。"""
        s = self.storage
        folder = s.backup_dir / f"清空前_{datetime.now():%Y%m%d_%H%M%S}"
        folder.mkdir(parents=True, exist_ok=True)
        counts = []
        for table, label in (("reagents", "品項"), ("bottles", "包裝"), ("usage_log", "紀錄")):
            if s.path(table).exists():
                shutil.copy(s.path(table), folder / s.path(table).name)
            n = len(s.load(table))
            counts.append(f"{n} 筆{label}")
            s.save(table, s.load(table).iloc[0:0])
        log = self._log(s.load("usage_log"), user, "全部清空", "",
                        note=f"清空 {'、'.join(counts)}；清空前的資料備份在 backup/{folder.name}/")
        s.save("usage_log", log)
        return str(folder)

    # ---------- 查詢與先進先出 ----------
    def bottles_of(self, reagent_id: str, include_empty: bool = False) -> pd.DataFrame:
        """依先進先出排序：效期早的在前；效期相同時入庫早、瓶號小的在前。"""
        _, b, _ = self._tables()
        b = b[b.reagent_id == reagent_id]
        if not include_empty:
            b = b[(b.status == IN_STOCK) & (b.remaining_qty > 0)]
        unit = self.storage.load("reagents").set_index("reagent_id").unit.get(reagent_id, "")
        b = b.assign(days_left=[(parse_date(d) - self.today).days for d in b.expiry_date],
                     unit=unit,
                     size_text=[q(v, unit) for v in b.initial_qty],
                     remaining_text=[q(v, unit) for v in b.remaining_qty])
        return b.sort_values(["expiry_date", "received_date", "bottle_no"]).reset_index(drop=True)

    def suggest_bottle(self, reagent_id: str) -> pd.Series | None:
        """建議優先使用的瓶：最早到期且「尚未過期」的一瓶。"""
        b = self.bottles_of(reagent_id)
        usable = b[b.days_left >= 0]
        return None if usable.empty else usable.iloc[0]

    def total_stock(self, reagent_id: str, bottles: pd.DataFrame | None = None) -> float:
        """可用總量：只計算未過期、在庫的瓶（過期試劑不應算進安全庫存）。"""
        b = self.storage.load("bottles") if bottles is None else bottles
        b = b[(b.reagent_id == reagent_id) & (b.status == IN_STOCK)]
        ok = [parse_date(d) >= self.today for d in b.expiry_date]
        return float(b[ok].remaining_qty.sum()) if len(b) else 0.0

    # ---------- F3 領用扣量 ----------
    @locked
    def use(self, reagent_id: str, qty: float, user: str = "", bottle_id: str | None = None) -> UseResult:
        reagent = self.get_reagent(reagent_id)
        try:
            qty = float(qty)
        except (TypeError, ValueError):
            raise InventoryError("使用量必須是數字")
        if qty <= 0:
            raise InventoryError("使用量必須大於 0")

        if bottle_id is None:
            pick = self.suggest_bottle(reagent_id)
            if pick is None:
                raise InventoryError(f"「{reagent['name']}」沒有可用（未過期且有剩量）的包裝，請先入庫")
            bottle_id = pick.bottle_id

        reagents, bottles, log = self._tables()
        idx = bottles.index[(bottles.bottle_id == bottle_id) & (bottles.reagent_id == reagent_id)]
        if len(idx) == 0:
            raise InventoryError(f"找不到瓶號 {bottle_id}")
        i = idx[0]
        if bottles.at[i, "status"] != IN_STOCK or bottles.at[i, "remaining_qty"] <= 0:
            raise InventoryError(f"{bottle_id} 已經用完")
        remaining = float(bottles.at[i, "remaining_qty"])
        c = bottles.at[i, "container"]
        if qty > remaining + 1e-9:
            raise InventoryError(
                f"使用量 {qty:g} {reagent['unit']} 大於此{c}剩量 {remaining:g} {reagent['unit']}，"
                f"請先用完此{c}再開下一{c}，或分兩次登錄")

        before = self.total_stock(reagent_id, bottles)
        new_remaining = round(remaining - qty, 6)
        bottles.at[i, "remaining_qty"] = new_remaining
        if new_remaining <= 0:
            bottles.at[i, "status"] = EMPTY
        after = self.total_stock(reagent_id, bottles)
        self.storage.save("bottles", bottles)
        self.storage.save("usage_log", self._log(log, user, "領用", reagent_id, bottle_id, qty))

        safety = float(reagent["safety_stock"])
        return UseResult(reagent_id, reagent["name"], reagent["unit"], bottle_id,
                         int(bottles.at[i, "bottle_no"]), qty, new_remaining, before, after, safety,
                         crossed_below_safety=(before >= safety > after), container=c)

    def use_up(self, reagent_id: str, bottle_id: str, user: str = "") -> UseResult:
        """整瓶用完（瓶子空了直接標記）。"""
        b = self.bottles_of(reagent_id)
        hit = b[b.bottle_id == bottle_id]
        if hit.empty:
            raise InventoryError(f"{bottle_id} 不在可用清單中")
        return self.use(reagent_id, float(hit.iloc[0].remaining_qty), user, bottle_id)

    # ---------- 撤銷領用（實作時新增的需求：登錄錯誤要能補救） ----------
    def recent_uses(self, limit: int = 10, user: str | None = None) -> pd.DataFrame:
        """最近的領用紀錄（已撤銷的不列出），最新的在最上面。"""
        reagents, bottles, log = self._tables()
        undone = self._undone(log, "撤銷領用")
        active = set(reagents[reagents.active].reagent_id)  # 已刪除品項的紀錄不能撤銷，也不列出
        u = log[(log.action == "領用") & ~log.log_id.isin(undone) & log.reagent_id.isin(active)]
        if user:
            u = u[u.user == user]
        u = u.tail(limit).iloc[::-1].copy()
        names = reagents.set_index("reagent_id")
        u["name"] = u.reagent_id.map(names["name"])
        u["unit"] = u.reagent_id.map(names["unit"])
        u["qty_text"] = [q(a, b) for a, b in zip(u.qty, u.unit)]
        u["bottle_no"] = u.bottle_id.map(bottles.set_index("bottle_id").bottle_no)
        return u.reset_index(drop=True)

    @locked
    def undo_use(self, log_id: str, user: str = "") -> UndoResult:
        reagents, bottles, log = self._tables()
        hit = log[log.log_id == log_id.strip().upper()]
        if hit.empty:
            raise InventoryError(f"找不到紀錄 {log_id}")
        rec = hit.iloc[0]
        if rec.action != "領用":
            raise InventoryError(f"{rec.log_id} 是「{rec.action}」紀錄，只能撤銷領用")
        if (log[log.action == "撤銷領用"].note.str.startswith(f"撤銷 {rec.log_id}")).any():
            raise InventoryError(f"{rec.log_id} 已經撤銷過了")
        if not reagents[(reagents.reagent_id == rec.reagent_id) & reagents.active].shape[0]:
            raise InventoryError(f"{rec.log_id} 的試劑已經被刪除，不能撤銷")
        reagent = self.get_reagent(rec.reagent_id)
        idx = bottles.index[bottles.bottle_id == rec.bottle_id]
        if len(idx) == 0:
            raise InventoryError(f"找不到瓶 {rec.bottle_id}")
        i = idx[0]
        bottles.at[i, "remaining_qty"] = round(float(bottles.at[i, "remaining_qty"]) + float(rec.qty), 6)
        bottles.at[i, "status"] = IN_STOCK
        self.storage.save("bottles", bottles)
        note = f"撤銷 {rec.log_id}（{rec.time} {rec.user} 領用 {q(rec.qty, reagent['unit'])}）"
        self.storage.save("usage_log", self._log(log, user, "撤銷領用", rec.reagent_id, rec.bottle_id,
                                                  float(rec.qty), note))
        return UndoResult(rec.log_id, rec.reagent_id, reagent["name"], reagent["unit"],
                          int(bottles.at[i, "bottle_no"]), float(rec.qty), float(bottles.at[i, "remaining_qty"]),
                          self.total_stock(rec.reagent_id, bottles), container=bottles.at[i, "container"])

    # ---------- 彙總（供查詢、提醒、統計使用） ----------
    def summary(self) -> pd.DataFrame:
        reagents, bottles, _ = self._tables()
        rows = []
        for _, r in reagents[reagents.active].iterrows():
            b = bottles[(bottles.reagent_id == r.reagent_id) & (bottles.status == IN_STOCK)
                        & (bottles.remaining_qty > 0)]
            total = self.total_stock(r.reagent_id, bottles)
            nearest = b.expiry_date.min() if len(b) else ""
            last_in = b.received_date.max() if len(b) else ""
            if total <= 0:
                flag = "缺貨"
            elif total < r.safety_stock:
                flag = "低庫存"
            else:
                flag = "正常"
            if any(parse_date(d) < self.today for d in b.expiry_date):
                flag += "・有過期"
            packages, detail = package_text(b.assign(unit=r.unit))
            rows.append({"reagent_id": r.reagent_id, "name": r["name"], "category": r.category,
                         "unit": r.unit, "location": r.location, "vendor": r.vendor,
                         "total": total, "safety_stock": float(r.safety_stock), "bottles": len(b),
                         "total_text": q(total, r.unit), "safety_text": q(float(r.safety_stock), r.unit),
                         "packages": packages, "package_detail": detail,
                         "nearest_expiry": nearest, "last_received": last_in, "flag": flag})
        cols = ["reagent_id", "name", "category", "unit", "location", "vendor", "total",
                "safety_stock", "bottles", "total_text", "safety_text", "packages", "package_detail",
                "nearest_expiry", "last_received", "flag"]
        return pd.DataFrame(rows, columns=cols)

    def low_stock(self) -> pd.DataFrame:
        s = self.summary()
        return s[s.total < s.safety_stock].reset_index(drop=True)

    def expiring(self, days: int = EXPIRY_WARNING_DAYS) -> pd.DataFrame:
        """在 days 天內到期（含已過期）且還有剩量的瓶。"""
        reagents, bottles, _ = self._tables()
        b = bottles[(bottles.status == IN_STOCK) & (bottles.remaining_qty > 0)].copy()
        if b.empty:
            return b.assign(days_left=[], name=[], unit=[], remaining_text=[])
        b["days_left"] = [(parse_date(d) - self.today).days for d in b.expiry_date]
        b = b[b.days_left <= days]
        active = reagents[reagents.active].set_index("reagent_id")
        b = b[b.reagent_id.isin(active.index)]
        b["name"] = b.reagent_id.map(active["name"])
        b["unit"] = b.reagent_id.map(active["unit"])
        b["remaining_text"] = [q(v, u) for v, u in zip(b.remaining_qty, b.unit)]
        return b.sort_values("days_left").reset_index(drop=True)

    def history(self, reagent_id: str | None = None, limit: int = 10) -> pd.DataFrame:
        reagents, _, log = self._tables()
        if reagent_id:
            log = log[log.reagent_id == reagent_id]
        log = log.tail(limit).iloc[::-1].reset_index(drop=True)
        unit = log.reagent_id.map(reagents.set_index("reagent_id").unit).fillna("")
        # 數量加上單位；新增／編輯／刪除品項沒有數量，留白
        log["qty_text"] = [q(a, u) if a else "" for a, u in zip(log.qty, unit)]
        return log

    def expiry_cutoff(self, days: int = EXPIRY_WARNING_DAYS) -> date:
        return self.today + timedelta(days=days)
