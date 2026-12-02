"""Xử lý 1 sản phẩm/1 chu kỳ — port từ checkupdate.py + phần tương ứng trong
main.py process_product (bản gốc), đã bỏ G2G/FunPay VÀ bỏ hẳn cơ chế tham
chiếu chéo sheet khác (mọi giá trị nằm thẳng trong dòng — schema phẳng giống
tool G2G Repricer sibling, theo yêu cầu user 2026-09-13). NGOẠI LỆ (thêm sau):
Price Min có thể đọc trực tiếp từ 1 sheet khác qua Sheets API nếu dòng điền
cột Link Sheet/Name Sheet/Cell Min — xem RowConfig.price_min bên dưới."""
from __future__ import annotations

import asyncio
import copy
import logging
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse

import config
import eldorado_api as eldo
import offer_cache
import pricing
import writer
from eldorado_api import EldoradoClient, EldoradoApiError, OfferNotFoundError
from image_source import ImageError
from models import OwnOffer, ProductRow
from sheets_client import SheetsClient

logger = logging.getLogger(__name__)


def _to_decimal(value: str, default: Decimal | None = None) -> Decimal | None:
    if value is None or str(value).strip() == "":
        return default
    try:
        return Decimal(str(value).strip())
    except InvalidOperation:
        return default


def _to_int(value: str, default: int = 0) -> int:
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return default


def _is_checked(value: str) -> bool:
    """Dùng chung cho mọi cột checkbox thật (Data Validation BOOLEAN) —
    Sheets API trả về chuỗi "TRUE"/"FALSE", không phải "1"/"0"; vẫn chấp
    nhận cả "1" để không phụ thuộc 1 định dạng duy nhất (vd nếu ai đó gõ tay
    thay vì tích checkbox)."""
    return (value or "").strip().upper() in ("TRUE", "1")


def _to_set(value: str, lower: bool = False) -> set[str]:
    """Dùng chung cho mọi cột kiểu 'danh sách cách nhau bằng ;' (Seller
    Blacklist, Exclude/Require Keywords)."""
    items = (value or "").split(";")
    if lower:
        return {i.strip().lower() for i in items if i.strip()}
    return {i.strip() for i in items if i.strip()}


