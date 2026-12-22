"""
Stock RT - Screener Engine (VSR Smart Screener)
Động cơ sàng lọc định lượng phễu 2 tầng:
1. Tầng 1: Lọc Universe cổ phiếu đầu ngành thanh khoản cao & an toàn pháp lý.
2. Tầng 2: Phân loại 2 nhóm cơ hội rõ ràng:
   - ⚡ BÙNG NỔ CHÂN SÓNG (BREAKOUT_T0): 100% Full size
   - 🎯 GOM PULLBACK T1-T2 (PULLBACK_T1_T2): 30-50% Size thăm dò
3. Tích hợp 4 chốt chặn an toàn:
   - Chuẩn hóa Volume Run-rate thời gian thực trong ngày
   - Bộ lọc Upper Wick (< 38%) chống nến cụt đầu sau 14h00
   - Khóa Net R:R >= 1.5 và Dư địa >= 3.5%
   - Cân bằng hạn ngạch Quota (Tối đa 8 mã: 5 Bùng nổ + 3 Pullback)
"""

import datetime
from concurrent.futures import ThreadPoolExecutor

from backend.domain.portfolio_bundler import KNOWN_STOCK_SECTORS, get_stock_sector
from backend.constants.sectors import CORE_PILLAR_SECTORS
from backend.domain.technicals import analyze_technicals_and_scoring
from backend.domain.regime import evaluate_market_regime
from backend.data_providers.market_board_provider import get_market_board_data
from backend.data_providers.entrade_provider import fetch_chart_data

VN_TZ = datetime.timezone(datetime.timedelta(hours=7))


def get_vn_now():
  """Lấy thời gian chuẩn theo múi giờ Việt Nam (UTC+7) bất kể server ở múi giờ nào (Render UTC hay Local)."""
  return datetime.datetime.now(VN_TZ)


def is_market_hours(now=None):
  """Kiểm tra xem thời điểm hiện tại có nằm trong giờ khớp lệnh TTCK Việt Nam không (theo giờ VN GMT+7)."""
  if now is None:
    now = get_vn_now()
  # Thứ 7 (5) và Chủ nhật (6) đóng cửa
  if now.weekday() >= 5:
    return False
  t = now.time()
  morning = datetime.time(9, 0) <= t <= datetime.time(11, 35)
  afternoon = datetime.time(12, 55) <= t <= datetime.time(15, 5)
  return morning or afternoon


def get_session_elapsed_ratio(now=None):
  """
  Tính tỷ lệ thời gian giao dịch đã trôi qua trong ngày (0.12 - 1.0).
  - Phiên sáng: 9h00 - 11h30 (150 phút) - Bao quát cả sàn HNX/UPCoM từ 9h00 và HOSE sau ATO.
  - Phiên chiều: 13h00 - 14h45 (105 phút)
  - Tổng cộng cả phiên: 255 phút
  """
  if now is None:
    now = get_vn_now()
  if not is_market_hours(now):
    return 1.0
  t = now.time()
  cur_mins = t.hour * 60 + t.minute

  if cur_mins < 9 * 60:
    return 0.12
  elif 9 * 60 <= cur_mins <= 11 * 60 + 30:
    elapsed = max(10, cur_mins - 9 * 60)
    return min(1.0, elapsed / 255.0)
  elif 11 * 60 + 30 < cur_mins < 13 * 60:
    return 150.0 / 255.0  # ~58.8%
  elif 13 * 60 <= cur_mins <= 14 * 60 + 45:
    elapsed = 150 + (cur_mins - 13 * 60)
    return min(1.0, elapsed / 255.0)
  else:
    return 1.0


def calculate_volume_run_rate(current_vol, avg_vol_20, now=None):
  """Tính tốc độ thanh khoản dự phóng cả ngày so với TB20 phiên."""
  if not avg_vol_20 or avg_vol_20 <= 0:
    return 1.0
  elapsed = max(0.12, get_session_elapsed_ratio(now))
  projected_vol = current_vol / elapsed
  return round(projected_vol / avg_vol_20, 2)


def calculate_upper_wick_ratio(high, low, close):
  """Tính tỷ lệ râu nến trên so với tổng chiều dài nến ngày."""
  if high <= low or high <= 0:
    return 0.0
  range_day = high - low
  upper_wick = max(0.0, high - close)
  return round(upper_wick / range_day, 2)


