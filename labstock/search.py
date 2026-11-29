"""搜尋與統計模組（F5）：關鍵字搜尋、排序、統計、庫存圖表。"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from .inventory import Inventory

SORT_KEYS = {
    "1": ("name", True, "名稱"),
    "2": ("total", True, "剩量（少→多）"),
    "3": ("nearest_expiry", True, "最近效期（早→晚）"),
    "4": ("last_received", False, "最近入庫（新→舊）"),
}


def search(inv: Inventory, keyword: str) -> pd.DataFrame:
    """在名稱、類別、存放位置、廠商中搜尋（不分大小寫）；空白關鍵字回傳全部。"""
    s = inv.summary()
    kw = keyword.strip().lower()
    if not kw:
        return s
    hay = (s["name"] + " " + s.category + " " + s.location + " " + s.vendor).str.lower()
    return s[hay.str.contains(kw, regex=False)].reset_index(drop=True)


def sort_summary(df: pd.DataFrame, key: str) -> pd.DataFrame:
    col, asc, _ = SORT_KEYS.get(key, SORT_KEYS["1"])
    # 沒有效期／入庫日（空字串）的品項排最後
    blank = df[col].astype(str) == ""
    return pd.concat([df[~blank].sort_values(col, ascending=asc), df[blank]]).reset_index(drop=True)


def stats(inv: Inventory) -> dict:
    s = inv.summary()
    return {
        # 不再把各品項的包裝數加總：管、盒、支混在一起相加沒有意義（組員試用回饋）
        "品項數": len(s),
        "正常品項": int(s.flag.str.startswith("正常").sum()),
        "低庫存品項": int(s.flag.str.startswith("低庫存").sum()),
        "缺貨品項": int(s.flag.str.startswith("缺貨").sum()),
        "30 天內到期（含已過期）件數": len(inv.expiring()),
        "各類別品項數": s.groupby("category").size().to_dict() if len(s) else {},
    }


def stock_figure(inv: Inventory):
    """畫出各試劑「可用量 ÷ 安全庫存量」的長條圖，回傳 matplotlib Figure（網頁版直接顯示）。

    各試劑單位不同（mL、g、支），直接比剩量沒有意義，所以改用百分比；
    低於 100%（低於安全庫存）的標成紅色。
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    for f in ["Noto Sans CJK TC", "Microsoft JhengHei", "PingFang TC", "Heiti TC", "Arial Unicode MS"]:
        if any(f == x.name for x in font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = f
            break

    s = inv.summary()
    s = s[s.safety_stock > 0].copy()
    s["pct"] = (s.total / s.safety_stock * 100).round(0)
    s = s.sort_values("pct")
    colors = ["#C0392B" if p < 100 else "#2E86C1" for p in s.pct]

    cap = 400  # 超過 400% 的長條只畫到 400%，數字照實標示
    right = max(min(s.pct.max() if len(s) else 0, cap), 100) * 1.35  # 右側留空間給數字標籤
    fig, ax = plt.subplots(figsize=(8, 0.45 * len(s) + 1.8))
    ax.barh(s["name"], s.pct.clip(upper=cap), color=colors)
    ax.axvline(100, color="#555", linestyle="--", linewidth=1)
    for y, (p, t, u) in enumerate(zip(s.pct, s.total, s.unit)):
        ax.text(min(p, cap) + right * 0.01, y, f"{p:.0f}%（{t:g} {u}）", va="center", fontsize=9)
    ax.set_xlim(0, right)
    ax.set_ylim(-0.6, len(s) - 0.4)
    # 說明文字放在圖的下方，不和標題、長條重疊（組員回饋：字被遮住）
    ax.set_xlabel("可用量占安全庫存量的百分比（%）　虛線＝安全庫存量（100%）　紅色＝低於安全庫存")
    ax.set_title(f"LabStock 各試劑庫存狀態（{inv.today.isoformat()}）", pad=10)
    fig.tight_layout()
    return fig


def plot_stock(inv: Inventory, out_path: Path | str) -> Path:
    """把庫存圖表存成 PNG。"""
    import matplotlib.pyplot as plt
    fig = stock_figure(inv)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=150)
    plt.close(fig)
    return out