@dataclass
class RowConfig:
    """Đọc + gõ kiểu mọi cột cần dùng của 1 dòng sheet — schema PHẲNG, mọi
    giá trị nằm thẳng trong dòng này, không còn tham chiếu chéo sheet khác."""

    row: ProductRow

    @property
    def is_checked_enabled(self) -> bool:
        return _is_checked(self.row.get("ENABLED"))

    @property
    def enabled(self) -> bool:
        return self.is_checked_enabled and bool(self.row.get("OWN_LISTING_URL")) and bool(self.row.get("COMPARE_URL"))

    @property
    def name(self) -> str:
        return self.row.get("NAME") or f"row{self.row.index + 1}"

    @property
    def own_listing_url(self) -> str:
        return self.row.get("OWN_LISTING_URL")

    @property
    def compare_url(self) -> str:
        return self.row.get("COMPARE_URL")

    @property
    def stock(self) -> int:
        return _to_int(self.row.get("STOCK"), 0)

    @property
    def min_stock_update(self) -> int | None:
        """Ngưỡng port từ tool cũ (STOCK_MIN_UP, checkupdate.py) — chỉ update
        stock lên Eldorado khi stock ĐANG LIVE (offer.quantity) xuống dưới số
        này; để trống = giữ hành vi cũ, luôn đồng bộ. Xem _compute_target."""
        v = self.row.get("MIN_STOCK_UPDATE")
        return _to_int(v, None) if v else None

    @property
    def image_url(self) -> str | None:
        """Link ảnh để upload làm ảnh chính khi TẠO LẠI offer Item (xem
        writer._upload_main_image); trống -> None = giữ hành vi cũ."""
        return self.row.get("IMAGE_URL").strip() or None

    @property
    def external_sheet_link(self) -> str:
        return self.row.get("EXTERNAL_SHEET_LINK")

    @property
    def external_sheet_name(self) -> str:
        return self.row.get("EXTERNAL_SHEET_NAME")

    @property
    def external_sheet_cell(self) -> str:
        return self.row.get("EXTERNAL_SHEET_CELL")

    @property
    def external_sheet_cell_max(self) -> str:
        return self.row.get("EXTERNAL_SHEET_CELL_MAX")

    @property
    def has_external_price_min(self) -> bool:
        """True khi dòng này CHỦ ĐỘNG điền đủ Link Sheet/Name Sheet/Cell Min
        — chỉ khi đó mới đọc Price Min từ sheet khác, để trống thì hành vi y
        hệt như trước (đọc thẳng PRICE_MIN)."""
        return bool(self.external_sheet_link and self.external_sheet_name and self.external_sheet_cell)

    @property
    def has_external_price_max(self) -> bool:
        """Tương tự has_external_price_min, nhưng cho Price Max — dùng chung
        Link Sheet/Name Sheet với Price Min, chỉ khác cột Cell Max riêng (1
        dòng có thể bật external cho Min, Max, cả hai, hoặc không cái nào)."""
        return bool(self.external_sheet_link and self.external_sheet_name and self.external_sheet_cell_max)

    def _resolve_external_or_local(
        self, has_external: bool, resolved_key: str, local_key: str, label: str, cell_label: str, no_value_phrase: str
    ) -> tuple[Decimal | None, str | None]:
        """Logic DÙNG CHUNG cho cả price_min lẫn price_max (khác nhau đúng 1
        cột Cell Min/Cell Max, còn lại giống hệt) — tránh viết lặp 2 nơi rồi
        dễ lệch nhau như bug đã bị agent review phát hiện (warning từng chỉ
        kiểm tra "có resolved hay không" mà không kiểm tra "resolved có parse
        được thành số hay không", nên 1 ô chứa text không phải số vẫn âm thầm
        fallback mà KHÔNG có cảnh báo).

        Trả về (giá trị nên dùng, cảnh báo nếu có) — None ở vế 2 nghĩa là
        không có gì bất thường để báo."""
        if not has_external:
            return _to_decimal(self.row.get(local_key)), None

        resolved = self.row.get(resolved_key)
        external_value = _to_decimal(resolved) if resolved else None
        if external_value is not None:
            return external_value, None

        fallback_raw = self.row.get(local_key)
        fallback_value = _to_decimal(fallback_raw)
        if fallback_value is not None:
            warning = (
                f"⚠️ Không đọc được {label} từ sheet ngoài (Link Sheet/Name Sheet/{cell_label}) — "
                f"kiểm tra đã share quyền Viewer cho service account, đúng tên tab và đúng ô chưa. "
                f"Đang dùng tạm {label} tại chỗ ({fallback_raw}) làm dự phòng."
            )
        else:
            trong_hoac_khong_phai_so = "cũng đang trống" if not fallback_raw else f"cũng không phải số hợp lệ ({fallback_raw})"
            warning = (
                f"⚠️ Không đọc được {label} từ sheet ngoài, và cột {label} tại chỗ {trong_hoac_khong_phai_so} — "
                f"dòng này sẽ chạy như KHÔNG có {no_value_phrase} cho tới khi sửa."
            )
        return fallback_value, warning

    @property
    def price_min(self) -> Decimal | None:
        """Nếu đã điền đủ Link Sheet/Name Sheet/Cell Min, ưu tiên giá trị đọc
        TRỰC TIẾP từ sheet ngoài qua Sheets API — main._resolve_external_cells
        gom đọc 1 lần/chu kỳ rồi gắn tạm vào row["_EXTERNAL_PRICE_MIN_RESOLVED"]
        trước khi RowConfig được tạo (không lag như công thức IMPORTRANGE).

        Đọc external lỗi/rỗng/không phải số (sai tên tab, chưa share quyền,
        sai ô...) thì fallback về cột PRICE_MIN tại chỗ (nếu có số) để dòng
        không bị treo hoàn toàn — xem external_price_min_warning để lấy cảnh
        báo ghi vào Status cho staff biết mà sửa."""
        value, _ = self._resolve_external_or_local(
            self.has_external_price_min, "_EXTERNAL_PRICE_MIN_RESOLVED", "PRICE_MIN",
            "Price Min", "Cell Min", "giá sàn",
        )
        return value

    @property
    def external_price_min_warning(self) -> str | None:
        """Cảnh báo (nếu có) khi đã điền cột external cho Price Min nhưng
        KHÔNG đọc được giá trị HỢP LỆ — ghi rõ vào Status, tránh staff tưởng
        nhầm tool đang bám đúng Price Min từ sheet ngoài trong khi thực ra
        đang fallback."""
        _, warning = self._resolve_external_or_local(
            self.has_external_price_min, "_EXTERNAL_PRICE_MIN_RESOLVED", "PRICE_MIN",
            "Price Min", "Cell Min", "giá sàn",
        )
        return warning

    @property
    def price_max(self) -> Decimal | None:
        """Y hệt price_min, nhưng cho Price Max qua cột Cell Max — xem
        docstring price_min ở trên."""
        value, _ = self._resolve_external_or_local(
            self.has_external_price_max, "_EXTERNAL_PRICE_MAX_RESOLVED", "PRICE_MAX",
            "Price Max", "Cell Max", "giá trần",
        )
        return value

    @property
    def external_price_max_warning(self) -> str | None:
        _, warning = self._resolve_external_or_local(
            self.has_external_price_max, "_EXTERNAL_PRICE_MAX_RESOLVED", "PRICE_MAX",
            "Price Max", "Cell Max", "giá trần",
        )
        return warning

    @property
    def discount_amount(self) -> Decimal:
        return _to_decimal(self.row.get("DISCOUNT_AMOUNT"), Decimal(0))

    @property
    def round_decimals(self) -> int:
        return _to_int(self.row.get("ROUND_DECIMALS"), 6)

    @property
    def always_undercut(self) -> bool:
        return _is_checked(self.row.get("ALWAYS_UNDERCUT"))

    @property
    def min_purchase_base(self) -> Decimal | None:
        return _to_decimal(self.row.get("MIN_PURCHASE_BASE"))

    @property
    def min_purchase_coef(self) -> Decimal:
        return _to_decimal(self.row.get("MIN_PURCHASE_COEF"), Decimal(1))

    @property
    def competitor_stock_min(self) -> float | None:
        v = self.row.get("COMPETITOR_STOCK_MIN")
        return float(v) if v else None

    @property
    def competitor_min_rating_count(self) -> float | None:
        v = self.row.get("COMPETITOR_MIN_RATING_COUNT")
        return float(v) if v else None

    @property
    def competitor_min_feedback_percent(self) -> float | None:
        v = self.row.get("COMPETITOR_MIN_FEEDBACK_PERCENT")
        return float(v) if v else None

    @property
    def seller_blacklist(self) -> set[str]:
        return _to_set(self.row.get("SELLER_BLACKLIST")) | {"CNLTeam"}  # luôn tự loại chính mình khỏi danh sách đối thủ

    @property
    def title_exclude_keywords(self) -> set[str]:
        return _to_set(self.row.get("TITLE_EXCLUDE_KEYWORDS"), lower=True)

    @property
    def title_require_keywords(self) -> set[str]:
        return _to_set(self.row.get("TITLE_REQUIRE_KEYWORDS"), lower=True)

    @property
    def create_new_enabled(self) -> bool:
        return _is_checked(self.row.get("ALLOW_RECREATE_ON_RATE_LIMIT"))

    @property
    def relax_seconds(self) -> int | None:
        """Cấu hình cho CẢ VÒNG CHẠY (nghỉ sau khi xong hết sản phẩm), không
        phải riêng dòng này — xem main.py nơi tổng hợp giá trị lớn nhất giữa
        mọi sản phẩm đang bật. None nếu để trống (dùng mặc định .env)."""
        v = self.row.get("RELAX_SECONDS")
        return _to_int(v, None) if v else None


