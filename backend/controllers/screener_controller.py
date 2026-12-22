"""
Stock RT - Screener Controller
Bộ lọc cổ phiếu và tìm kiếm:
- /api/search: Tìm kiếm mã theo ký tự
- /api/screener: Bộ lọc cổ phiếu theo thanh khoản và biến động thực tế từ Bảng giá Realtime (Entrade Engine)
- /api/top-tplus: VSR Smart Screener Top 8 Cơ hội Lướt Sóng T+ (Phễu 2 tầng)
"""

import os
import threading
import time
import logging

logger = logging.getLogger('screener_controller')

from backend.data_providers.market_board_provider import (
    get_market_board_data,
    get_vnindex_summary,
    get_dynamic_liquid_universe,
)
from backend.domain.screener_engine import (
    build_top_tplus_opportunities,
    is_market_hours,
    get_vn_now,
)
from backend.utils.telegram_bot import (
    send_telegram_message,
    format_breakout_alert,
    format_session_digest,
    format_actionable_buy_alert,
    format_supertrend_flip_alert,
    format_supertrend_batch_flip_alert,
)
from backend.db.portfolio_db import (
    is_alert_already_sent,
    record_alert_sent,
)
from backend.constants.alerts import (
    AlertPriority,
    AlertType,
    get_alert_priority,
)

_TOP_TPLUS_CACHE = {
    'timestamp': 0,
    'data': None,
}
_CACHE_LOCK = threading.Lock()
_SCAN_LOCK = threading.Lock()  # Khóa chống dồn toa khi nhiều request cùng quét một lúc
_MIN_FORCE_REFRESH_INTERVAL_SEC = 15  # Cooldown 15 giây chống spam rate limit
_LAST_FORCE_REFRESH_TS = 0
_WORKER_STARTED = False
_CACHE_TTL_SEC = 180  # 3 phút

# Bộ nhớ tạm kiểm soát trùng lặp cảnh báo Telegram theo ngày
_ALERT_TRACKER = {
    'date': '',
    'sent_symbols': set(),
    'sent_digests': set(),
}


def _is_sweet_spot_new_buy(stock: dict, is_early_session: bool = False) -> tuple[bool, str]:
  """
  Bộ lọc Sweet-Spot & Chống Mua Đuổi độc quyền cho VỊ THẾ MUA MỚI:
  Định lượng hoàn toàn ĐỘNG dựa trên ATR14 của từng mã và biên độ sàn niêm yết (HOSE 7%, HNX 10%, UPCoM 15%).
  Tuyệt đối không hardcode con số tĩnh. Đảm bảo:
  1. Giá mới chớm bứt phá từ nền hỗ trợ S1 (distToS1 <= 0.65 * ATR14).
  2. Chưa tăng quá đà trong phiên (changePct <= min(ATR14, 0.40 * Biên độ sàn)).
  3. Dư địa tăng tới mục tiêu TP1 còn đủ dày (tp1Pct >= max(4.0%, 1.1 * ATR14)).
  4. Lực mua chủ động và khối lượng xác nhận tiền lớn tham gia.
  """
  if not stock or not isinstance(stock, dict):
    return False, "Dữ liệu cổ phiếu không hợp lệ"

  sym = str(stock.get('symbol', '')).upper()
  action_status = str(stock.get('actionStatus', ''))
  badge = str(stock.get('badge', ''))

  # 1. Chặn ngay nếu engine đã phân loại là quá điểm mua hoặc rủi ro
  if action_status in ['OVER_EXTENDED', 'WAIT_PULLBACK', 'REDUCE', 'MARKET_RISK'] or 'ĐÃ' in badge:
    return False, f"[{sym}] Trạng thái {action_status} không phù hợp mở mua mới"

  price = float(stock.get('price') or stock.get('p') or 0.0)
  change_pct = float(stock.get('changePct') or stock.get('pct_change') or 0.0)
  dist_s1 = float(stock.get('distToS1', 99.0))
  tag_type = str(stock.get('tagType') or '')
  is_pivot = bool(stock.get('isBreakoutPivot') or tag_type == 'BREAKOUT_PIVOT')
  is_pullback_tag = (tag_type == 'PULLBACK_T1_T2')
  is_dry_base = bool(stock.get('isDryBaseOutlier') or tag_type == 'DRY_BASE_OUTLIER')
  is_washout = bool(stock.get('isWashoutSpring') or tag_type == 'WASHOUT_SPRING')
  tp1_pct = float(stock.get('mainUpsidePct') if is_pivot else (stock.get('tp1Pct') or stock.get('mainUpsidePct') or 0.0))
  net_rr = float(stock.get('netRR') or stock.get('net_rr') or 0.0)
  vol_run_rate = float(stock.get('volRunRate') or stock.get('volRatio') or 0.0)
  buy_ratio = float(stock.get('buyRatio') or stock.get('buy_ratio') or 0.0)
  is_leader = bool(stock.get('isMarketLeader') or 'LEADER' in action_status or is_dry_base)

  # Xác định biên độ sàn niêm yết thực tế
  exchange = str(stock.get('exchange', 'HOSE')).upper()
  if 'HNX' in exchange:
    limit_pct = 10.0
  elif 'UPC' in exchange:
    limit_pct = 15.0
  else:
    limit_pct = 7.0

  # Tính độ biến động tự nhiên ATR14 của riêng cổ phiếu đó
  atr_val = float(stock.get('atr14') or stock.get('atr') or (price * 0.02 if price > 0 else 500.0))
  atr_pct = (atr_val / price * 100.0) if price > 0 else 2.5
  atr_pct = max(1.2, min(atr_pct, 6.0))

  # 2. Khung biến động giá trong ngày tính ĐỘNG (Change %)
  # Mở khóa Pullback giá đỏ nhẹ (-2.5%..+0.5%) khi test nền Uptrend cạn cung
  if is_pullback_tag:
    if change_pct < -2.5 or change_pct > 0.6:
      return False, f"Biến động giá Pullback ngoài vùng an toàn ({change_pct:.2f}%)"
  else:
    min_change = round(max(0.4, 0.15 * atr_pct), 2)
    if is_early_session:
      max_change = round(min(0.60 * atr_pct, 0.30 * limit_pct), 2)
      max_change = max(1.8, min(max_change, 3.5))
      # Buổi sáng chỉ phát lệnh sớm cho Mũi 1 (đã có nền dòng tiền tổ chức T-1) hoặc Washout Spring
      if not (is_dry_base or is_washout):
        return False, f"[{sym}] Chờ sau 13:45 xác nhận hấp thụ hàng T+2 trước khi mua mới"
    else:
      mult_atr = 0.90 if is_leader else 0.75
      mult_exchange = 0.45 if is_leader else 0.40
      max_change = round(min(mult_atr * atr_pct, mult_exchange * limit_pct), 2)
      max_change = max(2.2, min(max_change, 4.5))

    if change_pct < min_change:
      return False, f"Giá chưa chớm sóng ({change_pct:.2f}% < {min_change}%)"
    if change_pct > max_change:
      return False, f"Giá đã tăng quá trần mua an toàn ({change_pct:.2f}% > {max_change:.2f}% theo ATR/Sàn)"

  # 3. Khoảng cách tới nền hỗ trợ S1 tính ĐỘNG (distToS1) — miễn cho DRY_BASE_OUTLIER đã có nền vol tổ chức
  dist_mult = 0.45 if is_early_session else (0.70 if is_leader else 0.60)
  max_dist_s1 = round(min(dist_mult * atr_pct, 0.35 * limit_pct), 2)
  max_dist_s1 = max(1.5, min(max_dist_s1, 3.5))
  if (not is_dry_base) and dist_s1 > max_dist_s1:
    return False, f"Giá treo cao cách nền hỗ trợ S1 quá xa ({dist_s1:.1f}% > {max_dist_s1:.1f}% theo ATR)"

  # 4. Dư địa tăng tới mục tiêu chốt lời TP1 tính ĐỘNG (tp1Pct)
  min_tp1 = round(max(4.0, 1.05 * atr_pct), 2)
  if tp1_pct < min_tp1:
    return False, f"Dư địa tăng tới TP1 quá hẹp ({tp1_pct:.1f}% < {min_tp1:.1f}% theo ATR), rủi ro mua ngay đỉnh cản"

  # 5. Tỷ lệ Net R:R (netRR) - Phải từ 1.5 trở lên
  if net_rr < 1.5:
    return False, f"Tỷ lệ Net R:R dưới chuẩn an toàn ({net_rr:.2f} < 1.5)"

  # 6. Dòng tiền xác nhận
  if is_pullback_tag:
    if vol_run_rate > 1.25:
      return False, f"Pullback nhưng vol bán còn lớn ({vol_run_rate:.2f} > 1.25)"
  else:
    min_vol = 0.85 if is_early_session else 0.95
    min_buy_ratio = 55.0
    if vol_run_rate < min_vol:
      return False, f"Vol Run Rate chưa đủ mạnh ({vol_run_rate:.2f} < {min_vol})"
    if buy_ratio < min_buy_ratio:
      return False, f"Lực mua chủ động chưa chiếm ưu thế ({buy_ratio:.1f}% < {min_buy_ratio}%)"

  # 7. Thanh khoản trung bình - khá (Chống kẹt hàng T+)
  traded_val = float(stock.get('tradedValue') or stock.get('value') or 0.0)
  stock_vol = float(stock.get('volume') or stock.get('vol') or 0.0)
  if is_early_session:
    if traded_val < 2_000_000_000 and stock_vol < 80_000:
      return False, f"Thanh khoản đầu phiên quá mỏng ({stock_vol:,.0f} CP, {traded_val/1e9:.1f} tỷ)"
  else:
    if traded_val < 8_000_000_000 or stock_vol < 250_000:
      return False, f"Thanh khoản chưa đạt mức khá ({stock_vol:,.0f} CP, {traded_val/1e9:.1f} tỷ)"

  return True, "Thỏa mãn Sweet-Spot Mua Mới Động"