def evaluate_single_stock_opportunity(symbol, market_item=None, regime=None, now=None, ssi_item=None):
  """Đánh giá chi tiết 1 mã cổ phiếu xem có đạt chuẩn Bùng Nổ T0 hoặc Gom Pullback T1-T2 từ Bảng giá Realtime."""
  item = market_item or ssi_item or {}
  if now is None:
    now = get_vn_now()
  try:
    p = item.get('matchedPrice') or item.get('refPrice', 0)
    ref = item.get('refPrice', p)
    if not p or p <= 0:
      return None

    high = item.get('highest') or p
    low = item.get('lowest') or p
    vol = item.get('stockVol', 0)
    traded_val = item.get('nmTotalTradedValue', 0)
    buy_vol = item.get('buyVol', 0)
    sell_vol = item.get('sellVol', 0)
    total_bs = buy_vol + sell_vol
    buy_ratio = round((buy_vol / total_bs) * 100, 1) if total_bs > 0 else 50.0

    change = item.get('priceChange', p - ref)
    pct_change = item.get('priceChangePercent', round((change / ref * 100), 2) if ref else 0.0)

    exchange = item.get('exchange', 'HOSE').upper()
    chart = fetch_chart_data(symbol, days=90, resolution='1D', market_item=item)

    # Fallback dữ liệu nến phiên gần nhất nếu ngoài giờ giao dịch hoặc sáng sớm chưa có khớp lệnh
    if (not vol or vol == 0) and chart and chart.get('v') and len(chart['v']) > 0:
      vol = chart['v'][-1]
      traded_val = vol * p
      if chart.get('h') and chart['h'][-1] > 0:
        raw_h = chart['h'][-1]
        high = raw_h * 1000 if raw_h < 500 else raw_h
      if chart.get('l') and chart['l'][-1] > 0:
        raw_l = chart['l'][-1]
        low = raw_l * 1000 if raw_l < 500 else raw_l
      if len(chart.get('c', [])) >= 2:
        raw_prev = chart['c'][-2]
        prev_c = raw_prev * 1000 if raw_prev < 500 else raw_prev
        raw_curr = chart['c'][-1]
        curr_c = raw_curr * 1000 if raw_curr < 500 else raw_curr
        p = curr_c
        change = p - prev_c
        pct_change = round((change / prev_c * 100), 2) if prev_c else 0.0

    # Sơ lọc thanh khoản phiên ban đầu: Tránh các mã hoàn toàn không có giao dịch
    in_session = is_market_hours(now)
    if in_session:
      if traded_val < 1_500_000_000 and vol < 50_000:
        return None
    else:
      # Ngoài giờ/Hết phiên: Bắt buộc phiên phải đạt tối thiểu 6 tỷ VNĐ và 200k CP
      if traded_val < 6_000_000_000 or vol < 200_000:
        return None

    tech = analyze_technicals_and_scoring(chart, market_item=item, current_price=p, fundamental_info={}, ticker=symbol, exchange=exchange, regime=regime)

    atr = tech.get('atr14', round(p * 0.02, 1))
    s1 = tech.get('support', round(p - 1.5 * atr, -2))
    r1 = tech.get('resistance', round(p + 2.0 * atr, -2))
    r2 = tech.get('resistance2', round(p + 3.5 * atr, -2))
    st = tech.get('supertrend', {})
    is_bullish = st.get('isBullish', False)
    is_flip_buy = st.get('isFlipBuy', False)
    ema9 = tech.get('ema9', p)
    vol_ma20 = tech.get('volMa20', 100_000)
    val_ma20 = (vol_ma20 * p) if p > 0 else 0.0

    # Kiểm tra trạng thái giao dịch chính thức từ Sở GDCK (loại mã cảnh báo/kiểm soát/hạn chế/đình chỉ)
    trading_status = str(item.get('tradingStatus') or 'TRADING_ACTIVATED').upper()
    security_status = str(item.get('securityStatus') or 'N').upper()
    if trading_status not in ('TRADING_ACTIVATED', 'ACTIVE', '') or security_status not in ('N', 'NORMAL', ''):
      return None

    # Kiểm tra cửa sổ chết thanh toán T+2 trước ngày GDKHQ pha loãng (cổ tức CP / quyền mua)
    from backend.data_providers.corporate_event_provider import check_gdkhq_dead_zone
    corp_event = check_gdkhq_dead_zone(symbol)
    if corp_event.get('isBlocked'):
      return None

    # Chốt chặn thanh khoản Trung bình - Khá cho vị thế Lướt sóng T+ (dùng max(ADTV20, ADTV5) để không loại oan mã thoát nền cạn cung như CMG)
    raw_v = chart.get('v', []) if chart else []
    raw_c = chart.get('c', []) if chart else []
    c_scale = 1000 if (raw_c and raw_c[-1] < 1000) else 1
    if len(raw_v) >= 5:
      vol_ma5 = sum(float(x) for x in raw_v[-5:]) / 5.0
      val_ma5 = (
          sum(float(v_) * float(c_) * c_scale for v_, c_ in zip(raw_v[-5:], raw_c[-5:])) / 5.0
          if len(raw_c) >= 5
          else (vol_ma5 * p)
      )
    else:
      vol_ma5 = float(vol)
      val_ma5 = float(traded_val)

    prior_vol_ma20 = (
        sum(float(x) for x in raw_v[-25:-5]) / 20.0
        if len(raw_v) >= 25
        else (vol_ma20 if vol_ma20 > 0 else 1.0)
    )
    adtv5_over_prior20 = round(vol_ma5 / prior_vol_ma20, 2) if prior_vol_ma20 > 0 else 1.0

    eff_vol_ma = max(vol_ma20, vol_ma5)
    eff_val_ma = max(val_ma20, val_ma5)

    is_liquid_standard = (eff_vol_ma >= 300_000 and eff_val_ma >= 10_000_000_000)
    is_liquid_high_price = (p >= 60_000 and eff_vol_ma >= 150_000 and eff_val_ma >= 15_000_000_000)
    if not (is_liquid_standard or is_liquid_high_price):
      return None

    vol_run_rate = calculate_volume_run_rate(vol, vol_ma20, now)
    upper_wick = calculate_upper_wick_ratio(high, low, p)
    dist_s1 = round(((p - s1) / s1) * 100.0, 1) if s1 > 0 else 0.0
    vwap = float(item.get('vwap') or 0.0)
    if vwap <= 0:
      vwap = (high + low + p) / 3.0

    # Định lượng độ biến động động ATR14%
    atr_pct_raw = (atr / p * 100.0) if p > 0 else 2.5
    atr_pct_raw = max(1.2, min(atr_pct_raw, 6.0))

    # Target cấu trúc R1/R2 thật (bỏ công thức làm đẹp 0.4*R1 + 0.6*R2)
    target1 = r1 if r1 > p else round(p + 2.0 * atr, -2)
    target2 = r2 if r2 > target1 else round(target1 + 1.5 * atr, -2)
    stop_loss = round(min(s1 - 0.4 * atr, p - 1.2 * atr), -2)
    if stop_loss >= p:
      stop_loss = round(p - 1.2 * atr, -2)

    fee_tax = 0.004 * p
    downside = max(100.0, (p - stop_loss) + fee_tax)
    upside_tp1 = max(0.0, (target1 - p) - fee_tax)
    upside_2tranche = max(0.0, (0.5 * (target1 - p) + 0.5 * (target2 - p)) - fee_tax)
    net_rr_tp1 = round(upside_tp1 / downside, 2)
    net_rr = round(upside_2tranche / downside, 2)
    tp1_pct = round(((target1 - p) / p) * 100, 1) if p > 0 else 0.0
    residual_upside_pct = round((((0.5 * target1 + 0.5 * target2) - p) / p) * 100, 1) if p > 0 else 0.0

    # Kiểm định vật cản thật R1 (First-Obstacle Clearance):
    # Thực sự vượt đỉnh R1 khi giá >= R1 * 1.003, trên VWAP, nổ vol >= 1.5x, râu trên <= 0.30
    is_at_r1_pivot = bool(r1 > 0 and p >= r1 * 1.003 and p >= vwap and vol_run_rate >= 1.5 and upper_wick <= 0.30 and target2 > p)
    active_target = target2 if is_at_r1_pivot else target1
    active_upside_pct = round(((active_target - p) / p) * 100, 1) if p > 0 else 0.0

    min_clear_tp1_pct = max(4.0, 1.05 * atr_pct_raw)
    if is_at_r1_pivot:
      rr_to_r2 = round(max(0.0, (target2 - p) - fee_tax) / downside, 2)
      if rr_to_r2 < 1.3 or active_upside_pct < min_clear_tp1_pct:
        return None
      net_rr = rr_to_r2
    else:
      if tp1_pct < min_clear_tp1_pct or net_rr_tp1 < 0.85 or net_rr < 1.5:
        return None

    # Chốt chặn rủi ro nến bị bán cụt đầu (Upper wick <= 0.40)
    if upper_wick > 0.40 and pct_change < 4.0:
      return None

    name = item.get('companyNameVi', item.get('clientName', symbol))
    sector = get_stock_sector(symbol, name)

    # Trích xuất đúng key 'rs' từ analyze_technicals_and_scoring (sửa lỗi key cũ 'relativeStrength')
    rs_obj = tech.get('rs', {}) or {}
    rs_score = int(rs_obj.get('rsScore', 50))
    alpha_10d = float(rs_obj.get('stockAlpha10D', 0.0))
    alpha_1m = float(rs_obj.get('stockAlpha1M', 0.0))
    ma20 = tech.get('ma20', s1)
    ma50 = tech.get('ma50', ma20)
    rsi = float(tech.get('rsi', 50.0))
    adx_obj = tech.get('adx', {}) or {}
    adx_val = float(adx_obj.get('adx', 20.0))
    plus_di = float(adx_obj.get('plusDi', 20.0))
    minus_di = float(adx_obj.get('minusDi', 20.0))

    # Thông tin động lượng độ rộng thị trường từ regime
    regime_name = (regime.get('regime') if isinstance(regime, dict) else str(regime or '')).upper()
    momentum_state = str(regime.get('momentumState', 'SELECTIVE')) if isinstance(regime, dict) else 'SELECTIVE'
    breadth_pct = regime.get('breadthPct') if isinstance(regime, dict) else None
    breadth_chg_3d = float(regime.get('breadthChange3D', 0.0)) if isinstance(regime, dict) else 0.0
    vni_chg_pct = float(regime.get('vniChangePct', 0.0)) if isinstance(regime, dict) else 0.0

    # Tính mức hồi chữ V 4 phiên gần nhất (Anti-V-Bounce Filter)
    gain_4d_pct = 0.0
    if len(raw_c) >= 5 and raw_c[-5] > 0:
      min_4d = min(float(x) for x in raw_c[-5:-1]) * c_scale
      if min_4d > 0:
        gain_4d_pct = round(((p - min_4d) / min_4d) * 100.0, 1)

    # ==================== 3 MŨI NHỌN TÍN HIỆU T+2.5 THỰC CHỨNG (PLAN V2) ====================
    # Mũi 1: Tổ chức gom đột biến thoát nền cạn cung (chuẩn CMG 07-08/12)
    is_dry_base_outlier = (
        momentum_state != 'FALLING_KNIFE' and
        adtv5_over_prior20 >= 2.4 and
        p >= ma20 and p >= ma50 and
        plus_di > minus_di and adx_val >= 20.0 and
        alpha_10d >= 8.0 and
        0.8 <= pct_change <= 4.0 and
        p >= vwap and
        upper_wick <= 0.35
    )

    # Mũi 2: Đảo chiều chân sóng rũ bỏ toàn sàn (Washout Spring Turn — PF backtest 3.76)
    is_washout_spring = (
        breadth_pct is not None and breadth_pct <= 25.0 and
        breadth_chg_3d >= 2.0 and vni_chg_pct >= -0.2 and
        rsi <= 42.0 and
        1.5 <= pct_change <= 5.5 and
        vol_run_rate >= 1.2 and
        upper_wick <= 0.35
    )

    # Mũi 3A: Bùng nổ nền tiếp diễn (chống đuổi V-bounce kéo thốc > +8% 4 phiên)
    is_breakout = False
    if is_dry_base_outlier or is_washout_spring:
      is_breakout = True
    elif pct_change >= 0.5 and p >= ema9 and momentum_state not in ('FALLING_KNIFE', 'EUPHORIA_PEAK'):
      if is_flip_buy:
        if gain_4d_pct <= 8.0 and (p >= ma50 or plus_di > minus_di):
          is_breakout = True
      elif is_bullish and 0.0 <= dist_s1 <= 4.5 and vol_run_rate >= 0.9 and (p >= ma50 or alpha_10d >= 5.0):
        is_breakout = True

    # Mũi 3B: Gom Pullback T1-T2 (ưu tiên giá đỏ nhẹ / test nền MA20 cạn cung)
    is_pullback = False
    atr_support = round(high - 1.2 * atr, -2)
    reversal_price = round(max(s1, ma20, atr_support), -2)
    if reversal_price > p:
      reversal_price = round(min(p, s1), -2)

    if not is_breakout and is_bullish and momentum_state != 'FALLING_KNIFE':
      if -2.5 <= pct_change <= 0.6 and -1.8 <= dist_s1 <= 3.2 and vol_run_rate <= 1.2 and (p >= ma50 * 0.98):
        is_pullback = True

    if not is_breakout and not is_pullback:
      return None

    # Tính điểm xếp hạng cơ hội (BỎ cộng cứng +20 cho Tứ trụ — ngành sẽ được chấm động ở build_top_tplus_opportunities)
    is_core_sector = bool(sector in CORE_PILLAR_SECTORS)
    score = (net_rr * 15.0) + (buy_ratio * 0.25) + (vol_run_rate * 6.0) + (max(-10.0, min(25.0, alpha_10d)) * 0.8) - (abs(dist_s1) * 1.5)
    if is_dry_base_outlier:
      score += 22.0
    elif is_washout_spring:
      score += 18.0
    elif is_breakout:
      score += 10.0

    if is_dry_base_outlier:
      tag_type = 'DRY_BASE_OUTLIER'
      badge = '🔥 DÒNG TIỀN TỔ CHỨC THOÁT NỀN'
      badge_color = 'emerald'
      alloc_advice = 'Vị thế Thăm dò: 30-40% vị thế (8-12% NAV) — Gia tăng khi giữ vững trên MA20/VWAP'
      alloc_pct = 35
      timing_note = f'ADTV5 gấp {adtv5_over_prior20:.1f}x nền 20P, Alpha 10P {alpha_10d:+.1f}%, +DI {plus_di:.0f} > -DI {minus_di:.0f}.'
      entry_zone = f'{round(max(s1, vwap * 0.99), -2):,.0f} - {round(p * 1.005, -2):,.0f} đ'
    elif is_washout_spring:
      tag_type = 'WASHOUT_SPRING'
      badge = '🔄 ĐẢO CHIỀU SAU RŨ BỎ'
      badge_color = 'cyan'
      alloc_advice = 'Vị thế Thăm dò nhanh T+: 25-35% vị thế (5-8% NAV), chốt lời chủ động khi hồi về MA20/R1'
      alloc_pct = 30
      timing_note = f'Độ rộng bật từ vùng rũ bỏ (Δ3P {breadth_chg_3d:+.1f}%), Vol x{vol_run_rate:.1f}, RSI {rsi:.0f}.'
      entry_zone = f'{s1:,.0f} - {round(p * 1.005, -2):,.0f} đ'
    elif is_breakout:
      if is_at_r1_pivot:
        tag_type = 'BREAKOUT_PIVOT'
        badge = '🚀 VƯỢT ĐỈNH PIVOT R1'
        badge_color = 'indigo'
        alloc_advice = 'Xác nhận đã vượt dứt khoát cản R1, hướng mục tiêu R2'
        alloc_pct = 35
        timing_note = f'Đã vượt cản R1 ({r1:,.0f} đ), trên VWAP ({vwap:,.0f} đ), Vol nổ x{vol_run_rate:.1f} TB20.'
        entry_zone = f'{r1:,.0f} - {round(r1 * 1.01, -2):,.0f} đ'
      else:
        tag_type = 'BREAKOUT_T0'
        badge = '⚡ BÙNG NỔ CHÂN SÓNG'
        badge_color = 'emerald'
        alloc_advice = 'Vị thế Thăm dò: 20-30% vị thế (10-15% NAV) - Gia tăng khi ATC giữ vững'
        alloc_pct = 30
        timing_note = f'Nổ Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio}%, cách nền +{dist_s1}%. Vào lệnh chủ động.'
        entry_zone = f'{s1:,.0f} - {round(min(s1 + 0.4 * atr, p * 1.005), -2):,.0f} đ'
    else:
      tag_type = 'PULLBACK_T1_T2'
      badge = '🎯 GOM PULLBACK T1-T2'
      badge_color = 'amber'
      alloc_advice = 'Vị thế Thăm dò: Tối đa 30-50% size (5-7% NAV)'
      alloc_pct = 40
      timing_note = f'Vùng đón lõng P_rev {reversal_price:,.0f} đ, Vol {vol_run_rate:.1f}x TB20 (cạn cung). Ưu tiên gom giá đỏ.'
      entry_zone = f'{reversal_price:,.0f} - {round(min(reversal_price + 0.3 * atr, p * 1.005), -2):,.0f} đ'

    # ==================== ĐÁNH GIÁ 3 KHÓA AN TOÀN & ĐÈN XANH HÀNH ĐỘNG ====================
    is_weekday = now.weekday() < 5
    cur_mins = now.hour * 60 + now.minute
    # Khóa 1: Khung giờ giao dịch phiên sáng hoặc đầu chiều trước 13:45
    is_in_trading_hours = is_market_hours(now)
    is_pre_1345 = is_weekday and is_in_trading_hours and (cur_mins < 13 * 60 + 45)

    # Khóa 2: Biên độ - Chống đu đỉnh (Tính toán ĐỘNG theo ATR14 & Biên độ sàn HOSE/HNX/UPCoM)
    limit_pct = 10.0 if 'HNX' in str(exchange).upper() else (15.0 if 'UPC' in str(exchange).upper() else 7.0)
    atr_pct = round((atr / p * 100.0), 2) if p > 0 else 2.5
    atr_pct = max(1.2, min(atr_pct, 6.0))

    sl_pct = round(((stop_loss - p) / p) * 100, 1)
    tp1_pct = round(((target1 - p) / p) * 100, 1)
    target_upside = active_upside_pct if is_at_r1_pivot else tp1_pct

    max_breakout_dist_s1 = round(min(max(2.2, 0.70 * atr_pct), 0.35 * limit_pct), 2)
    max_breakout_pct_change = round(min(max(2.8, 0.85 * atr_pct), 0.45 * limit_pct), 2)
    min_tp1_pct = round(max(3.5, 1.0 * atr_pct), 2)

    is_overextended = False
    if is_breakout:
      if dist_s1 > max_breakout_dist_s1 or pct_change > max_breakout_pct_change or target_upside < min_tp1_pct:
        is_overextended = True
    elif is_pullback:
      # Đối với Pullback: Không áp đặt logic tăng quá đà của Breakout.
      # Chỉ cảnh báo nếu dư địa tăng quá hẹp (< 3.0%) hoặc giá thủng nền S1 sâu (> 2.0%)
      if target_upside < 3.0 or dist_s1 < -2.0:
        is_overextended = True

    # Khóa 3: Thị trường chung (VN-Index Kill-Switch)
    # Ngắt mạch tuyệt đối khi thị trường rơi vào trạng thái nguy hiểm cao nhất (NO_NEW_RISK: 0-1 điểm tiêu chí)
    regime_name = (regime.get('regime') if isinstance(regime, dict) else str(regime or '')).upper()
    is_market_adverse = (regime_name == 'NO_NEW_RISK')
    is_defensive_regime = (regime_name == 'DEFENSIVE')

    # Nhận diện sóng sớm sau ATO (9:25 - 9:45)
    open_p = item.get('openPrice') or ref
    early_max_pct = round(min(0.60 * atr_pct, 0.30 * limit_pct), 2)
    is_early_bird = (
        is_breakout and
        not is_overextended and
        (9 * 60 + 25 <= cur_mins <= 9 * 60 + 45) and
        p >= open_p and
        round(max(0.4, 0.15 * atr_pct), 2) <= pct_change <= early_max_pct and
        dist_s1 <= round(min(0.45 * atr_pct, 0.30 * limit_pct), 2) and
        target_upside >= min_tp1_pct and
        buy_ratio >= 60.0
    )

    # ==================== MÔ HÌNH HAI TẦNG SÓNG (DUAL-ENGINE SECTOR MODEL) ====================
    # (rs_score, alpha_10d đã trích xuất chuẩn xác từ tech.get('rs', {}))

    # TẦNG 1: ĐÈN XANH (Bank, Chứng, Thép, BĐS hoặc ngành dẫn dắt động)
    max_pillar_change = round(min(0.75 * atr_pct, 0.40 * limit_pct), 2)
    is_pillar_green_buy = (
        is_core_sector and
        not is_overextended and
        momentum_state not in ('FALLING_KNIFE', 'EUPHORIA_PEAK') and
        round(max(0.4, 0.15 * atr_pct), 2) <= pct_change <= max_pillar_change and
        dist_s1 <= max_breakout_dist_s1 and
        vol_run_rate >= 1.0 and
        buy_ratio >= 55.0 and
        upper_wick <= 0.35 and
        target_upside >= min_tp1_pct and
        net_rr >= 1.5 and
        not is_market_adverse
    )

    # TẦNG 2: SIÊU CỔ PHIẾU DẪN DẮT TOÀN THỊ TRƯỜNG (Bắt trọn sóng CMG, FPT, FRT, DGC...)
    max_leader_change = round(min(0.90 * atr_pct, 0.45 * limit_pct), 2)
    is_market_leader = (
        not is_market_adverse and
        not is_overextended and
        momentum_state != 'FALLING_KNIFE' and
        (is_dry_base_outlier or rs_score >= 75 or alpha_10d >= 8.0) and
        round(max(0.5, 0.20 * atr_pct), 2) <= pct_change <= max_leader_change and
        p >= ema9 and p >= vwap and
        vol_run_rate >= 1.25 and
        buy_ratio >= 55.0 and
        upper_wick <= 0.35 and
        target_upside >= min_tp1_pct and
        net_rr >= 1.5
    )

    is_actionable_green_buy = (is_pillar_green_buy or is_market_leader) and not is_overextended

    if is_overextended:
      action_status = 'OVER_EXTENDED'
      action_label = '⛔ ĐÃ QUA ĐIỂM MUA'
      action_badge_color = 'rose'
      action_guide = f'Giá đã tăng +{pct_change:.1f}% (cách nền +{dist_s1:.1f}%, sát TP1 {target1:,.0f} đ). Đã qua điểm mua an toàn, tuyệt đối không FOMO mua đuổi.'
      alloc_advice = 'Không giải ngân - Đã qua điểm mua'
      alloc_pct = 0
    elif is_market_adverse:
      action_status = 'MARKET_RISK'
      action_label = '⚠️ THỊ TRƯỜNG RỦI RO'
      action_badge_color = 'rose'
      action_guide = 'VN-Index chịu áp lực bán lớn (NO_NEW_RISK). Tạm dừng mở vị thế mua để bảo vệ vốn.'
      alloc_advice = 'Không giải ngân - Thị trường rủi ro cao'
      alloc_pct = 0
    elif is_market_leader:
      action_status = 'ACTIONABLE_LEADER_BUY'
      action_label = '⭐ SIÊU CỔ PHIẾU DẪN DẮT'
      action_badge_color = 'indigo'
      if is_at_r1_pivot:
        action_guide = f'Siêu cổ phiếu {sector} bứt phá đỉnh R1 {r1:,.0f} đ (RS {rs_score}/99, Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.1f}%). Sóng ngành dẫn dắt, mục tiêu mở rộng R2 {r2:,.0f} đ (+{active_upside_pct:.1f}%), Net R:R 1:{net_rr:.1f}. Vào lệnh Mua đón sóng.'
      else:
        action_guide = f'Siêu cổ phiếu {sector} bứt phá đỉnh (RS {rs_score}/99, Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.1f}%). Sóng ngành dẫn dắt, dư địa R1 +{tp1_pct:.1f}%, Net R:R 1:{net_rr:.1f}. Vào lệnh Mua đón sóng.'
      alloc_advice = 'Giải ngân Mua mới 30-40% vị thế T0 ngay tại thị giá'
      alloc_pct = 35
      timing_note = f'Điểm nổ Siêu cổ phiếu Market Leader (RS {rs_score}/99, Vol x{vol_run_rate:.1f} TB20). Vào lệnh trực tiếp.'
    elif is_pillar_green_buy:
      action_status = 'ACTIONABLE_BUY_NOW'
      action_label = '🟢 ĐÈN XANH: MUA NGAY'
      action_badge_color = 'emerald'
      if is_at_r1_pivot:
        action_guide = f'Cổ phiếu {sector} nổ vol bứt phá đỉnh R1 {r1:,.0f} đ (+{pct_change:.1f}%, Vol x{vol_run_rate:.1f} TB20). Mục tiêu mở rộng R2 {r2:,.0f} đ (+{active_upside_pct:.1f}%), Net R:R 1:{net_rr:.1f}. Mở vị thế Mua theo dòng tiền.'
      else:
        action_guide = f'Cổ phiếu {sector} nổ vol chuẩn (+{pct_change:.1f}%, Vol x{vol_run_rate:.1f} TB20). Sát chân sóng, dư địa R1 +{tp1_pct:.1f}%, Net R:R 1:{net_rr:.1f}. Mở vị thế Mua ngay thị giá.'
      alloc_advice = 'Giải ngân Mua mới 30-40% vị thế T0 ngay tại thị giá'
      alloc_pct = 35
      timing_note = f'Điểm mua Đèn Xanh chuẩn T+ (Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.1f}%). Vào lệnh trực tiếp.'
    elif is_pre_1345:
      # PHIÊN SÁNG / CHỚM BÙNG NỔ: Cho phép mở vị thế MUA THĂM DÒ (30% size) thay vì chặn cứng
      if is_breakout and 0.8 <= pct_change <= 4.2 and vol_run_rate >= 0.85:
        if is_at_r1_pivot:
          action_status = 'BREAKOUT_PIVOT'
          action_label = '🚀 BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1)'
          action_badge_color = 'indigo'
          action_guide = f'Đang thử thách bứt phá mốc cản R1 ({r1:,.0f} đ). Vol nổ x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.1f}%. Vượt dứt khoát {r1:,.0f} đ mở toang đà tăng hướng tới mục tiêu R2 {r2:,.0f} đ (+{active_upside_pct:.1f}%).'
          timing_note = f'Điểm bứt phá Pivot R1 ({r1:,.0f} đ). Đua lệnh gia tăng khi vượt cản.'
        else:
          action_status = 'BUY_PROBE'
          action_label = '🟢 SÓNG SỚM CHÂN NỀN'
          action_badge_color = 'emerald'
          action_guide = f'Chớm bùng nổ chân sóng (+{pct_change:.1f}%, Vol x{vol_run_rate:.1f} TB20). Sát nền hỗ trợ {s1:,.0f} đ, dư địa R1 +{tp1_pct:.1f}%. Thăm dò 30% vị thế lấy lợi thế T+0.'
          timing_note = f'Chân sóng sát hỗ trợ {s1:,.0f} đ (+{dist_s1:.1f}%). Vào lệnh thăm dò.'
      elif not is_breakout and -1.8 <= pct_change <= 0.8 and dist_s1 <= 2.5:
        # Nếu giá treo cao hơn vùng gom hoặc sát cản R1 (tp1_pct < 2.5%) -> Canh gom đón lõng thay vì gom đuổi
        if tp1_pct < 2.5 or p > reversal_price * 1.008:
          action_status = 'WAIT_PULLBACK'
          action_label = f'🎯 CANH GOM {entry_zone}'
          action_badge_color = 'amber'
          action_guide = f'Thị giá {p:,.0f} đ sát cản R1 ({r1:,.0f} đ, +{tp1_pct}%). Không mua đuổi, kiên nhẫn đặt lệnh đón lõng tại Vùng gom {entry_zone}.'
        else:
          action_status = 'BUY_PROBE'
          action_label = '🟢 GOM THĂM DÒ'
          action_badge_color = 'emerald'
          action_guide = f'Sát nền hỗ trợ {s1:,.0f} đ trong vùng {entry_zone}, cạn cung. Gom thăm dò 30-40% vị thế, kiên nhẫn đợi dòng tiền bứt phá.'
      else:
        action_status = 'WAITING_CONFIRMATION'
        action_label = '⏳ CHỜ PHIÊN CHIỀU'
        action_badge_color = 'amber'
        action_guide = f'Đang giữ nhịp sóng (+{pct_change:.1f}%). Chờ sau 13:45 hấp thụ hàng T+ trước khi chốt giải ngân.'
    else:
      if not is_breakout and (tp1_pct < 2.5 or p > reversal_price * 1.008):
        action_status = 'WAIT_PULLBACK'
        action_label = f'🎯 CANH GOM {entry_zone}'
        action_badge_color = 'amber'
        action_guide = f'Thị giá {p:,.0f} đ sát cản R1 ({r1:,.0f} đ, +{tp1_pct}%). Không mua đuổi, kiên nhẫn đặt lệnh đón lõng tại Vùng gom {entry_zone}.'
      else:
        if is_breakout:
          if vol_run_rate < 0.85:
            action_status = 'WAITING_CONFIRMATION'
            action_label = '⏳ CHỜ VOL XÁC NHẬN'
            action_badge_color = 'amber'
            action_guide = f'Giá giữ nhịp tăng (+{pct_change:.1f}%) nhưng Vol hiện tại mới đạt x{vol_run_rate:.1f} TB20 (chưa nổ vol). Cần chờ dòng tiền lớn nhập cuộc trước ATC.'
            timing_note = f'Chờ xác nhận dòng tiền: Vol x{vol_run_rate:.1f} TB20 chưa đạt chuẩn nổ vol.'
          elif is_at_r1_pivot:
            action_status = 'BREAKOUT_PIVOT'
            action_label = '🚀 BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1)'
            action_badge_color = 'indigo'
            action_guide = f'Xác nhận bứt phá đỉnh R1 ({r1:,.0f} đ) sau 13:45. Vol nổ x{vol_run_rate:.1f} TB20, mở toang đà tăng hướng tới R2 {r2:,.0f} đ (+{active_upside_pct:.1f}%).'
          else:
            action_status = 'BUY_READY'
            action_label = '🟢 MUA NGAY'
            action_badge_color = 'emerald'
            action_guide = f'Đã xác nhận sau 13:45, Vol nổ x{vol_run_rate:.1f} TB20, dư địa R1 +{tp1_pct:.1f}%. Vào lệnh mua mới 100% size (10-15% NAV).'
        else:
          action_status = 'BUY_READY'
          action_label = '🟢 MUA NGAY'
          action_badge_color = 'emerald'
          action_guide = f'Test nền chuẩn trong vùng {entry_zone}, cạn kiệt vol, rủi ro thấp. Gom thăm dò 30-50% size sát vùng {s1:,.0f} đ.'

    # Điều tiết quy mô vị thế theo Market Regime / Euphoria Peak:
    if (is_defensive_regime or momentum_state == 'EUPHORIA_PEAK') and alloc_pct > 0:
      alloc_pct = max(15, int(alloc_pct * 0.5))
      note_tag = "Đỉnh hưng phấn" if momentum_state == 'EUPHORIA_PEAK' else "Thị trường Phòng thủ"
      alloc_advice = f"{alloc_advice} ({note_tag}: giảm 50% size)"

    return {
        'symbol': symbol,
        'name': name,
        'sector': sector,
        'exchange': exchange,
        'price': p,
        'refPrice': ref,
        'vwap': round(vwap, 0),
        'change': change,
        'changePct': pct_change,
        'volume': vol,
        'tradedValue': traded_val,
        'buyRatio': buy_ratio,
        'volRunRate': vol_run_rate,
        'adtv5OverPrior20': adtv5_over_prior20,
        'support': s1,
        'resistance': r1,
        'target1': target1,
        'target2': target2,
        'pivotLevel': r1 if is_at_r1_pivot else None,
        'targetMain': active_target,
        'mainUpsidePct': active_upside_pct,
        'isBreakoutPivot': is_at_r1_pivot,
        'isDryBaseOutlier': is_dry_base_outlier,
        'isWashoutSpring': is_washout_spring,
        'stopLoss': stop_loss,
        'netRR': net_rr,
        'netRRTP1': net_rr_tp1,
        'residualUpsidePct': residual_upside_pct,
        'distToS1': dist_s1,
        'alpha10D': alpha_10d,
        'alpha1M': alpha_1m,
        'plusDI': plus_di,
        'minusDI': minus_di,
        'adx': adx_val,
        'engineVersion': 'v2',
        'tagType': tag_type,
        'badge': badge,
        'badgeColor': badge_color,
        'entryZone': entry_zone,
        'allocAdvice': alloc_advice,
        'allocPct': alloc_pct,
        'timingNote': timing_note,
        'opportunityScore': round(score, 1),
        'actionStatus': action_status,
        'actionLabel': action_label,
        'actionBadgeColor': action_badge_color,
        'actionGuide': action_guide,
        'slPct': sl_pct,
        'tp1Pct': tp1_pct,
        'reversalPrice': reversal_price,
        'isEarlyBird': is_early_bird,
        'isCoreSector': is_core_sector,
        'isActionableGreenBuy': is_actionable_green_buy,
        'isMarketLeader': is_market_leader,
        'rsScore': rs_score,
        'atr14': atr,
        'atrPct': atr_pct,
        'isSectorWave': False,
        'sectorLeader': None,
    }
  except Exception as e:
    return None