async def _write_result(sheets: SheetsClient, index: int, note: str, link: str | None, expected_own_url: str) -> None:
    """SheetsClient dùng googleapiclient đồng bộ — chạy trong thread pool mặc
    định của asyncio để không chặn event loop trong lúc chờ HTTP.

    `expected_own_url` = OWN_LISTING_URL đọc được lúc ĐẦU chu kỳ (từ `row`),
    dùng để write_result tự xác minh dòng chưa bị đổi thứ tự trước khi ghi
    (xem sheets_client._resolve_sheet_row) — bug thật đã gặp 2026-09-16."""
    await asyncio.to_thread(sheets.write_result, index, note, link, expected_own_url)


async def _save_snapshot(row_index: int, own_listing_url: str, offer: OwnOffer) -> None:
    """offer_cache dùng I/O file đồng bộ — chạy trong thread pool, cùng lý do
    và cùng quy ước với _write_result ở trên (không chặn event loop lúc nhiều
    dòng đang xử lý song song, xem main.py asyncio.gather)."""
    await asyncio.to_thread(offer_cache.save_snapshot, row_index, own_listing_url, offer)


async def _load_snapshot(row_index: int, expected_own_listing_url: str) -> tuple[OwnOffer, str | None] | None:
    return await asyncio.to_thread(offer_cache.load_snapshot, row_index, expected_own_listing_url)