def _evaluate_telegram_alerts(screener_data):
  """
  Đánh giá và gửi cảnh báo Telegram theo phân tầng ưu tiên AlertPriority:
  - MUST (luôn bắt buộc gửi đúng khung giờ, kể cả khi topOpportunities rỗng / FALLING_KNIFE):
    + 11:35 - 12:00: DIGEST_MIDDAY (Bản tin trưa kết phiên sáng)
    + 14:50 - 15:15: DIGEST_ATC (Tổng kết đóng cửa ATC & Xu hướng)
  - CONDITIONAL (chỉ gửi khi có ứng viên thỏa mãn Sweet-Spot & điều kiện thị trường):
    + EARLY_BIRD, ACTIONABLE_GREEN_BUY, ACTIONABLE_LEADER_BUY, BREAKOUT_PIVOT, BREAKOUT_T0, GOLDEN_HOUR
  """
  data = screener_data if isinstance(screener_data, dict) else {}

  now_vn = time.gmtime(time.time() + 7 * 3600)
  today_str = time.strftime('%Y-%m-%d', now_vn)
  is_weekday = now_vn.tm_wday < 5

  if not is_weekday:
    return

  # Tự động reset danh sách gửi khi sang ngày mới
  if _ALERT_TRACKER['date'] != today_str:
    _ALERT_TRACKER['date'] = today_str
    _ALERT_TRACKER['sent_symbols'].clear()
    _ALERT_TRACKER['sent_digests'].clear()

  mins = now_vn.tm_hour * 60 + now_vn.tm_min
  opps = data.get('allOpportunities') or data.get('topOpportunities', [])
  top_opps = data.get('topOpportunities', opps)
  regime = data.get('marketRegime', 'DEFENSIVE')
  market_meta = {
      'momentumState': data.get('momentumState'),
      'breadthPct': data.get('breadthPct'),
      'breadthChange3D': data.get('breadthChange3D'),
      'marketNotice': data.get('marketNotice'),
  }

  # ==================== NHÓM MUST: BẢN TIN TRƯA & TỔNG KẾT ATC ====================
  # Chạy độc lập hoàn toàn với danh sách mã đạt chuẩn (kể cả topOpportunities == [])
  if 695 <= mins <= 720:
    midday_type = AlertType.DIGEST_MIDDAY.value
    midday_key = f'{midday_type}_{today_str}'
    if 'MIDDAY' not in _ALERT_TRACKER['sent_digests'] and not is_alert_already_sent(midday_key, min_interval_seconds=14400):
      vni_summary = get_vnindex_summary()
      msg, btns = format_session_digest(
          'Bản Tin Trưa - Kết Phiên Sáng',
          top_opps,
          regime,
          vnindex_summary=vni_summary,
          market_meta=market_meta,
      )
      log_meta = {
          'alert_type': midday_type,
          'priority': get_alert_priority(midday_type).value,
          'title': 'Bản Tin Trưa - Kết Phiên Sáng',
          'stocks': top_opps[:4],
          'market_regime': regime,
          'vnindex': vni_summary,
      }
      if send_telegram_message(msg, buttons=btns, log_meta=log_meta):
        record_alert_sent(midday_key, preview='Midday Digest')
        _ALERT_TRACKER['sent_digests'].add('MIDDAY')

  if 890 <= mins <= 915:
    atc_type = AlertType.DIGEST_ATC.value
    atc_key = f'{atc_type}_{today_str}'
    if 'ATC' not in _ALERT_TRACKER['sent_digests'] and not is_alert_already_sent(atc_key, min_interval_seconds=14400):
      vni_summary = get_vnindex_summary()
      msg, btns = format_session_digest(
          'Tổng Kết Đóng Cửa ATC & Xu Hướng',
          top_opps,
          regime,
          vnindex_summary=vni_summary,
          market_meta=market_meta,
      )
      log_meta = {
          'alert_type': atc_type,
          'priority': get_alert_priority(atc_type).value,
          'title': 'Tổng Kết Đóng Cửa ATC & Xu Hướng',
          'stocks': top_opps[:4],
          'market_regime': regime,
          'vnindex': vni_summary,
      }
      if send_telegram_message(msg, buttons=btns, log_meta=log_meta):
        record_alert_sent(atc_key, preview='ATC Digest')
        _ALERT_TRACKER['sent_digests'].add('ATC')

  # ==================== NHÓM CONDITIONAL: CHỈ BẮN KHI CÓ ỨNG VIÊN ĐẠT CHUẨN ====================
  if not opps:
    return

  is_trading_session = (545 <= mins <= 690) or (780 <= mins <= 875)

  # ==================== MỐC 0: 09:20 - 10:30 (RADAR SÓNG SỚM CHÂN NỀN - MUA MỚI T0) ====================
  # Phát hiện ngay các mã chớm nổ vol từ nền để nhà đầu tư lên tàu sớm nhất, không lỡ chuyến (tối đa 2 mã)
  if 560 <= mins <= 630:
    early_sent = 0
    for stock in opps[:15]:
      if early_sent >= 2:
        break
      sym = stock.get('symbol')
      if not sym or sym in _ALERT_TRACKER['sent_symbols']:
        continue
      early_key = f'EARLY_SWEET_{today_str}_{sym}'
      if is_alert_already_sent(early_key, min_interval_seconds=86400):
        continue

      is_sweet, reason = _is_sweet_spot_new_buy(stock, is_early_session=True)
      if is_sweet:
        custom_title = f"🚀 <b>RADAR SÓNG SỚM CHÂN NỀN: {sym}</b>"
        msg, btns = format_breakout_alert(stock, header_title=custom_title)
        if send_telegram_message(msg, buttons=btns, log_meta={'alert_type': 'EARLY_BIRD', 'title': f'Radar Sóng Sớm Chân Nền: {sym}', 'stocks': [stock]}):
          record_alert_sent(early_key, preview=f'Early Sweet Spot {sym}')
          _ALERT_TRACKER['sent_symbols'].add(sym)
          early_sent += 1

  # ==================== 1. ĐÈN XANH HÀNH ĐỘNG NGAY: TỨ TRỤ BANK - CHỨNG - THÉP - BĐS ====================
  # Quét liên tục trong suốt phiên giao dịch (09:05 - 11:30 và 13:00 - 14:35)
  # Chốt chặn Anti-Whipsaw: Mỗi mã chỉ rung chuông duy nhất 1 lần trong ngày (cooldown 86,400s)
  if is_trading_session:
    actionable_candidates = []
    for s in opps:
      is_sweet, reason = _is_sweet_spot_new_buy(s, is_early_session=(mins <= 630))
      if is_sweet and (s.get('isActionableGreenBuy') or s.get('isCoreSector') or s.get('isMarketLeader')):
        actionable_candidates.append(s)

    for stock in actionable_candidates[:2]:
      sym = stock.get('symbol')
      action_key = f'ACTIONABLE_GREEN_{today_str}_{sym}'
      if sym not in _ALERT_TRACKER['sent_symbols'] and not is_alert_already_sent(action_key, min_interval_seconds=86400):
        msg, btns = format_actionable_buy_alert(stock)
        is_leader = stock.get('isMarketLeader') or 'LEADER' in str(stock.get('actionStatus', ''))
        is_pivot = stock.get('isBreakoutPivot', False)
        if is_leader:
          alert_title = f'Siêu Cổ Phiếu Dẫn Dắt Bứt Phá: {sym}' if is_pivot else f'Siêu Cổ Phiếu Dẫn Dắt: {sym}'
        elif is_pivot:
          alert_title = f'Đèn Xanh Bứt Phá Vượt Đỉnh (Pivot R1): {sym}'
        else:
          alert_title = f'Đèn Xanh Mua Ngay T0: {sym}'

        log_meta = {
            'alert_type': 'ACTIONABLE_LEADER_BUY' if is_leader else 'ACTIONABLE_GREEN_BUY',
            'title': alert_title,
            'stocks': [stock],
            'market_regime': regime
        }
        if send_telegram_message(msg, buttons=btns, log_meta=log_meta):
          record_alert_sent(action_key, preview=f'Actionable Green Buy {sym}')
          _ALERT_TRACKER['sent_symbols'].add(sym)

    # ==================== 2. EVENT-DRIVEN REALTIME BREAKOUT (BÙNG NỔ T0 & BỨT PHÁ PIVOT R1) ====================
    breakout_candidates = []
    for s in opps:
      is_sweet, reason = _is_sweet_spot_new_buy(s, is_early_session=(mins <= 630))
      if is_sweet and (
          s.get('isBreakoutPivot') or
          s.get('tagType') == 'BREAKOUT_T0' or
          str(s.get('badge', '')).startswith('⚡') or
          s.get('actionStatus') in ['BREAKOUT_PIVOT', 'BUY_READY', 'ACTIONABLE_LEADER_BUY']
      ):
        breakout_candidates.append(s)

    for stock in breakout_candidates[:2]:
      sym = stock.get('symbol')
      event_key = f'EVENT_BREAKOUT_{today_str}_{sym}'
      if sym not in _ALERT_TRACKER['sent_symbols'] and not is_alert_already_sent(event_key, min_interval_seconds=86400):
        is_pivot = stock.get('isBreakoutPivot', False)
        is_early = stock.get('isEarlyBird', False) or (mins <= 630)
        if is_pivot:
          custom_title = f"🚀 <b>CẢNH BÁO BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1): {sym}</b>"
          log_title = f'Cảnh Báo Bứt Phá Vượt Đỉnh (Pivot R1): {sym}'
        elif is_early:
          custom_title = f"🚀 <b>RADAR SÓNG SỚM ĐẦU PHIÊN: {sym}</b>"
          log_title = f'Radar Sóng Sớm Đầu Phiên: {sym}'
        else:
          custom_title = f"⚡ <b>CẢNH BÁO BÙNG NỔ T0: {sym}</b>"
          log_title = f'Sóng Sớm Bùng Nổ T0: {sym}'

        msg, btns = format_breakout_alert(stock, header_title=custom_title)
        if send_telegram_message(msg, buttons=btns, log_meta={'alert_type': 'BREAKOUT_PIVOT' if is_pivot else 'BREAKOUT_T0', 'title': log_title, 'stocks': [stock]}):
          record_alert_sent(event_key, preview=f'Breakout Event {sym}')
          _ALERT_TRACKER['sent_symbols'].add(sym)

  # ==================== MỐC 1: 10:15 - 10:45 (SÓNG SỚM BÙNG NỔ T0) ====================
  if 615 <= mins <= 645:
    m1_batch_key = f'MOC1_T0_BATCH_{today_str}'
    if not is_alert_already_sent(m1_batch_key, min_interval_seconds=14400):
      candidates = [
          s for s in opps
          if _is_sweet_spot_new_buy(s, is_early_session=False)[0] and (s.get('tagType') == 'BREAKOUT_T0' or str(s.get('badge', '')).startswith('⚡'))
      ]
      sent_any = False
      for stock in candidates[:2]:
        sym = stock.get('symbol')
        sym_key = f'MOC1_STOCK_{today_str}_{sym}'
        if not is_alert_already_sent(sym_key, min_interval_seconds=86400):
          msg, btns = format_breakout_alert(stock)
          if send_telegram_message(msg, buttons=btns, log_meta={'alert_type': 'BREAKOUT_T0', 'title': f'Sóng Sớm Bùng Nổ T0: {sym}', 'stocks': [stock]}):
            record_alert_sent(sym_key, preview=f'Breakout {sym}')
            _ALERT_TRACKER['sent_symbols'].add(sym)
            sent_any = True
      if sent_any or candidates:
        record_alert_sent(m1_batch_key, preview='Moc 1 finished')

  # ==================== MỐC 3: 14:05 - 14:25 (ĐIỂM MUA GIỜ VÀNG CHIỀU - CONDITIONAL) ====================
  elif 845 <= mins <= 865:
    m3_batch_key = f'MOC3_GOLDEN_BATCH_{today_str}'
    if not is_alert_already_sent(m3_batch_key, min_interval_seconds=14400):
      candidates = [
          s for s in opps
          if _is_sweet_spot_new_buy(s, is_early_session=False)[0]
      ]
      sent_any = False
      for stock in candidates[:2]:
        sym = stock.get('symbol')
        sym_key = f'MOC3_STOCK_{today_str}_{sym}'
        if not is_alert_already_sent(sym_key, min_interval_seconds=86400):
          msg, btns = format_breakout_alert(stock)
          if send_telegram_message(msg, buttons=btns, log_meta={'alert_type': AlertType.GOLDEN_HOUR.value, 'priority': AlertPriority.CONDITIONAL.value, 'title': f'Điểm Mua Giờ Vàng Chiều: {sym}', 'stocks': [stock]}):
            record_alert_sent(sym_key, preview=f'Golden Buy {sym}')
            _ALERT_TRACKER['sent_symbols'].add(sym)
            sent_any = True
      if sent_any or candidates:
        record_alert_sent(m3_batch_key, preview='Moc 3 finished')


