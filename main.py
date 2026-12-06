"""Entrypoint — vòng lặp vô hạn: đọc sheet, xử lý mọi sản phẩm SONG SONG (giới
hạn qua Semaphore), nghỉ, lặp lại. Thay cho ThreadPoolExecutor + nhiều Service
Account xoay vòng của bản gốc (main.py cũ). Sau mỗi chu kỳ (điểm an toàn,
không có task dở dang) còn tự kiểm tra + tự cập nhật code từ GitHub nếu tới
kỳ hạn — xem updater.py."""
from __future__ import annotations

import asyncio
import io
import logging
import logging.handlers
import os
import sys
from datetime import datetime
from pathlib import Path

# Ép UTF-8 cho stdout/stderr — console Windows mặc định (code page cp1252)
# có thể crash (UnicodeEncodeError) hoặc in lỗi khi log chứa tiếng Việt có
# dấu. Cùng vấn đề + cùng cách sửa như main.py của bản gốc.
if sys.stdout.encoding != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
if sys.stderr.encoding != "utf-8":
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")

import config
import updater
from eldo_auth import build_auth
from eldorado_api import BASE_HEADERS, EldoradoClient, write_stats
from models import ProductRow
from product_pipeline import RowConfig, process_product
from sheets_client import SheetsClient, extract_spreadsheet_id

# Ghi log ra CẢ file lẫn console — đóng terminal/tắt máy không còn làm mất
# lịch sử log, mai quay lại vẫn xem được lỗi/bug đã xảy ra qua đêm. Xoay
# vòng file khi quá 5MB, giữ tối đa 5 file cũ (đủ nhiều ngày chạy 24/7, tự
# dọn để không phình ổ đĩa vô hạn).
LOG_DIR = Path(__file__).resolve().parent / "logs"
LOG_DIR.mkdir(exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.handlers.RotatingFileHandler(
            LOG_DIR / "eldorado_repricer.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        ),
    ],
)
logger = logging.getLogger(__name__)


# Sàn thời gian ngủ giữa 2 lần đọc sheet — tránh đọc sheet dồn dập khi có
# dòng sắp tới hạn ngay.
MIN_TICK_SECONDS = 1.0


def _row_key(row: ProductRow) -> str:
    """Khoá nhận diện 1 sản phẩm giữa các chu kỳ: link offer của mình (không
    đổi khi người dùng chèn/xoá dòng), fallback theo số thứ tự dòng."""
    url = (row.get("OWN_LISTING_URL") or "").strip()
    return url or f"row:{row.index}"


def _relax_for(row: ProductRow) -> float:
    """Relax RIÊNG của dòng này (cột RELAX_SECONDS); để trống thì dùng mặc
    định config.LOOP_DELAY_SECONDS."""
    relax = RowConfig(row).relax_seconds
    return float(relax) if relax is not None else config.LOOP_DELAY_SECONDS


def _select_due_rows(rows: list[ProductRow], next_due: dict[str, float], now: float) -> list[ProductRow]:
    """Các dòng đang bật VÀ đã tới hạn chạy (chưa từng chạy = chạy ngay).
    Dọn khỏi next_due các dòng không còn bật/không còn tồn tại."""
    enabled_keys = {_row_key(r) for r in rows if RowConfig(r).enabled}
    for key in list(next_due):
        if key not in enabled_keys:
            del next_due[key]
    return [r for r in rows if RowConfig(r).enabled and now >= next_due.get(_row_key(r), 0.0)]


def _compute_sleep(rows: list[ProductRow], next_due: dict[str, float], now: float) -> float:
    """Thời gian ngủ tới hạn chạy GẦN NHẤT trong các dòng đang bật, không
    dưới MIN_TICK_SECONDS. Không có dòng nào bật thì dùng LOOP_DELAY_SECONDS."""
    dues = [next_due[k] for k in (_row_key(r) for r in rows if RowConfig(r).enabled) if k in next_due]
    if not dues:
        return max(MIN_TICK_SECONDS, config.LOOP_DELAY_SECONDS)
    return max(MIN_TICK_SECONDS, min(dues) - now)