async def _mark_pending_link(row_index: int, link: str) -> None:
    await asyncio.to_thread(offer_cache.mark_pending_link, row_index, link)


# Khoảng đơn giá Eldorado chấp nhận (lỗi 400 "must fall in range between 0.00001 and 20000").
MIN_VALID_PRICE = Decimal("0.00001")
MAX_VALID_PRICE = Decimal("20000")


async def _compute_target(
    cfg: RowConfig, offer: OwnOffer, client: EldoradoClient
) -> tuple[Decimal, int, int, list[str]]:
    """Tính giá/stock/minQty MỚI + note mô tả đối thủ — dùng chung cho cả
    luồng bình thường (offer còn sống) lẫn luồng phục hồi sau 404
    (_recover_missing_offer, tính trên offer LẤY TỪ SNAPSHOT thay vì fetch
    trực tiếp, nhưng công thức tính giá phải giống hệt nhau, không được lệch)."""
    compare_url = client.build_compare_url(offer, cfg.compare_url)
    raw_competitors = await client.get_competitors(compare_url)
    qualifying, below_floor = eldo.filter_competitors(
        raw_competitors,
        blacklist=cfg.seller_blacklist,
        min_stock=cfg.competitor_stock_min,
        min_feedback=cfg.competitor_min_rating_count,
        tile_feedback=cfg.competitor_min_feedback_percent,
        floor_price=cfg.price_min,
        exclude_keywords=cfg.title_exclude_keywords,
        require_keywords=cfg.title_require_keywords,
    )
    cheapest = eldo.pick_cheapest(qualifying)

    new_price = pricing.calculate_new_price(
        current_price=offer.price,
        min_competitor_price=cheapest.price if cheapest else None,
        discount_amount=cfg.discount_amount,
        price_min=cfg.price_min,
        price_max=cfg.price_max,
        undercut_from_competitor=cfg.always_undercut,
        round_decimals=cfg.round_decimals,
        offer_type=offer.offer_type or offer.category,
    )

    new_stock = cfg.stock
    stock_held_note = None
    if cfg.min_stock_update is not None and offer.quantity >= cfg.min_stock_update:
        if new_stock != offer.quantity:
            stock_held_note = (
                f"⏸️ Stock giữ nguyên={offer.quantity} (chưa xuống dưới ngưỡng "
                f"Min Stock Update={cfg.min_stock_update}, dù Stock trong sheet={new_stock})"
            )
        new_stock = offer.quantity

    new_min_qty = offer.min_quantity
    if cfg.min_purchase_base is not None and new_price > 0:
        new_min_qty = pricing.find_min_quantity(cfg.min_purchase_base, new_price, cfg.min_purchase_coef)
        new_min_qty = pricing.keep_min_quantity(offer.min_quantity, new_min_qty, config.MIN_QTY_TOLERANCE)

    note_lines = [
        f"Giá: {offer.price} -> {new_price} | Stock: {offer.quantity} -> {new_stock} | "
        f"minQty: {offer.min_quantity} -> {new_min_qty}"
    ]
    if stock_held_note:
        note_lines.append(stock_held_note)
    if cheapest:
        note_lines.append(f"Đối thủ rẻ nhất hợp lệ: {cheapest.seller} = {cheapest.price}")
    else:
        note_lines.append("Không có đối thủ Eldorado nào đạt điều kiện để tính giá.")
    if below_floor:
        preview = ", ".join(f"{m.seller}={m.price}" for m in below_floor[:5])
        note_lines.append(f"⚠️ {len(below_floor)} đối thủ giá THẤP HƠN giá sàn (bị loại khi tính giá): {preview}")
    if cfg.external_price_min_warning:
        note_lines.append(cfg.external_price_min_warning)
    if cfg.external_price_max_warning:
        note_lines.append(cfg.external_price_max_warning)

    return new_price, new_stock, new_min_qty, note_lines