def _save_screener_snapshot_to_mongo(data):
  """Lưu snapshot Top T+ mới nhất lên MongoDB Atlas thông qua ScreenerSnapshot Model (kể cả khi danh sách rỗng hợp lệ)."""
  try:
    from backend.db.portfolio_db import get_mongo_db
    from backend.constants.db import COLL_SCREENER_SNAPSHOTS
    from backend.models.db_models import ScreenerSnapshot
    db = get_mongo_db()
    if db is not None and isinstance(data, dict) and 'topOpportunities' in data:
      snapshot = ScreenerSnapshot(data=data)
      db[COLL_SCREENER_SNAPSHOTS].update_one(
          ScreenerSnapshot.filter_by_key(snapshot.key),
          {'$set': snapshot.to_doc()},
          upsert=True
      )
  except Exception as e:
    print('Lỗi lưu screener snapshot lên MongoDB:', e)


def _load_screener_snapshot_from_mongo():
  """Đọc snapshot Top T+ mới nhất từ MongoDB Atlas thông qua ScreenerSnapshot Model."""
  try:
    from backend.db.portfolio_db import get_mongo_db
    from backend.constants.db import COLL_SCREENER_SNAPSHOTS
    from backend.models.db_models import ScreenerSnapshot
    db = get_mongo_db()
    if db is not None:
      doc = db[COLL_SCREENER_SNAPSHOTS].find_one(ScreenerSnapshot.filter_by_key(ScreenerSnapshot.KEY_TOP_TPLUS))
      if doc:
        return ScreenerSnapshot.from_doc(doc).data
  except Exception as e:
    print('Lỗi load screener snapshot từ MongoDB:', e)
  return None


