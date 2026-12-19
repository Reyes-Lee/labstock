"""資料層：以 pandas 讀寫三個 CSV 資料表，寫入前自動備份。

資料表：
- reagents.csv   試劑品項（名稱、單位、位置、安全庫存量…）
- bottles.csv    每一個包裝（序號、包裝單位、原始量、剩量、入庫日、效期…）
- usage_log.csv  操作紀錄（誰、何時、做了什麼、用量）

CSV 以 UTF-8-BOM（utf-8-sig）儲存，Excel 可直接開啟不會亂碼。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from .config import BACKUP_KEEP, SAMPLE_BASE_DATE, SAMPLE_DATA_DIR

TABLES: dict[str, list[str]] = {
    "reagents": ["reagent_id", "name", "category", "unit", "container", "location",
                 "safety_stock", "vendor", "active", "created_at"],
    "bottles": ["bottle_id", "reagent_id", "bottle_no", "container", "initial_qty", "remaining_qty",
                "received_date", "expiry_date", "status"],
    "usage_log": ["log_id", "time", "user", "action", "reagent_id", "bottle_id", "qty", "note"],
}

NUMERIC = {
    "reagents": {"safety_stock": float},
    "bottles": {"bottle_no": int, "initial_qty": float, "remaining_qty": float},
    "usage_log": {"qty": float},
}


class Storage:
    """負責 CSV 的讀取、寫入與備份；其他模組只透過這個類別存取檔案。"""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.backup_dir = self.data_dir / "backup"

    def path(self, table: str) -> Path:
        return self.data_dir / f"{table}.csv"

    def load(self, table: str) -> pd.DataFrame:
        cols = TABLES[table]
        p = self.path(table)
        if p.exists():
            df = pd.read_csv(p, dtype=str, encoding="utf-8-sig").fillna("")
        else:
            df = pd.DataFrame({c: pd.Series(dtype=str) for c in cols})
        for c in cols:  # 舊檔缺欄位時補上
            if c not in df.columns:
                df[c] = ""
        df = df[cols]
        for col, typ in NUMERIC[table].items():
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).astype(typ)
        if table == "reagents":
            df["active"] = df["active"].astype(str).str.lower().isin(["true", "1", "yes"]).astype(bool)
        for c in cols:
            if c not in NUMERIC[table] and c != "active":
                df[c] = df[c].astype(str)
        if table == "reagents":  # 舊資料沒有包裝單位欄位時預設為「瓶」
            df.loc[df["container"].str.strip() == "", "container"] = "瓶"
        # bottles 的包裝單位若是空白（舊資料），由 Inventory 依品項補上
        return df

    def save(self, table: str, df: pd.DataFrame) -> None:
        p = self.path(table)
        if p.exists():
            self._backup(table)
        tmp = p.with_suffix(".tmp")
        df[TABLES[table]].to_csv(tmp, index=False, encoding="utf-8-sig")
        tmp.replace(p)  # 先寫暫存檔再取代，避免寫到一半當機造成檔案損毀

    def _backup(self, table: str) -> None:
        self.backup_dir.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        (self.backup_dir / f"{table}_{stamp}.csv").write_bytes(self.path(table).read_bytes())
        olds = sorted(self.backup_dir.glob(f"{table}_*.csv"))
        for old in olds[:-BACKUP_KEEP]:
            old.unlink()


def load_sample(data_dir: Path | str, today: date) -> None:
    """把範例資料複製到 data_dir（會覆蓋），並把範例裡所有日期平移到以 today 為基準。

    範例資料是以 SAMPLE_BASE_DATE（2026-11-27）建立的；平移後不論哪一天開啟，
    「幾天後到期」「已過期」的情況都和範例設計的一樣，而畫面上的日期就是當天（第五次試用回饋）。"""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    shift = timedelta(days=(today - SAMPLE_BASE_DATE).days)

    def move(text: str) -> str:
        text = str(text)
        if len(text) < 10 or not text[:10].replace("-", "").isdigit():
            return text
        return (datetime.strptime(text[:10], "%Y-%m-%d").date() + shift).isoformat() + text[10:]

    cols = {"reagents": ["created_at"], "bottles": ["received_date", "expiry_date"], "usage_log": ["time"]}
    for table, date_cols in cols.items():
        df = pd.read_csv(SAMPLE_DATA_DIR / f"{table}.csv", dtype=str, encoding="utf-8-sig").fillna("")
        for c in date_cols:
            df[c] = df[c].map(move)
        df.to_csv(data_dir / f"{table}.csv", index=False, encoding="utf-8-sig")
    (data_dir / "notify_state.txt").unlink(missing_ok=True)