async def _heal_missing_attributes(row: ProductRow, cfg: "RowConfig", offer: OwnOffer) -> None:
    """`attributes` rỗng ở Currency, hoặc ở bất kỳ loại offer nào Eldorado vừa
    từ chối vì thiếu attribute -> lấy lại từ snapshot cũ / Compare URL TRƯỚC khi lưu snapshot mới (nếu không,
    snapshot tốt bị ghi đè bằng bản rỗng) và trước PUT/POST (xem
    offer_cache.recover_attributes). Sửa tại chỗ `offer`."""
    if not writer.has_empty_attributes(offer):
        return
    if (offer.offer_type or offer.category) != "Currency" and not writer.lacks_required_attributes(offer):
        return
    sheet_value = (parse_qs(urlparse(cfg.compare_url).query).get("attribute_value_id") or [None])[0]
    found = await asyncio.to_thread(
        offer_cache.recover_attributes, row.index, cfg.own_listing_url,
        offer.offer_type or offer.category, offer.game_id, offer.category, sheet_value
    )
    if found is None:
        # Bình thường với game không có attribute (vd Diablo 4 gold) -> chỉ info.
        logger.info("[heal] Dòng %s: offer %s không có attribute để khôi phục", row.index, offer.offer_id)
        return
    attrs, source = found
    offer.raw_offer["attributes"] = attrs
    offer.attributes_raw = copy.deepcopy(attrs)
    logger.warning("[heal] Dòng %s: Eldorado trả attributes rỗng -> khôi phục từ %s", row.index, source)