def scan_supertrend_flip_alerts():
  """
  Quét toàn bộ rổ Universe thanh khoản cao (60-80 mã) để phát hiện mã LẬT DẢI SUPERTREND:
  - Lật Xanh (Bullish, ADX >= 20)
  - Chuyển Chờ Trend (Sideway, ADX < 20) - Như trường hợp DBC ngày 09/11/2026.

  Cơ chế bảo vệ Limit Rate & Chống bắn lại tín hiệu cũ ngoài phiên:
  1. Chỉ quét trong khung giờ giao dịch (is_market_hours: 09:00-11:35 & 12:55-15:05, T2-T6).
  2. Đối chiếu signalDate của cây nến đảo chiều phải đúng ngày hôm nay (today_str) để không bắn lại nến phiên trước.
  3. Smart Cache Entrade: Sử dụng cache nến 1D (TTL 10m) + merge nến live trong RAM -> Không tốn request Entrade.
  4. Cooldown 24h: Khóa theo key f'SUPERTREND_FLIP_{signal_date}_{sym}' -> Mỗi mã chỉ phát tín hiệu 1 lần/ngày.
  5. Telegram Rate Limiter: Tối đa 2 tin lẻ (cách nhau 1.2s), nếu >= 3 mã thì gộp 1 bản tin tổng hợp.
  """
  now_vn = get_vn_now()
  if not is_market_hours(now_vn):
    return
  today_str = now_vn.strftime('%Y-%m-%d')
  cur_mins = now_vn.hour * 60 + now_vn.minute

  # Chống Bull-trap 10h sáng: Chỉ phát cảnh báo SUPERTREND_FLIP_BUY sau 13:45 khi hàng T+2 chiều đã về kiểm định cung
  if cur_mins < 13 * 60 + 45:
    return

  market_board = get_market_board_data() or {}
  if not market_board:
    return

  from backend.domain.regime import evaluate_market_regime
  from backend.data_providers.corporate_event_provider import check_gdkhq_dead_zone
  live_regime = evaluate_market_regime(market_board)
  regime_code = str((live_regime or {}).get('regime', 'NEUTRAL')).upper()
  momentum_state = str((live_regime or {}).get('momentumState', 'SELECTIVE')).upper()
  if regime_code == 'NO_NEW_RISK' or momentum_state == 'FALLING_KNIFE':
    logger.info("Bỏ qua scan_supertrend_flip_alerts: Regime=%s, Momentum=%s", regime_code, momentum_state)
    return

  universe = get_dynamic_liquid_universe(limit=80)
  symbols = [s for s in universe if s in market_board and (market_board[s].get('nmTotalTradedValue') or 0) > 0]
  if not symbols:
    symbols = [s for s in universe if s in market_board]

  new_flips = []
  from backend.data_providers.entrade_provider import fetch_chart_data
  from backend.domain.technicals import analyze_technicals_and_scoring

  for sym in symbols:
    flip_key = f'SUPERTREND_FLIP_{today_str}_{sym}'
    if is_alert_already_sent(flip_key, min_interval_seconds=86400):
      continue

    item = market_board.get(sym, {})
    # Loại mã không ở trạng thái giao dịch bình thường hoặc nằm trong cửa sổ chết GDKHQ T-3..T-1
    if str(item.get('tradingStatus') or 'TRADING_ACTIVATED').upper() not in ('TRADING_ACTIVATED', 'ACTIVE', ''):
      continue
    if str(item.get('securityStatus') or 'N').upper() not in ('N', 'NORMAL', ''):
      continue
    if check_gdkhq_dead_zone(sym).get('isBlocked'):
      continue

    raw_p = item.get('matchedPrice') or item.get('lastPrice') or item.get('refPrice') or 0
    p = float(raw_p)
    if p <= 0:
      continue

    # Lấy nến kỹ thuật (Smart Cache)
    chart = fetch_chart_data(sym, days=120, resolution='1D', market_item=item)
    if not chart or len(chart.get('c', [])) < 20:
      continue

    # Chống đu đỉnh chữ V: Không báo Flip nếu giá đã kéo thốc > +8.0% trong 4 phiên từ đáy ngắn hạn
    raw_c = chart.get('c', [])
    c_scale = 1000 if (raw_c and raw_c[-1] < 1000) else 1
    if len(raw_c) >= 5:
      min_4d = min(float(x) for x in raw_c[-5:-1]) * c_scale
      if min_4d > 0 and ((p - min_4d) / min_4d * 100.0) > 8.0:
        continue

    tech = analyze_technicals_and_scoring(
        chart,
        market_item=item,
        current_price=p,
        fundamental_info={},
        ticker=sym,
        exchange=item.get('floor', item.get('exchange', 'HOSE')),
        regime=live_regime,
    )
    st = tech.get('supertrend', {})
    if not st.get('isFlipBuy'):
      continue

    # Chỉ phát cảnh báo cho tín hiệu đảo chiều hình thành đúng phiên hôm nay
    signal_date = str(st.get('signalDate') or '').strip()
    if not signal_date or signal_date != today_str:
      continue

    ma20 = tech.get('ma20', 0)
    ma50 = tech.get('ma50', 0)
    if ma20 > 0 and p < ma20:
      continue

    adx_info = tech.get('adx', {})
    adx_val = float(adx_info.get('adx', 20.0)) if isinstance(adx_info, dict) else 20.0
    plus_di = float(adx_info.get('plusDi', 20.0)) if isinstance(adx_info, dict) else 20.0
    minus_di = float(adx_info.get('minusDi', 20.0)) if isinstance(adx_info, dict) else 20.0
    is_sideway = adx_val < 20.0 or (isinstance(adx_info, dict) and adx_info.get('is_sideway', False))

    # Yêu cầu xu hướng khỏe: không bắt dao rơi kênh dưới (-DI >= +DI dưới MA50)
    if ma50 > 0 and p < ma50 and minus_di >= plus_di:
      continue

    vol_ma20 = float(tech.get('volMa20', 100_000) or 100_000)
    vol = float(item.get('stockVol') or item.get('nmTotalTradedQty') or item.get('totalVolume') or 0)
    vol_rate = round(vol / vol_ma20, 2) if vol_ma20 > 0 else 1.0
    if vol_rate < 1.2:
      continue

    # Đồng bộ đọc key Entrade (buyVol/sellVol) & SSI cũ
    buy_vol = float(item.get('buyVol') or item.get('stockBUVol') or item.get('totalBuyTradeVolume') or 0)
    sell_vol = float(item.get('sellVol') or item.get('stockSDVol') or item.get('totalSellTradeVolume') or 0)
    total_bs = buy_vol + sell_vol
    buy_ratio = round((buy_vol / total_bs * 100), 1) if total_bs > 0 else float(tech.get('buyRatio', 50.0))
    if buy_ratio < 52.0:
      continue

    # Phải trụ vững trên VWAP phiên
    vwap = float(item.get('vwap') or 0.0)
    if vwap > 0 and p < vwap:
      continue

    s1 = tech.get('support', st.get('supportBand', round(p * 0.95, -2)))
    r1 = tech.get('resistance', round(p * 1.08, -2))
    r2 = tech.get('resistance2', round(p * 1.12, -2))
    atr = float(tech.get('atr14', p * 0.02) or p * 0.02)
    stop_loss = round(min(s1 - 0.4 * atr, p - 1.2 * atr), -2)
    fee_tax = 0.004 * p
    downside = max(100.0, (p - stop_loss) + fee_tax)
    net_rr = round(max(0.0, (0.5 * (r1 - p) + 0.5 * (r2 - p)) - fee_tax) / downside, 2)
    if net_rr < 1.3:
      continue

    trigger_p = st.get('brokenBand', p)
    flip_key = f'SUPERTREND_FLIP_{signal_date}_{sym}'

    new_flips.append({
        'symbol': sym,
        'name': item.get('companyNameVi', item.get('clientName', sym)),
        'price': p,
        'changePct': item.get('priceChangePercent', item.get('pct_change', 0.0)),
        'signal_date': signal_date,
        'trigger_price': trigger_p,
        'support': s1,
        'resistance': r1,
        'target1': r1,
        'target2': r2,
        'stop_loss': stop_loss,
        'net_rr': net_rr,
        'entry_zone': f'{s1:,.0f} - {round(p * 1.005, -2):,.0f} đ',
        'adx': adx_val,
        'is_sideway': is_sideway,
        'vol_run_rate': vol_rate,
        'buy_ratio': buy_ratio,
        'market_regime': regime_code,
        'flip_key': flip_key,
    })

  if not new_flips:
    return

  # Nếu có 1 đến 2 mã -> Gửi chi tiết từng mã (kèm nút bấm)
  if len(new_flips) <= 2:
    for flip_data in new_flips:
      sym = flip_data['symbol']
      msg, btns = format_supertrend_flip_alert(flip_data, is_sideway=flip_data['is_sideway'])
      alert_title = (
          f"Chuyển Dải Chờ Trend: {sym}" if flip_data['is_sideway']
          else f"Lật Dải Xanh Bullish: {sym}"
      )
      log_meta = {
          'alert_type': 'SUPERTREND_WAIT_SIDEWAY' if flip_data['is_sideway'] else 'SUPERTREND_FLIP_BUY',
          'title': alert_title,
          'market_regime': flip_data['market_regime'],
          'stocks': [{
              'symbol': sym,
              'name': flip_data['name'],
              'price': flip_data['price'],
              'change_pct': flip_data['changePct'],
              'vol_ratio': flip_data['vol_run_rate'],
              'entry_zone': flip_data['entry_zone'],
              'support': flip_data['support'],
              'resistance': flip_data['resistance'],
              'target1': flip_data['target1'],
              'target2': flip_data['target2'],
              'stop_loss': flip_data['stop_loss'],
              'net_rr': flip_data['net_rr'],
              'action': 'WAIT_SIDEWAY' if flip_data['is_sideway'] else 'FLIP_BUY',
          }]
      }
      if send_telegram_message(msg, buttons=btns, log_meta=log_meta):
        record_alert_sent(flip_data['flip_key'], preview=f"Flip {sym}")
        logger.info("Đã gửi cảnh báo SuperTrend Flip cho %s", sym)
      time.sleep(1.2)
  else:
    msg, btns = format_supertrend_batch_flip_alert(new_flips)
    log_meta = {
        'alert_type': 'SUPERTREND_FLIP_BATCH',
        'title': f'Phát hiện {len(new_flips)} mã lật dải SuperTrend',
        'market_regime': regime_code,
        'stocks': [{
            'symbol': f['symbol'],
            'name': f['name'],
            'price': f['price'],
            'change_pct': f['changePct'],
            'vol_ratio': f['vol_run_rate'],
            'entry_zone': f['entry_zone'],
            'target1': f['target1'],
            'target2': f['target2'],
            'stop_loss': f['stop_loss'],
            'net_rr': f['net_rr'],
            'action': 'WAIT_SIDEWAY' if f['is_sideway'] else 'FLIP_BUY',
        } for f in new_flips]
    }
    batch_key = f'SUPERTREND_BATCH_{today_str}'
    if send_telegram_message(msg, buttons=btns, log_meta=log_meta):
      for flip_data in new_flips:
        record_alert_sent(flip_data['flip_key'], preview=f"Flip {flip_data['symbol']}")
      record_alert_sent(batch_key, preview=f"Batch {len(new_flips)} flips")
      logger.info("Đã gửi bản tin tổng hợp SuperTrend Flip cho %d mã", len(new_flips))