def _build_synthetic_board_from_entrade(symbols=None):
  """
  Tạo bảng giá mô phỏng từ Entrade Chart API trên Cloud (Render / Cloud Datacenter).
  Quét song song Top 45 mã Universe để lấy giá realtime (c[-1]), ref (c[-2]),
  vol (v[-1]), high, low và % thay đổi.
  """
  if not symbols:
    from backend.data_providers.market_board_provider import get_dynamic_liquid_universe
    symbols = get_dynamic_liquid_universe(limit=45)

  board = {}

  def _fetch_stock_candle(sym):
    try:
      from backend.data_providers.entrade_provider import fetch_intraday_snapshot
      snap = fetch_intraday_snapshot(sym)
      if snap and snap.get('matchedPrice', 0) > 0:
        return snap

      raw = fetch_chart_data(sym, days=30, resolution='1D')
      c = raw.get('c', [])
      if not c or len(c) < 2:
        return None
      h = raw.get('h', [])
      l = raw.get('l', [])
      v = raw.get('v', [])

      scale = 1000 if c[-1] < 1000 else 1
      p = float(c[-1] * scale)
      ref = float(c[-2] * scale)
      high_p = float((h[-1] * scale) if h else p)
      low_p = float((l[-1] * scale) if l else p)
      vol_today = int(v[-1]) if v else 0
      traded_val = float(vol_today * p)
      pct_chg = round(((p - ref) / ref) * 100, 2) if ref > 0 else 0.0

      range_hl = high_p - low_p
      if range_hl > 0:
        buy_ratio = round(max(35.0, min(75.0, 35.0 + ((p - low_p) / range_hl) * 40.0)), 1)
      else:
        buy_ratio = 52.0 if p >= ref else 48.0

      return {
          'stockSymbol': sym,
          'matchedPrice': p,
          'refPrice': ref,
          'highest': high_p,
          'lowest': low_p,
          'stockVol': vol_today,
          'nmTotalTradedValue': traded_val,
          'buyVol': int(vol_today * (buy_ratio / 100.0)),
          'sellVol': int(vol_today * ((100.0 - buy_ratio) / 100.0)),
          'priceChange': p - ref,
          'priceChangePercent': pct_chg,
          'companyNameVi': f'CTCP {sym}',
          'exchange': 'HOSE',
          'stockType': 's',
          'isSynthetic': True,
      }
    except Exception:
      return None

  with ThreadPoolExecutor(max_workers=15) as pool:
    results = pool.map(_fetch_stock_candle, symbols)
    for item in results:
      if item and item.get('stockSymbol'):
        board[item['stockSymbol']] = item

  return board