async def _recover_missing_offer(
    row: ProductRow, cfg: RowConfig, sheets: SheetsClient, client: EldoradoClient
) -> None:
    """Offer đã 404 (chắc chắn bị xoá, không phải lỗi tạm thời) — thử TỰ TẠO
    LẠI từ snapshot đã lưu (offer_cache.py) thay vì chỉ báo lỗi bắt sửa tay.

    Bug thật đã gặp (2026-09-13, dòng "Mirror COTA"): 429 -> xoá + tạo lại
    offer mới thành công, nhưng ghi link mới về sheet thất bại -> mọi chu kỳ
    sau đọc lại link CŨ đã xoá -> 404 mãi mãi, không có cách nào tự hồi phục,
    phải sửa tay. Hàm này đóng vòng lặp đó lại.

    Dùng chung checkbox ALLOW_RECREATE_ON_RATE_LIMIT với luồng 429 (cùng ý
    nghĩa: "cho phép tool tự xoá/tạo lại offer khi cần") — không thêm cột
    riêng để tránh phải chạy lại setup_sheet_headers.py.

    Chặn spam tạo trùng: nếu snapshot đã có `pending_recreated_link` (đã
    từng tự tạo lại cho lần 404 này rồi, chỉ là chưa chắc ghi được vào sheet)
    thì KHÔNG tạo thêm offer mới — chỉ thử ghi lại đúng link đó vào sheet."""
    if not cfg.create_new_enabled:
        await _write_result(
            sheets, row.index,
            "Lỗi: không tìm thấy ID sản phẩm (offer đã bị xoá) — bật 'Allow Recreate on Rate Limit' "
            "để tool tự tạo lại offer mới, hoặc tự tạo lại tay rồi dán link vào My Listing URL.",
            None, cfg.own_listing_url,
        )
        return

    snapshot = await _load_snapshot(row.index, cfg.own_listing_url)
    if snapshot is None:
        await _write_result(
            sheets, row.index,
            "Lỗi: không tìm thấy ID sản phẩm (offer đã bị xoá) và không có dữ liệu backup để tự tạo lại "
            "— cần tự tạo lại tay rồi dán link mới vào My Listing URL.",
            None, cfg.own_listing_url,
        )
        return

    snapshot_offer, pending_link = snapshot

    if pending_link:
        await _write_result(
            sheets, row.index,
            f"⚠️ Offer đã bị xoá — đã tự tạo lại offer mới trước đó nhưng chưa ghi được vào sheet, đang thử ghi lại: {pending_link}",
            pending_link, cfg.own_listing_url,
        )
        return

    await _heal_missing_attributes(row, cfg, snapshot_offer)
    new_price, new_stock, new_min_qty, note_lines = await _compute_target(cfg, snapshot_offer, client)

    if config.DRY_RUN:
        note_lines.insert(0, "[DRY RUN] Offer đã bị xoá — sẽ tự tạo lại offer mới (chưa làm thật).")
        await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
        return

    try:
        new_link, create_status = await writer.recreate_offer_from_snapshot(
            client, snapshot_offer, new_price, new_stock, new_min_qty, image_url=cfg.image_url
        )
    except writer.CreateCooldownError as e:
        note_lines.insert(0, f"⏳ Offer đã bị xoá — CHƯA tạo lại: {e}. Cần bán gấp thì tạo tay rồi dán link vào My Listing URL.")
        await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
        return
    except writer.MissingAttributesError as e:
        note_lines.insert(0, f"❌ Offer đã bị xoá, CHƯA tạo lại: {e}")
        await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
        return
    except ImageError as e:
        note_lines.insert(0, f"❌ Offer đã bị xoá, tự tạo lại THẤT BẠI do lỗi ảnh: {e} — sửa Image URL rồi tool sẽ thử lại ở chu kỳ sau.")
        await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
        return
    if not new_link:
        note_lines.insert(0, f"❌ Offer đã bị xoá, tự tạo lại THẤT BẠI (status {create_status}){writer.create_failure_hint(create_status)} — cần bán gấp thì tạo tay.")
        await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
        return

    # Ghi pending TRƯỚC khi thử ghi sheet — nếu tiến trình crash ngay sau
    # đây, link vẫn còn trong cache để lần chạy sau không tạo trùng thêm.
    await _mark_pending_link(row.index, new_link)
    note_lines.insert(0, "✅ Offer đã bị xoá -> đã TỰ TẠO LẠI offer mới thành công, đã cập nhật My Listing URL.")
    # own_listing_url gốc (trước khi bị xoá) vẫn còn đúng dòng vật lý cần ghi
    # — link MỚI chỉ để cập nhật cột My Listing URL, không dùng để đối chiếu.
    await _write_result(sheets, row.index, "\n".join(note_lines), new_link, cfg.own_listing_url)