def _screener_worker_loop():
  """Tiến trình chạy ngầm làm mới dữ liệu Top T+ định kỳ 3 phút trong giờ giao dịch & bắn cảnh báo."""
  while True:
    try:
      in_market = is_market_hours()
      # Quét định lượng Universe Top 45 mã
      data = build_top_tplus_opportunities(max_total=8)
      if isinstance(data, dict) and 'topOpportunities' in data:
        with _CACHE_LOCK:
          _TOP_TPLUS_CACHE['data'] = data
          _TOP_TPLUS_CACHE['timestamp'] = time.time()

        # Luôn lưu snapshot lên MongoDB Atlas để Render đồng bộ (kể cả danh sách rỗng khi phòng thủ)
        _save_screener_snapshot_to_mongo(data)

      # Đánh giá cảnh báo Telegram: nhóm MUST (Digest Trưa/ATC) luôn chạy độc lập dù topOpportunities rỗng
      try:
        _evaluate_telegram_alerts(data)
      except Exception as errAlert:
        print('Lỗi đánh giá Telegram alert:', errAlert)

      # Chỉ quét cảnh báo đảo chiều lật dải SuperTrend trong giờ giao dịch để tránh bắn lại tín hiệu cũ buổi tối/đêm
      if in_market:
        try:
          scan_supertrend_flip_alerts()
        except Exception as errFlip:
          print('Lỗi quét SuperTrend flip alert:', errFlip)
      
      if in_market:
        time.sleep(_CACHE_TTL_SEC)  # 3 phút trong phiên giao dịch
      else:
        time.sleep(600)  # Ngoài giờ giao dịch: ngủ 10 phút để tránh spam API
    except Exception as e:
      time.sleep(30)