def build_top_tplus_opportunities(max_total=8):
  """
  Quét Universe các mã đầu ngành thanh khoản cao và phân loại Top 8 cơ hội T+:
  - Tối đa 8 mã tổng cộng
  - Cân bằng Quota: Tối đa 5 mã Bùng nổ + 3 mã Gom Pullback
  """
  market_board = get_market_board_data()
  if not market_board:
    # FALLBACK ENTRADE: Tạo bảng giá tổng hợp từ nến Entrade khi cần
    market_board = _build_synthetic_board_from_entrade()

  if not market_board:
    return {'updatedAt': get_vn_now().strftime('%H:%M:%S %d/%m/%Y'), 'totalScanned': 0, 'topOpportunities': []}

  regime = evaluate_market_regime(market_board)
  regime_code = regime.get('regime', 'NEUTRAL') if isinstance(regime, dict) else 'NEUTRAL'
  momentum_state = regime.get('momentumState', 'SELECTIVE') if isinstance(regime, dict) else 'SELECTIVE'
  breadth_pct = regime.get('breadthPct') if isinstance(regime, dict) else None
  breadth_chg_3d = float(regime.get('breadthChange3D', 0.0)) if isinstance(regime, dict) else 0.0
  breadth_chg_5d = float(regime.get('breadthChange5D', 0.0)) if isinstance(regime, dict) else 0.0

  # Cổng bảo vệ toàn sàn: nếu đang rơi dao (FALLING_KNIFE) hoặc NO_NEW_RISK thì không phát đề xuất mua mới
  if regime_code == 'NO_NEW_RISK' or momentum_state == 'FALLING_KNIFE':
    return {
        'updatedAt': get_vn_now().strftime('%H:%M:%S %d/%m/%Y'),
        'marketRegime': regime_code,
        'momentumState': momentum_state,
        'breadthPct': breadth_pct,
        'breadthChange3D': breadth_chg_3d,
        'breadthChange5D': breadth_chg_5d,
        'engineVersion': 'v2',
        'marketNotice': 'Thị trường đang suy yếu/rơi dao — tạm đóng khuyến nghị mua mới T+ để bảo toàn vốn.',
        'totalScanned': 0,
        'countBreakout': 0,
        'countPullback': 0,
        'topOpportunities': [],
        'allOpportunities': [],
    }

  # Chọn lọc Universe Top mã chất lượng từ danh mục đầu ngành có thanh khoản cao động
  from backend.data_providers.market_board_provider import get_dynamic_liquid_universe
  universe_symbols = list(dict.fromkeys(get_dynamic_liquid_universe(limit=80) + list(market_board.keys())))
  board_symbols = [
      sym for sym in universe_symbols
      if sym in market_board and (market_board[sym].get('nmTotalTradedValue') or 0) > 0
  ]
  board_symbols.sort(key=lambda s: -(market_board[s].get('nmTotalTradedValue') or 0))

  if not board_symbols:
    board_symbols = [sym for sym in universe_symbols if sym in market_board]

  scan_list = board_symbols[:60]

  # Chấm Sức Mạnh Ngành Động ngay trong phiên (% mã xanh trong scan_list theo từng ngành)
  sector_stats = {}
  for sym in scan_list:
    it = market_board.get(sym, {})
    sec = get_stock_sector(sym, it.get('companyNameVi', ''))
    pct_c = float(it.get('priceChangePercent') or 0.0)
    st_rec = sector_stats.setdefault(sec, {'total': 0, 'green': 0, 'sum_pct': 0.0})
    st_rec['total'] += 1
    if pct_c > 0:
      st_rec['green'] += 1
    st_rec['sum_pct'] += pct_c

  leading_sectors = set()
  lagging_sectors = set()
  for sec, st_rec in sector_stats.items():
    if st_rec['total'] >= 2:
      green_ratio = st_rec['green'] / st_rec['total']
      avg_pct = st_rec['sum_pct'] / st_rec['total']
      if green_ratio >= 0.65 and avg_pct >= 0.5:
        leading_sectors.add(sec)
      elif green_ratio <= 0.25 and avg_pct <= -0.5:
        lagging_sectors.add(sec)

  results = []
  with ThreadPoolExecutor(max_workers=10) as executor:
    futures = [
        executor.submit(evaluate_single_stock_opportunity, sym, market_board.get(sym, {}), regime)
        for sym in scan_list
    ]
    for fut in futures:
      res = fut.result()
      if res:
        sec = res.get('sector', '')
        if sec in leading_sectors:
          res['opportunityScore'] = round(res['opportunityScore'] + 12.0, 1)
          res['sectorStrength'] = 'LEADING'
        elif sec in lagging_sectors:
          res['opportunityScore'] = round(res['opportunityScore'] - 10.0, 1)
          res['sectorStrength'] = 'LAGGING'
        else:
          res['sectorStrength'] = 'NEUTRAL'
        results.append(res)

  bo_types = ('BREAKOUT_T0', 'BREAKOUT_PIVOT', 'DRY_BASE_OUTLIER', 'WASHOUT_SPRING')
  breakouts = [r for r in results if r['tagType'] in bo_types]
  pullbacks = [r for r in results if r['tagType'] == 'PULLBACK_T1_T2']

  # Nhận diện sóng ngành đồng thuận (Sector Sympathy Play): Leader nổ -> Đàn em đón lõng tại P_reversal
  breakout_sectors = {}
  for bo in breakouts:
    sec = bo.get('sector')
    if sec and sec not in breakout_sectors:
      breakout_sectors[sec] = bo.get('symbol')

  for pb in pullbacks:
    sec = pb.get('sector')
    if sec and sec in breakout_sectors:
      leader_sym = breakout_sectors[sec]
      pb['isSectorWave'] = True
      pb['sectorLeader'] = leader_sym
      pb['opportunityScore'] += 12.0  # Thưởng điểm ưu tiên đón sóng ngành
      pb['badge'] = f'🎯 SÓNG {sec.upper()}'
      rev_p = pb.get('reversalPrice', pb.get('support', pb.get('price')))
      pb['timingNote'] = f'Sóng ngành cùng Leader {leader_sym}. Vùng đón lõng {rev_p:,.0f} đ.'
      if pb.get('actionStatus') == 'BUY_READY':
        pb['actionGuide'] = f'Sóng ngành {sec} (Leader {leader_sym} nổ vol). {pb["symbol"]} đang ở vùng đón lõng {rev_p:,.0f} đ, cạn vol.'

  # Xếp hạng từng nhóm theo Opportunity Score giảm dần
  breakouts.sort(key=lambda x: -x['opportunityScore'])
  pullbacks.sort(key=lambda x: -x['opportunityScore'])

  # Phân loại cơ hội: Ưu tiên tuyệt đối các mã KHẢ THI (Actionable: Mua ngay / Thăm dò / Canh gom)
  # Tuyệt đối không để mã OVER_EXTENDED (Đã qua điểm mua / Không giải ngân) chiếm slot cơ hội T+
  actionable_bo = [x for x in breakouts if x.get('actionStatus') not in ('OVER_EXTENDED', 'MARKET_RISK')]
  actionable_pb = [x for x in pullbacks if x.get('actionStatus') not in ('OVER_EXTENDED', 'MARKET_RISK')]

  # Cân bằng hạn ngạch Quota: Tối đa 5 Bùng nổ + 3 Pullback
  max_bo = 5
  max_pb = 3

  selected_bo = actionable_bo[:max_bo]
  selected_pb = actionable_pb[:max_pb]

  # Bù trừ hạn ngạch nếu 1 bên không đủ
  total_selected = len(selected_bo) + len(selected_pb)
  if total_selected < max_total:
    rem = max_total - total_selected
    if len(actionable_bo) > len(selected_bo):
      selected_bo.extend(actionable_bo[len(selected_bo):len(selected_bo) + rem])
    elif len(actionable_pb) > len(selected_pb):
      selected_pb.extend(actionable_pb[len(selected_pb):len(selected_pb) + rem])

  final_list = selected_bo + selected_pb
  # Sắp xếp danh sách cuối cùng theo Score để mã tiềm năng nhất lên đầu
  final_list.sort(key=lambda x: -x['opportunityScore'])
  final_list = final_list[:max_total]

  return {
      'updatedAt': get_vn_now().strftime('%H:%M:%S %d/%m/%Y'),
      'marketRegime': regime_code,
      'momentumState': momentum_state,
      'breadthPct': breadth_pct,
      'breadthChange3D': breadth_chg_3d,
      'breadthChange5D': breadth_chg_5d,
      'engineVersion': 'v2',
      'totalScanned': len(scan_list),
      'countBreakout': len([x for x in final_list if x['tagType'] in bo_types]),
      'countPullback': len([x for x in final_list if x['tagType'] == 'PULLBACK_T1_T2']),
      'topOpportunities': final_list,
      'allOpportunities': results,
  }