async def process_product(row: ProductRow, sheets: SheetsClient, client: EldoradoClient) -> None:
    cfg = RowConfig(row)
    if not cfg.is_checked_enabled:
        return  # bỏ qua thật sự im lặng — đây là trạng thái "cố ý tắt", không phải lỗi
    if not cfg.enabled:
        # Đã tích Enabled nhưng thiếu link bắt buộc — trước đây bị bỏ qua
        # HOÀN TOÀN im lặng (không ghi gì vào Status), khiến staff không
        # biết vì sao dòng không bao giờ chạy. Giờ báo lỗi rõ ràng.
        await _write_result(sheets, row.index, "Lỗi: đã tích Enabled nhưng thiếu My Listing URL hoặc Compare URL", None, cfg.own_listing_url)
        return

    try:
        offer_id, offer_type = eldo.parse_offer_link(cfg.own_listing_url)
        if not offer_id:
            await _write_result(sheets, row.index, "Lỗi: không đọc được offer_id từ OWN_LISTING_URL", None, cfg.own_listing_url)
            return

        try:
            offer, urls = await client.get_own_offer(offer_id, offer_type)
        except OfferNotFoundError:
            await _recover_missing_offer(row, cfg, sheets, client)
            return

        await _heal_missing_attributes(row, cfg, offer)
        await _save_snapshot(row.index, cfg.own_listing_url, offer)

        new_price, new_stock, new_min_qty, note_lines = await _compute_target(cfg, offer, client)
        if not (MIN_VALID_PRICE <= new_price <= MAX_VALID_PRICE):
            # Log 2026-11-22 23:49: giá tính ra 0.0 -> Eldorado 400 "Invalid offer unit
            # price" ở cả PUT lẫn POST. Không gửi lệnh nào; ghi lại số liệu để tìm nguyên nhân.
            logger.error(
                "[%s] Giá tính ra %s ngoài khoảng hợp lệ [%s, %s] — bỏ qua chu kỳ. price_min=%r price_max=%r "
                "giá hiện tại=%s", cfg.name, new_price, MIN_VALID_PRICE, MAX_VALID_PRICE,
                cfg.price_min, cfg.price_max, offer.price,
            )
            note_lines.insert(0, (
                f"⚠️ Giá tính ra {new_price} nằm ngoài khoảng Eldorado cho phép ({MIN_VALID_PRICE}–{MAX_VALID_PRICE}) "
                f"— KHÔNG gửi lệnh nào, chu kỳ sau thử lại. Kiểm tra ô Price Min/Max (đang đọc: min={cfg.price_min}, max={cfg.price_max})."
            ))
            await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
            return
        update_price = new_price != offer.price
        update_stock = new_stock != offer.quantity
        update_min_qty = new_min_qty != offer.min_quantity

        if not (update_price or update_stock or update_min_qty):
            note_lines.insert(0, "💤 Không có thay đổi.")
            await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
            return

        if config.DRY_RUN:
            note_lines.insert(0, "[DRY RUN] Sẽ cập nhật (chưa ghi thật lên Eldorado).")
            await _write_result(sheets, row.index, "\n".join(note_lines), None, cfg.own_listing_url)
            return

        only_price_changed = update_price and not update_stock and not update_min_qty
        success, message, link = await writer.apply_update(
            client, offer, urls, new_price, new_stock, new_min_qty,
            price_changed=update_price, only_price_changed=only_price_changed,
            allow_create_new=True, create_new_enabled=cfg.create_new_enabled,
            image_url=cfg.image_url,
        )
        if link:
            # apply_update trả link nghĩa là VỪA xoá + tạo lại offer mới do
            # 429 (xem writer.create_new_offer) — offer CŨ đã bị xoá thật.
            # Phải đánh dấu pending TRƯỚC khi ghi sheet, giống hệt luồng
            # phục hồi 404 ở _recover_missing_offer: nếu _write_result bên
            # dưới thất bại (kể cả sau khi đã retry), chu kỳ sau gặp 404 sẽ
            # thấy pending link này và KHÔNG tạo thêm 1 offer trùng nữa —
            # đây chính là bug thật đã gặp (dòng "Mirror COTA", 2026-09-13),
            # thiếu bước này thì luồng 404 vẫn có thể tạo offer trùng.
            await _mark_pending_link(row.index, link)
        note_lines.insert(0, message if message.startswith("⏳") else ("✅ " if success else "❌ ") + message)
        # cfg.own_listing_url là URL CŨ đọc từ đầu chu kỳ, vẫn đúng để đối
        # chiếu dòng vật lý — `link` (nếu có) chỉ dùng để ghi đè cột My
        # Listing URL sang offer mới, xem write_result.
        await _write_result(sheets, row.index, "\n".join(note_lines), link, cfg.own_listing_url)

    except EldoradoApiError as e:
        logger.error("[%s] Lỗi Eldorado API: %s", cfg.name, e)
        await _write_result(sheets, row.index, f"Lỗi: {e}", None, cfg.own_listing_url)
    except Exception as e:
        logger.exception("[%s] Lỗi không mong đợi khi xử lý sản phẩm", cfg.name)
        await _write_result(sheets, row.index, f"Lỗi không xác định: {e}", None, cfg.own_listing_url)