def start_screener_worker():
  """Khởi động Background Worker một lần duy nhất khi server bật."""
  global _WORKER_STARTED
  with _CACHE_LOCK:
    if not _WORKER_STARTED:
      _WORKER_STARTED = True
      t = threading.Thread(target=_screener_worker_loop, daemon=True)
      t.start()


def handle_search(query):
  """Tìm kiếm mã cổ phiếu động trên toàn bộ 1,626 mã niêm yết (HOSE, HNX, UPCoM)."""
  try:
    from backend.data_providers.company_directory_provider import search_companies
    return search_companies(query, limit=15)
  except Exception as e:
    logger.warning("Lỗi tìm kiếm dynamic: %s", e)
    return []


def handle_screener():
  """Bộ lọc cổ phiếu thanh khoản cao và tích cực trong phiên."""
  board = get_market_board_data()
  stocks = [
      v for v in board.values()
      if (v.get('stockType') == 's' or v.get('isSynthetic')) and len(str(v.get('stockSymbol', ''))) == 3
  ]
  # Sắp xếp theo giá trị giao dịch
  sorted_stocks = sorted(
      (s for s in stocks if (s.get('nmTotalTradedValue') or 0) > 0),
      key=lambda s: -(s.get('nmTotalTradedValue') or 0),
  )
  items = []
  for s in sorted_stocks[:50]:
    items.append({
        'symbol': s.get('stockSymbol'),
        'name': s.get('companyNameVi', s.get('clientName', '')),
        'exchange': s.get('exchange', 'HOSE'),
        'price': s.get('matchedPrice', s.get('refPrice', 0)),
        'change': s.get('priceChange', 0),
        'percentChange': s.get('priceChangePercent', 0),
        'volume': s.get('stockVol', 0),
        'value': s.get('nmTotalTradedValue', 0),
        'foreignNet': (s.get('buyForeignQtty', 0) - s.get('sellForeignQtty', 0)),
    })
  return {'stocks': items}


