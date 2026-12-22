"""
Stock RT - Corporate Event Provider (Cổng Sự Kiện Chốt Quyền GDKHQ)
Kiểm tra lịch sự kiện doanh nghiệp từ VNDirect Finfo API (RAM Cache TTL 6 giờ)
và phân loại chuẩn theo cơ học thanh toán T+2 tại Việt Nam:
- Nhóm Pha loãng / Giam vốn CP chờ về (STOCKDIV, BONUS, ISSUESHARE / quyền mua):
  Chặn mở mua mới T+ trong cửa sổ chết thanh toán T-3 đến T-1 phiên giao dịch
  trước ngày GDKHQ (effectiveDate) — tránh ép lăn chốt hoặc hứng lực xả né quyền.
- Nhóm Cổ tức tiền mặt thông thường (CASHDIV):
  Chỉ gắn ghi chú tham khảo (tự động điều chỉnh giá & thuế 5%), không khóa mua.
"""

from datetime import date, datetime, timedelta
import logging
import time
from typing import Any, Dict, List, Optional

from backend.constants.urls import build_vndirect_events_url
from backend.utils.network import fetch_json
from backend.utils.time_utils import VN_UTC_OFFSET_SEC

logger = logging.getLogger('corporate_event_provider')

_EVENT_CACHE: Dict[str, Dict[str, Any]] = {}
_EVENT_CACHE_TTL_SEC = 6 * 3600  # 6 giờ

# Mã loại sự kiện gây pha loãng / chôn vốn cổ phiếu chờ về trên HOSE/HNX/UPCoM
_DILUTION_EVENT_TYPES = {
    'STOCKDIV',
    'BONUS',
    'ISSUESHARE',
    'RIGHTISSUE',
    'ESOP',
    'SPLIT',
}

_DILUTION_KEYWORDS = (
    'cổ tức bằng cổ phiếu',
    'thưởng cổ phiếu',
    'phát hành cổ phiếu thưởng',
    'quyền mua',
    'chào bán thêm',
    'phát hành thêm',
    'tăng vốn cổ phần từ nguồn vốn chủ',
)

_CASH_DIV_TYPES = {'CASHDIV', 'DIVIDEND'}


def _parse_iso_date(date_str: str) -> Optional[date]:
  """Parse chuỗi YYYY-MM-DD (hoặc ISO datetime) sang datetime.date."""
  if not date_str:
    return None
  raw = str(date_str).strip()[:10]
  try:
    return datetime.strptime(raw, '%Y-%m-%d').date()
  except ValueError:
    return None


def _get_vn_today() -> date:
  now_vn = time.gmtime(time.time() + VN_UTC_OFFSET_SEC)
  return date(now_vn.tm_year, now_vn.tm_mon, now_vn.tm_mday)


def _trading_days_until(start: date, target: date) -> int:
  """Đếm số phiên giao dịch (bỏ T7, CN) từ start đến target. Âm nếu target đã qua."""
  if target == start:
    return 0
  step = 1 if target > start else -1
  cur = start
  count = 0
  while cur != target:
    cur += timedelta(days=step)
    if cur.weekday() < 5:
      count += step
  return count


def _classify_event(row: Dict[str, Any]) -> str:
  """Phân loại sự kiện: 'DILUTION' | 'CASH_DIV' | 'OTHER'."""
  etype = str(row.get('type') or '').strip().upper()
  desc = str(row.get('typeDesc') or '').strip().lower()
  note = str(row.get('note') or '').strip().lower()
  combined = f'{desc} {note}'

  if etype in _DILUTION_EVENT_TYPES or any(kw in combined for kw in _DILUTION_KEYWORDS):
    return 'DILUTION'
  if etype in _CASH_DIV_TYPES or 'cổ tức bằng tiền' in combined:
    return 'CASH_DIV'
  return 'OTHER'


def fetch_corporate_events(ticker: str, size: int = 8) -> List[Dict[str, Any]]:
  """Lấy danh sách sự kiện doanh nghiệp gần nhất của mã (RAM Cache 6 giờ)."""
  sym = (ticker or '').strip().upper()
  if not sym:
    return []

  now = time.time()
  cached = _EVENT_CACHE.get(sym)
  if cached and (now - cached['ts'] < _EVENT_CACHE_TTL_SEC):
    return cached['rows']

  try:
    resp = fetch_json(build_vndirect_events_url(sym, size=size), timeout=3.5)
    rows = resp.get('data') if isinstance(resp, dict) else []
    if not isinstance(rows, list):
      rows = []
  except Exception as e:
    logger.debug('Không thể tải sự kiện doanh nghiệp cho %s: %s', sym, e)
    # Nếu có cache cũ thì trả về tạm để tránh mất dữ liệu
    if cached:
      return cached['rows']
    return []

  _EVENT_CACHE[sym] = {'ts': now, 'rows': rows}
  return rows