VERSION_STATUS_STARTUP = "Mới khởi động, chưa kiểm tra cập nhật"
VERSION_STATUS_OK = "OK"


# (resolved_key ghi tạm vào raw row) <- (tên cột Cell Min/Cell Max tương ứng)
# — dùng chung Link Sheet/Name Sheet, chỉ khác đúng 1 cột ô cho mỗi loại giá.
_EXTERNAL_CELL_FIELDS = [
    ("_EXTERNAL_PRICE_MIN_RESOLVED", "EXTERNAL_SHEET_CELL"),
    ("_EXTERNAL_PRICE_MAX_RESOLVED", "EXTERNAL_SHEET_CELL_MAX"),
]


def _resolve_external_cells(sheets: SheetsClient, raw_rows: list[dict[str, str]]) -> None:
    """Gom mọi dòng đã điền Link Sheet/Name Sheet + Cell Min và/hoặc Cell
    Max, đọc Price Min/Price Max trực tiếp qua Sheets API ĐÚNG 1 LẦN cho cả
    chu kỳ (không đọc riêng từng dòng) — tránh lag của công thức IMPORTRANGE
    mà vẫn không tốn thêm nhiều lượt gọi API. Gắn kết quả tạm vào raw_rows
    (khoá "_EXTERNAL_PRICE_MIN_RESOLVED"/"_EXTERNAL_PRICE_MAX_RESOLVED") —
    RowConfig.price_min/price_max ở product_pipeline.py đọc lại các khoá
    này. Chạy đồng bộ, gọi qua asyncio.to_thread từ run_one_cycle bên dưới."""
    refs_by_row_field: dict[tuple[int, str], tuple[str, str, str]] = {}
    unique_refs: set[tuple[str, str, str]] = set()
    for i, raw in enumerate(raw_rows):
        link = (raw.get("EXTERNAL_SHEET_LINK") or "").strip()
        sheet_name = (raw.get("EXTERNAL_SHEET_NAME") or "").strip()
        if not (link and sheet_name):
            continue
        spreadsheet_id = extract_spreadsheet_id(link)
        if not spreadsheet_id:
            logger.warning("[external-sheet] Dòng %d: Link Sheet không hợp lệ, không lấy được spreadsheet ID: %s", i, link)
            continue
        for resolved_key, cell_field in _EXTERNAL_CELL_FIELDS:
            cell = (raw.get(cell_field) or "").strip()
            if not cell:
                continue
            ref = (spreadsheet_id, sheet_name, cell)
            refs_by_row_field[(i, resolved_key)] = ref
            unique_refs.add(ref)

    if not unique_refs:
        return

    results = sheets.read_external_cells(list(unique_refs))
    for (i, resolved_key), ref in refs_by_row_field.items():
        value = results.get(ref)
        if value:
            raw_rows[i][resolved_key] = value


async def run_one_cycle(
    sheets: SheetsClient,
    client: EldoradoClient,
    semaphore: asyncio.Semaphore,
    next_due: dict[str, float],
) -> float:
    """Đọc sheet, chỉ xử lý các sản phẩm đã tới hạn (mỗi sản phẩm có Relax
    riêng), rồi trả về số giây ngủ tới hạn gần nhất. next_due (key -> mốc
    thời gian loop.time()) do main() giữ giữa các chu kỳ."""
    loop = asyncio.get_event_loop()
    raw_rows = await asyncio.to_thread(sheets.read_config_rows)
    await asyncio.to_thread(_resolve_external_cells, sheets, raw_rows)
    rows = [ProductRow(index=i, raw=raw) for i, raw in enumerate(raw_rows)]
    due_rows = _select_due_rows(rows, next_due, loop.time())
    logger.info("Có %d sản phẩm trong sheet, %d tới hạn chạy.", len(rows), len(due_rows))

    async def guarded(row: ProductRow) -> None:
        async with semaphore:
            try:
                await process_product(row, sheets, client)
                if config.PRODUCT_DELAY_SECONDS > 0:
                    await asyncio.sleep(config.PRODUCT_DELAY_SECONDS)
            finally:
                # Relax tính từ lúc dòng này XONG (kể cả khi lỗi, tránh chạy dồn).
                next_due[_row_key(row)] = loop.time() + _relax_for(row)

    await asyncio.gather(*(guarded(row) for row in due_rows))
    return _compute_sleep(rows, next_due, loop.time())


