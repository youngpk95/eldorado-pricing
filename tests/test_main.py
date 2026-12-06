"""Test lịch Relax RIÊNG từng sản phẩm (main._select_due_rows/_compute_sleep;
trước đây là MAX chung cho cả vòng, đổi theo yêu cầu user 2026-12-07). Cũng test
main._check_and_apply_update (tự cập nhật từ GitHub) — đặc biệt việc KHÔNG
được nuốt lỗi im lặng nếu os.execv thất bại SAU KHI client đã bị đóng (bug đã
bị agent review phát hiện: trước đây except bọc luôn cả bước execv, khiến
vòng lặp chính tiếp tục chạy với 1 httpx client đã đóng nếu execv lỗi)."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import main  # noqa: E402
import updater  # noqa: E402
from main import (  # noqa: E402
    _check_and_apply_update,
    _compute_sleep,
    _relax_for,
    _row_key,
    _select_due_rows,
)
from models import ProductRow  # noqa: E402


def _row(index: int, enabled: str, relax: str) -> ProductRow:
    raw = {
        "ENABLED": enabled,
        "OWN_LISTING_URL": f"https://www.eldorado.gg/dashboard/offers/Currency/edit/abc{index}",
        "COMPARE_URL": "https://www.eldorado.gg/some-game/i/1",
        "RELAX_SECONDS": relax,
    }
    return ProductRow(index=index, raw=raw)


def test_relax_for_uses_own_value_or_default(monkeypatch):
    monkeypatch.setattr(config, "LOOP_DELAY_SECONDS", 30)
    assert _relax_for(_row(0, "TRUE", "180")) == 180
    assert _relax_for(_row(1, "TRUE", "")) == 30


def test_new_rows_are_due_immediately():
    rows = [_row(0, "TRUE", "180"), _row(1, "TRUE", "360")]
    assert _select_due_rows(rows, {}, now=1000.0) == rows


def test_each_row_follows_its_own_relax():
    rows = [_row(0, "TRUE", "180"), _row(1, "TRUE", "360")]
    # Cả hai vừa chạy xong tại t=1000
    next_due = {_row_key(rows[0]): 1180.0, _row_key(rows[1]): 1360.0}
    assert _select_due_rows(rows, next_due, now=1100.0) == []
    # t=1200: chỉ dòng 180s tới hạn, dòng 360s vẫn nghỉ (không bị kéo theo MAX)
    assert _select_due_rows(rows, next_due, now=1200.0) == [rows[0]]
    assert _select_due_rows(rows, next_due, now=1400.0) == rows


def test_sleep_is_time_to_nearest_due_row():
    rows = [_row(0, "TRUE", "180"), _row(1, "TRUE", "360")]
    next_due = {_row_key(rows[0]): 1180.0, _row_key(rows[1]): 1360.0}
    assert _compute_sleep(rows, next_due, now=1000.0) == 180.0
    # đã quá hạn -> không dưới MIN_TICK_SECONDS
    assert _compute_sleep(rows, next_due, now=5000.0) == main.MIN_TICK_SECONDS


def test_disabled_rows_are_skipped_and_ignored_for_sleep(monkeypatch):
    monkeypatch.setattr(config, "LOOP_DELAY_SECONDS", 30)
    rows = [_row(0, "TRUE", "60"), _row(1, "FALSE", "5")]
    next_due = {_row_key(rows[0]): 1060.0, _row_key(rows[1]): 1005.0}
    assert _select_due_rows(rows, next_due, now=2000.0) == [rows[0]]
    assert _row_key(rows[1]) not in next_due  # dọn dòng không còn bật
    assert _compute_sleep(rows, next_due, now=1000.0) == 60.0


def test_rows_missing_required_links_are_not_due(monkeypatch):
    monkeypatch.setattr(config, "LOOP_DELAY_SECONDS", 30)
    # ENABLED tích nhưng thiếu link -> cfg.enabled=False (xem RowConfig.enabled)
    broken = ProductRow(index=0, raw={"ENABLED": "TRUE", "OWN_LISTING_URL": "", "COMPARE_URL": "", "RELAX_SECONDS": "999"})
    assert _select_due_rows([broken], {}, now=1000.0) == []
    assert _compute_sleep([broken], {}, now=1000.0) == 30


class _FakeSheetsExternalCells:
    """Sheets giả cho test _resolve_external_cells — chỉ cần implement đúng
    read_external_cells, không cần Google credential/service thật."""

    def __init__(self, responses: dict[tuple[str, str, str], str]):
        self.responses = responses
        self.last_refs: list[tuple[str, str, str]] | None = None

    def read_external_cells(self, refs):
        self.last_refs = refs
        return {ref: self.responses.get(ref) for ref in refs}


def test_resolve_external_cells_reads_both_min_and_max():
    sheets = _FakeSheetsExternalCells({("sheet-a", "Tab1", "B2"): "10", ("sheet-a", "Tab1", "B3"): "20"})
    raw_rows = [{
        "EXTERNAL_SHEET_LINK": "sheet-a",
        "EXTERNAL_SHEET_NAME": "Tab1",
        "EXTERNAL_SHEET_CELL": "B2",
        "EXTERNAL_SHEET_CELL_MAX": "B3",
    }]

    main._resolve_external_cells(sheets, raw_rows)

    assert raw_rows[0]["_EXTERNAL_PRICE_MIN_RESOLVED"] == "10"
    assert raw_rows[0]["_EXTERNAL_PRICE_MAX_RESOLVED"] == "20"
    assert set(sheets.last_refs) == {("sheet-a", "Tab1", "B2"), ("sheet-a", "Tab1", "B3")}


def test_resolve_external_cells_only_min_filled_skips_max():
    """Cell Max để trống -> chỉ đọc Cell Min, không đọc/không gắn khoá Max
    (1 dòng có thể chỉ cần external cho Min hoặc chỉ cho Max, không bắt buộc
    cả hai)."""
    sheets = _FakeSheetsExternalCells({("sheet-a", "Tab1", "B2"): "10"})
    raw_rows = [{
        "EXTERNAL_SHEET_LINK": "sheet-a",
        "EXTERNAL_SHEET_NAME": "Tab1",
        "EXTERNAL_SHEET_CELL": "B2",
        "EXTERNAL_SHEET_CELL_MAX": "",
    }]

    main._resolve_external_cells(sheets, raw_rows)

    assert raw_rows[0]["_EXTERNAL_PRICE_MIN_RESOLVED"] == "10"
    assert "_EXTERNAL_PRICE_MAX_RESOLVED" not in raw_rows[0]
    assert sheets.last_refs == [("sheet-a", "Tab1", "B2")]


def test_resolve_external_cells_noop_when_no_link_filled():
    sheets = _FakeSheetsExternalCells({})
    raw_rows = [{"EXTERNAL_SHEET_LINK": "", "EXTERNAL_SHEET_NAME": "", "EXTERNAL_SHEET_CELL": "", "EXTERNAL_SHEET_CELL_MAX": ""}]

    main._resolve_external_cells(sheets, raw_rows)

    assert sheets.last_refs is None  # không gọi API nếu không có ref nào cần đọc
    assert raw_rows[0] == {"EXTERNAL_SHEET_LINK": "", "EXTERNAL_SHEET_NAME": "", "EXTERNAL_SHEET_CELL": "", "EXTERNAL_SHEET_CELL_MAX": ""}


def test_write_version_status_formats_cell_value(monkeypatch):
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))
    sheets = MagicMock()

    main._write_version_status(sheets, main.VERSION_STATUS_STARTUP)

    written = sheets.write_version_cell.call_args[0][0]
    assert written.startswith("Version #47 (f4ef8ee) | Mới khởi động, chưa kiểm tra cập nhật | ")


@pytest.mark.asyncio
async def test_check_and_apply_update_noop_when_no_new_commit(monkeypatch):
    monkeypatch.setattr(updater, "check_for_update", lambda branch: False)
    pull_called = []
    monkeypatch.setattr(updater, "pull_update", lambda branch: pull_called.append(branch))
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))
    client = AsyncMock()
    sheets = MagicMock()

    await _check_and_apply_update(client, sheets)

    assert pull_called == []
    client.aclose.assert_not_called()
    assert sheets.write_version_cell.call_count == 1
    assert "OK" in sheets.write_version_cell.call_args[0][0]


@pytest.mark.asyncio
async def test_check_and_apply_update_error_before_close_does_not_close_client(monkeypatch):
    """Lỗi ở bước kiểm tra/pull (vd mất mạng) chỉ log + bỏ qua — KHÔNG được
    đóng client, để chu kỳ sau vẫn xử lý sản phẩm bình thường. Vẫn phải ghi
    rõ lý do lỗi lên ô version trên sheet (không im lặng như hành vi cũ)."""
    def raise_error(branch):
        raise RuntimeError("mất mạng")

    monkeypatch.setattr(updater, "check_for_update", raise_error)
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))
    client = AsyncMock()
    sheets = MagicMock()

    await _check_and_apply_update(client, sheets)  # không raise ra ngoài

    client.aclose.assert_not_called()
    assert sheets.write_version_cell.call_count == 1
    assert "Lỗi không mong đợi khi kiểm tra cập nhật" in sheets.write_version_cell.call_args[0][0]


@pytest.mark.asyncio
async def test_check_and_apply_update_writes_error_status_on_update_check_error(monkeypatch):
    monkeypatch.setattr(
        updater, "check_for_update",
        lambda branch: (_ for _ in ()).throw(updater.UpdateCheckError("mất mạng")),
    )
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))
    client = AsyncMock()
    sheets = MagicMock()

    await _check_and_apply_update(client, sheets)

    client.aclose.assert_not_called()
    written = sheets.write_version_cell.call_args[0][0]
    assert "Lỗi kiểm tra cập nhật" in written
    assert "mất mạng" in written


@pytest.mark.asyncio
async def test_check_and_apply_update_pulls_closes_client_and_restarts(monkeypatch):
    monkeypatch.setattr(updater, "check_for_update", lambda branch: True)
    monkeypatch.setattr(updater, "pull_update", lambda branch: None)
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))
    execv_calls = []
    monkeypatch.setattr(main.os, "execv", lambda executable, args: execv_calls.append((executable, args)))
    client = AsyncMock()
    sheets = MagicMock()

    await _check_and_apply_update(client, sheets)

    client.aclose.assert_awaited_once()
    assert len(execv_calls) == 1
    assert sheets.write_version_cell.call_count == 1


@pytest.mark.asyncio
async def test_check_and_apply_update_reraises_when_execv_fails_after_client_closed(monkeypatch):
    """Bug đã bị agent review phát hiện: nếu os.execv thất bại SAU KHI client
    đã đóng, KHÔNG được nuốt lỗi rồi để vòng lặp chính tiếp tục chạy với
    client hỏng — phải để lỗi lan ra ngoài (crash rõ ràng thay vì âm thầm hỏng)."""
    monkeypatch.setattr(updater, "check_for_update", lambda branch: True)
    monkeypatch.setattr(updater, "pull_update", lambda branch: None)
    monkeypatch.setattr(updater, "get_version_info", lambda: ("47", "f4ef8ee"))

    def broken_execv(executable, args):
        raise OSError("sys.executable không còn tồn tại")

    monkeypatch.setattr(main.os, "execv", broken_execv)
    client = AsyncMock()
    sheets = MagicMock()

    with pytest.raises(OSError):
        await _check_and_apply_update(client, sheets)

    client.aclose.assert_awaited_once()  # đã đóng trước khi execv thất bại
