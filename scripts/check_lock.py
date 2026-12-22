"""寫入鎖實測：20 個執行緒同時各領用 1 μL，比較「有鎖」和「拿掉鎖」的結果。

用法：python scripts/check_lock.py（只用暫存資料夾，不會動到任何庫存資料）
"""
import collections
import sys
import tempfile
import threading
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from labstock.inventory import Inventory  # noqa: E402
from labstock.storage import Storage  # noqa: E402

TODAY = date(2026, 12, 23)
PEOPLE = 20


def run(with_lock: bool) -> str:
    folder = tempfile.mkdtemp()
    inv = Inventory(Storage(folder), TODAY)
    rid = inv.add_reagent("Taq", "μL", 10)
    inv.receive(rid, "管", 1, 1000, "2027-12-31")
    use = Inventory.use if with_lock else Inventory.use.__wrapped__  # __wrapped__＝沒加 @locked 的原始函式
    errors = collections.Counter()

    def one_person():
        try:  # 每個人各自建立 Inventory，和網頁版每次重新執行時一樣
            use(Inventory(Storage(folder), TODAY), rid, 1, "測試")
        except Exception as e:
            errors[type(e).__name__] += 1

    threads = [threading.Thread(target=one_person) for _ in range(PEOPLE)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    log = inv.storage.load("usage_log")
    return (f"剩 {inv.total_stock(rid):g} μL（正確答案 {1000 - PEOPLE}），"
            f"領用紀錄 {(log.action == '領用').sum()} 筆，錯誤 {dict(errors) or '無'}")


if __name__ == "__main__":
    print("有鎖：", run(True))
    print("沒鎖：", run(False))