def _log_version(status: str) -> tuple[str, str]:
    """Ghi phẳng version hiện tại (đếm commit + hash ngắn) ra log file/console
    — để version cũng nằm trong log cục bộ, không chỉ trên sheet. Gọi kèm MỖI
    LẦN ghi ô version lên sheet (khởi động + mỗi lần tới kỳ hạn kiểm tra cập
    nhật). Trả lại (count, short_hash) để _write_version_status dùng lại
    luôn, tránh gọi git 2 lần (1 cho log, 1 cho chuỗi ghi sheet)."""
    count, short_hash = updater.get_version_info()
    logger.info(
        "[version] Đang chạy commit #%s (%s) — branch theo dõi: %s — trạng thái tự cập nhật: %s",
        count, short_hash, config.GIT_BRANCH, status,
    )
    return count, short_hash


def _write_version_status(sheets: SheetsClient, status: str) -> None:
    """Log version ra file/console (_log_version) RỒI ghi 1 chuỗi tổng hợp
    version + status + giờ vào ô version cố định trên sheet (config.
    VERSION_CELL, xem SheetsClient.write_version_cell). status="OK" khi lần
    kiểm tra gần nhất bình thường (có hay không có bản mới không quan trọng
    với người xem sheet); mọi giá trị khác là lý do lỗi ngắn gọn (xem
    _check_and_apply_update) — để 1 auto-updater hỏng LỘ RA trên sheet, không
    chỉ nằm im trong log máy đó.

    KHÔNG raise: updater.get_version_info() và sheets.write_version_cell()
    đều đã tự cô lập lỗi của riêng chúng."""
    count, short_hash = _log_version(status)
    timestamp = datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    sheets.write_version_cell(f"Version #{count} ({short_hash}) | {status} | {timestamp}")