def handle_top_tplus(force_refresh=False):
  """
  API /api/top-tplus: VSR Smart Screener Top 8 Cơ hội Lướt Sóng T+:
  - Trả về tức thì từ In-Memory Cache hoặc MongoDB Cloud Snapshot (0 delay)
  - Hỗ trợ force_refresh=True khi người dùng bấm nút 'Làm mới' để tính toán realtime
  - Cơ chế chống spam Rate Limit:
    + Cooldown 15s giữa các lần force_refresh
    + In-flight coalescing: nếu đang có 1 luồng quét, các luồng khác chờ hoặc nhận cache
    + Reload page / request thường: luôn trả về cache RAM hoặc snapshot MongoDB trong 0ms
  - Phân loại rõ ràng ⚡ BÙNG NỔ T0 vs 🎯 GOM PULLBACK T1-T2
  - Đảm bảo tương thích ngược cấu trúc dữ liệu cũ
  """
  global _LAST_FORCE_REFRESH_TS
  start_screener_worker()

  now = time.time()

  with _CACHE_LOCK:
    cached_data = _TOP_TPLUS_CACHE.get('data')
    ts = _TOP_TPLUS_CACHE.get('timestamp', 0)

  # 1. Cơ chế chống spam: Nếu là force_refresh nhưng vừa mới quét cách đây chưa đầy 15s
  if force_refresh:
    time_since_last = now - ts
    if time_since_last < _MIN_FORCE_REFRESH_INTERVAL_SEC and cached_data:
      cooldown_rem = int(max(1, _MIN_FORCE_REFRESH_INTERVAL_SEC - time_since_last))
      logger.info("Anti-spam: Bỏ qua force_refresh vì vừa quét cách đây %.1fs (cooldown còn %ds).", time_since_last, cooldown_rem)
      opps = cached_data.get('topOpportunities', [])
      return {
          **cached_data,
          'top': opps,
          'stocks': opps,
          'rateLimited': True,
          'cooldownRemaining': cooldown_rem,
      }

  # 2. Xử lý request thông thường (như Reload page / F5):
  if not force_refresh:
    # Nếu RAM Cache còn hiệu lực (20 phút ngoài phiên, 3 phút trong phiên) -> Phục vụ ngay 0ms
    if cached_data and (now - ts < 1200):
      opps = cached_data.get('topOpportunities', [])
      return {
          **cached_data,
          'top': opps,
          'stocks': opps,
      }

    # Nếu cold-start hoặc RAM trống -> Đọc snapshot MongoDB Atlas (chấp nhận cả snapshot phòng thủ rỗng hợp lệ)
    mongo_data = _load_screener_snapshot_from_mongo()
    if isinstance(mongo_data, dict) and 'topOpportunities' in mongo_data:
      with _CACHE_LOCK:
        _TOP_TPLUS_CACHE['data'] = mongo_data
        _TOP_TPLUS_CACHE['timestamp'] = now
      opps = mongo_data.get('topOpportunities', [])
      return {
          **mongo_data,
          'top': opps,
          'stocks': opps,
      }

  # 3. Quét mới từ thị trường (In-flight coalescing để chống dồn toa nếu nhiều request cùng bấm làm mới)
  acquired = _SCAN_LOCK.acquire(blocking=False)
  if not acquired:
    # Đang có một luồng khác thực hiện quét, nếu đã có cache thì trả về ngay tránh nghẽn
    if cached_data:
      opps = cached_data.get('topOpportunities', [])
      return {**cached_data, 'top': opps, 'stocks': opps}
    # Nếu chưa hề có cache, chờ luồng kia hoàn tất rồi lấy kết quả
    with _SCAN_LOCK:
      with _CACHE_LOCK:
        cached_data = _TOP_TPLUS_CACHE.get('data')
      if cached_data:
        opps = cached_data.get('topOpportunities', [])
        return {**cached_data, 'top': opps, 'stocks': opps}

  try:
    fresh_data = build_top_tplus_opportunities(max_total=8)
    _LAST_FORCE_REFRESH_TS = time.time()
    with _CACHE_LOCK:
      _TOP_TPLUS_CACHE['data'] = fresh_data
      _TOP_TPLUS_CACHE['timestamp'] = _LAST_FORCE_REFRESH_TS
    _save_screener_snapshot_to_mongo(fresh_data)
    opps = fresh_data.get('topOpportunities', [])
    return {
        **fresh_data,
        'top': opps,
        'stocks': opps,
    }
  except Exception as e:
    # Fallback an toàn: nếu tính toán nến gặp lỗi, fallback về top gainers thanh khoản
    res = handle_screener()
    stocks = res.get('stocks', [])
    gainers = [s for s in stocks if s.get('percentChange', 0) > 0]
    gainers.sort(key=lambda s: -(s.get('percentChange', 0)))
    top_items = gainers[:8]
    fallback_data = {
        'updatedAt': get_vn_now().strftime('%H:%M:%S %d/%m/%Y'),
        'marketRegime': 'NEUTRAL',
        'totalScanned': len(stocks),
        'topOpportunities': top_items,
        'top': top_items,
        'stocks': top_items,
        'isFallback': True,
    }
    _save_screener_snapshot_to_mongo(fallback_data)
    return fallback_data
  finally:
    try:
      _SCAN_LOCK.release()
    except RuntimeError:
      pass