def check_gdkhq_dead_zone(
    ticker: str,
    as_of_date: Optional[date] = None,
    block_trading_days_before: int = 3,
    events: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
  """
  Kiểm tra cửa sổ chết thanh toán T+2 trước ngày GDKHQ (effectiveDate):
  - Chỉ KHÓA MUA T+ (`isBlocked = True`) khi có sự kiện pha loãng/giam vốn
    (STOCKDIV, BONUS, quyền mua...) nằm trong [T-3 .. T-1] phiên giao dịch
    trước ngày GDKHQ (tức 1 <= trading_days_until <= block_trading_days_before).
  - Ngày T-10 .. T-4 trước GDKHQ: chỉ gắn thông tin (`isUpcomingSoon = True`),
    KHÔNG chặn sóng kéo trước chốt quyền.
  - Cổ tức tiền mặt thông thường (`CASH_DIV`): chỉ ghi chú tham khảo, KHÔNG chặn mua.
  """
  sym = (ticker or '').strip().upper()
  today = as_of_date or _get_vn_today()
  rows = events if events is not None else fetch_corporate_events(sym)

  result: Dict[str, Any] = {
      'symbol': sym,
      'isBlocked': False,
      'hasUpcomingDilutionEvent': False,
      'hasCashDividendNote': False,
      'tradingDaysToExDate': None,
      'effectiveDate': '',
      'eventType': '',
      'eventDesc': '',
      'eventNote': '',
      'reason': '',
  }

  nearest_dilution = None
  nearest_cash = None

  for row in rows:
    if not isinstance(row, dict):
      continue
    eff_dt = _parse_iso_date(row.get('effectiveDate', ''))
    if not eff_dt:
      continue
    t_days = _trading_days_until(today, eff_dt)
    # Chỉ xét sự kiện sắp tới hoặc vừa GDKHQ hôm nay
    if t_days < 0 or t_days > 15:
      continue

    kind = _classify_event(row)
    if kind == 'DILUTION':
      if nearest_dilution is None or t_days < nearest_dilution[0]:
        nearest_dilution = (t_days, eff_dt, row)
    elif kind == 'CASH_DIV':
      if nearest_cash is None or t_days < nearest_cash[0]:
        nearest_cash = (t_days, eff_dt, row)

  if nearest_dilution:
    t_days, eff_dt, row = nearest_dilution
    result['hasUpcomingDilutionEvent'] = True
    result['tradingDaysToExDate'] = t_days
    result['effectiveDate'] = eff_dt.strftime('%Y-%m-%d')
    result['eventType'] = str(row.get('type') or '').strip().upper()
    result['eventDesc'] = str(row.get('typeDesc') or '').strip()
    result['eventNote'] = str(row.get('note') or '').strip()

    if 1 <= t_days <= block_trading_days_before:
      result['isBlocked'] = True
      result['reason'] = (
          f"Sắp GDKHQ {result['eventDesc']} ({result['eventNote']}) vào {result['effectiveDate']} "
          f"(còn {t_days} phiên — nằm trong cửa sổ chết T+2, tránh bị giam vốn CP thưởng/hứng lực xả né quyền)."
      )
    elif t_days == 0:
      result['reason'] = (
          f"Hôm nay ({result['effectiveDate']}) là ngày GDKHQ {result['eventDesc']} ({result['eventNote']})."
      )
    else:
      result['reason'] = (
          f"Lưu ý sự kiện {result['eventDesc']} ({result['eventNote']}) GDKHQ ngày {result['effectiveDate']} "
          f"(còn {t_days} phiên, chưa vào cửa sổ chặn T-3..T-1)."
      )
  elif nearest_cash:
    t_days, eff_dt, row = nearest_cash
    result['hasCashDividendNote'] = True
    result['tradingDaysToExDate'] = t_days
    result['effectiveDate'] = eff_dt.strftime('%Y-%m-%d')
    result['eventType'] = str(row.get('type') or '').strip().upper()
    result['eventDesc'] = str(row.get('typeDesc') or '').strip()
    result['eventNote'] = str(row.get('note') or '').strip()
    result['reason'] = (
        f"Ghi chú cổ tức tiền mặt ({result['eventNote']}) GDKHQ ngày {result['effectiveDate']} "
        f"(còn {t_days} phiên, điều chỉnh giá tham chiếu & thuế 5%, không chặn mua)."
    )

  return result