async def _check_and_apply_update(client: EldoradoClient, sheets: SheetsClient) -> None:
    """Tự kiểm tra + tự cập nhật code khi nhánh GitHub đang theo dõi có
    commit mới — CHỈ được gọi ở ĐIỂM AN TOÀN trong main() (ngay sau khi 1 chu
    kỳ repricing đã chạy xong hoàn toàn, không có task nào đang dở dang), vì
    đây là tool production (DRY_RUN có thể =False, đang chạy live) — không
    được restart giữa chừng lúc đang xử lý sản phẩm.

    Ghi trạng thái (OK / lỗi kiểm tra / lỗi pull) lên ô version trên sheet ở
    MỌI nhánh return — trước đây lỗi kiểm tra cập nhật chỉ log rồi im lặng bỏ
    qua, khiến 1 máy auto-update hỏng hoàn toàn (vd git auth/branch/network
    sai) chạy code CŨ vĩnh viễn mà không ai biết trừ khi grep log cục bộ máy
    đó."""
    try:
        update_available = await asyncio.to_thread(updater.check_for_update, config.GIT_BRANCH)
    except updater.UpdateCheckError as e:
        await asyncio.to_thread(_write_version_status, sheets, f"Lỗi kiểm tra cập nhật: {e}")
        return
    except Exception:
        logger.exception("[updater] Lỗi không mong đợi khi kiểm tra cập nhật GitHub — bỏ qua.")
        await asyncio.to_thread(_write_version_status, sheets, "Lỗi không mong đợi khi kiểm tra cập nhật")
        return

    if not update_available:
        await asyncio.to_thread(_write_version_status, sheets, VERSION_STATUS_OK)
        return

    logger.info(
        "[updater] Phát hiện bản cập nhật mới trên GitHub (branch %s), đang pull...",
        config.GIT_BRANCH,
    )
    try:
        await asyncio.to_thread(updater.pull_update, config.GIT_BRANCH)
    except updater.UpdatePullError as e:
        await asyncio.to_thread(_write_version_status, sheets, f"Lỗi pull cập nhật: {e}")
        return
    except Exception:
        logger.exception("[updater] Lỗi không mong đợi khi pull cập nhật GitHub — bỏ qua.")
        await asyncio.to_thread(_write_version_status, sheets, "Lỗi không mong đợi khi pull cập nhật")
        return

    # Pull vừa thành công: HEAD local trên đĩa đã đổi sang commit mới (dù
    # process hiện tại vẫn đang chạy code CŨ trong RAM tới khi execv xong) —
    # ghi lại NGAY để nếu execv thất bại/crash trước khi kịp restart, sheet
    # vẫn phản ánh đúng commit đang nằm trên đĩa thay vì im lặng hiển thị
    # version cũ.
    await asyncio.to_thread(_write_version_status, sheets, VERSION_STATUS_OK)

    # Từ đây trở đi KHÔNG được nuốt lỗi im lặng nữa: client sắp bị đóng, nếu
    # os.execv thất bại (vd sys.executable bị xoá/đổi chỗ, bị AV chặn...) mà
    # vẫn tiếp tục vòng lặp chính với client ĐÃ ĐÓNG, mọi sản phẩm sau đó sẽ
    # âm thầm lỗi hết (httpx báo "client has been closed") mà log không nói
    # rõ nguyên nhân gốc — thà crash tiến trình ngay để lộ lỗi rõ ràng, còn
    # hơn chạy ngầm hỏng không ai biết (tool production, DRY_RUN=False).
    logger.info("[updater] Đã pull xong — đang đóng kết nối và khởi động lại process để dùng code mới...")
    await client.aclose()
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception:
        logger.critical(
            "[updater] os.execv thất bại SAU KHI đã đóng client — không thể tiếp tục xử lý sản phẩm an "
            "toàn nữa. Đang dừng hẳn tiến trình (cần khởi động lại tool thủ công) thay vì chạy ngầm hỏng.",
            exc_info=True,
        )
        raise


async def main() -> None:
    logger.info("Khởi động Eldorado Repricer — DRY_RUN=%s", config.DRY_RUN)
    sheets = SheetsClient()
    client = EldoradoClient(build_auth(BASE_HEADERS["User-Agent"]))
    semaphore = asyncio.Semaphore(config.CONCURRENCY_LIMIT)
    last_update_check = 0.0
    next_due: dict[str, float] = {}
    await asyncio.to_thread(_write_version_status, sheets, VERSION_STATUS_STARTUP)

    try:
        while True:
            started = asyncio.get_event_loop().time()
            loop_delay = config.LOOP_DELAY_SECONDS
            try:
                loop_delay = await run_one_cycle(sheets, client, semaphore, next_due)
            except Exception:
                logger.exception("Lỗi ở 1 chu kỳ chạy — bỏ qua, thử lại chu kỳ sau.")
            elapsed = asyncio.get_event_loop().time() - started
            logger.info("Hoàn tất 1 chu kỳ trong %.1fs. Nghỉ %.1fs... | %s", elapsed, loop_delay, write_stats.summary())

            now = asyncio.get_event_loop().time()
            if now - last_update_check >= config.UPDATE_CHECK_INTERVAL_SECONDS:
                last_update_check = now
                await _check_and_apply_update(client, sheets)  # điểm an toàn: đã hết chu kỳ, chưa sleep

            await asyncio.sleep(loop_delay)
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