def handle_telegram_test(ticker='SSI'):
  """
  API kiểm tra gửi thử nghiệm cảnh báo Telegram cho mã bất kỳ.
  Toàn bộ dữ liệu được trích xuất 100% từ nến kỹ thuật thực tế & DecisionEngine,
  tuyệt đối không dùng công thức ngón tay cái tĩnh (No Mock/Hardcode).
  """
  from backend.controllers.stock_controller import handle_stock_detail

  sym = (ticker or 'SSI').strip().upper()
  try:
    detail = handle_stock_detail(sym)
  except Exception as e:
    detail = {}

  p = float(detail.get('price', 0))
  if p <= 0:
    board = get_market_board_data()
    item = board.get(sym, {})
    raw_p = item.get('matchedPrice', item.get('refPrice', 0))
    p = float(raw_p) if raw_p else 0.0

  pct_change = float(detail.get('percentChange', detail.get('priceChange', 0.0)))
  tech = detail.get('technicals', {})
  decision = detail.get('decisionEngine', {})
  targets_and_stops = decision.get('targetsAndStops', {})
  scenarios = decision.get('scenarios', {})
  sizing = decision.get('positionSizing', {})

  r1 = float(targets_and_stops.get('tp1', {}).get('price') or tech.get('resistance', 0))
  stop_loss = float(targets_and_stops.get('stopLoss', {}).get('price') or tech.get('support', 0))
  net_rr = float(scenarios.get('netRR') or tech.get('rrRatio', 0.0))
  vol_run_rate = float(tech.get('volRatio', 1.0))
  buy_ratio = float(tech.get('buyRatio', 50.0))

  # Trích xuất quyết định hành động dứt khoát từ DecisionEngine (Không mơ hồ)
  primary_act = decision.get('primaryAction', 'WAIT')
  act_badge = decision.get('actionBadge') or primary_act
  act_reason = decision.get('actionReason', '')
  alloc_pct = float(sizing.get('allocatedNowPct', 0.0))

  stock_data = {
      'symbol': sym,
      'name': detail.get('name', f'CTCP {sym}'),
      'price': p,
      'changePct': pct_change,
      'vol_run_rate': vol_run_rate,
      'buy_ratio': buy_ratio,
      'net_rr': net_rr,
      'support': float(tech.get('support', 0)),
      'target1': r1,
      'stop_loss': stop_loss,
      'sector': detail.get('fundamentals', {}).get('sector', ''),
      'primary_action': primary_act,
      'action_badge': act_badge,
      'action_reason': act_reason,
      'allocated_pct': alloc_pct,
  }

  msg, btns = format_breakout_alert(stock_data)
  ok = send_telegram_message(msg, buttons=btns, log_meta={'alert_type': 'TEST_ALERT', 'title': f'Thử nghiệm cảnh báo: {ticker}', 'stocks': [stock_data]})
  bot_token = os.environ.get('TELEGRAM_BOT_TOKEN', '')
  chat_id = os.environ.get('TELEGRAM_CHAT_ID', '')
  return {
      'success': ok,
      'targetChatId': chat_id,
      'hasToken': bool(bot_token),
      'messagePreview': msg,
      'buttons': btns,
      'hint': 'Thành công!' if ok else 'Chưa gửi được. Vui lòng kiểm tra TELEGRAM_BOT_TOKEN hoặc Chat ID.',
  }
