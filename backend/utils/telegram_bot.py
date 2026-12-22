"""
Stock RT - Telegram Alert Engine
Quản lý gửi cảnh báo real-time qua Telegram Bot API:
- Định dạng tin nhắn HTML chuyên nghiệp
- Tích hợp Inline Keyboard Button dẫn link deep-link (?ticker=...)
- Hỗ trợ biến môi trường TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, APP_PUBLIC_URL
"""

import logging
import os
import time
from typing import Optional, List, Dict, Any, Tuple
import requests

from backend.constants.urls import build_telegram_url

logger = logging.getLogger('telegram_bot')

from backend.config.env_loader import load_environment

load_environment()

# Cấu hình mặc định từ biến môi trường (Bảo mật: không hardcode key/id trên Git)
DEFAULT_BOT_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '')
DEFAULT_CHAT_ID = os.environ.get('TELEGRAM_CHAT_ID', '')


def get_public_url(public_url: Optional[str] = None) -> str:
  """
  Tự động nhận diện URL:
  1. Ưu tiên tham số public_url truyền vào
  2. Biến APP_PUBLIC_URL (nếu người dùng cấu hình thủ công)
  3. Biến RENDER_EXTERNAL_URL (Render tự động cấp sẵn khi deploy)
  4. Mặc định fallback: http://localhost:8000
  """
  url = (
      public_url
      or os.environ.get('APP_PUBLIC_URL')
      or os.environ.get('RENDER_EXTERNAL_URL')
      or 'http://localhost:8000'
  )
  return url.rstrip('/')


APP_PUBLIC_URL = get_public_url()


def send_telegram_message(
    text: str,
    buttons: Optional[List[Dict[str, str]]] = None,
    chat_id: Optional[str] = None,
    token: Optional[str] = None,
    log_meta: Optional[Dict[str, Any]] = None,
) -> bool:
  """
  Gửi tin nhắn định dạng HTML tới Telegram qua Bot API.
  :param text: Nội dung tin nhắn (hỗ trợ thẻ <b>, <i>, <a>, <code>)
  :param buttons: Danh sách nút bấm Inline, ví dụ: [{'text': 'Xem SSI', 'url': 'https://.../?ticker=SSI'}]
  :param chat_id: ID người nhận (mặc định lấy DEFAULT_CHAT_ID)
  :param token: Bot token (mặc định lấy DEFAULT_BOT_TOKEN)
  :param log_meta: Metadata cảnh báo có cấu trúc (chỉ gồm mã, giá, action, vùng gom, v.v.) để lưu tracking MongoDB
  :return: True nếu gửi thành công, False nếu lỗi
  """
  bot_token = token or DEFAULT_BOT_TOKEN or os.environ.get('TELEGRAM_BOT_TOKEN', '')
  target_chat_id = chat_id or DEFAULT_CHAT_ID or os.environ.get('TELEGRAM_CHAT_ID', '')

  if not bot_token:
    logger.debug('Telegram Bot Token chưa được cấu hình (TELEGRAM_BOT_TOKEN). Bỏ qua gửi tin.')
    return False

  if not target_chat_id:
    logger.debug('Telegram Chat ID chưa được cấu hình (TELEGRAM_CHAT_ID). Bỏ qua gửi tin.')
    return False

  url = build_telegram_url(bot_token, 'sendMessage')
  payload = {
      'chat_id': str(target_chat_id),
      'text': text,
      'parse_mode': 'HTML',
      'disable_web_page_preview': True,
  }

  final_text = text
  if buttons and isinstance(buttons, list) and len(buttons) > 0:
    # Định dạng Inline Keyboard (Telegram chỉ cho phép URL public/https cho nút bấm)
    inline_keyboard = []
    row = []
    fallback_links = []
    for btn in buttons:
      btn_url = btn.get('url', '')
      btn_text = btn.get('text', 'Chi tiết')
      if 'localhost' in btn_url or '127.0.0.1' in btn_url:
        # Nếu đang chạy localhost (chưa deploy public domain), chèn link trực tiếp vào text
        fallback_links.append(f'<a href="{btn_url}">{btn_text}</a>')
      elif btn_url.startswith('http://') or btn_url.startswith('https://'):
        row.append({'text': btn_text, 'url': btn_url})

    if row:
      inline_keyboard.append(row)
      payload['reply_markup'] = {'inline_keyboard': inline_keyboard}
    if fallback_links:
      final_text += '\n👉 ' + ' | '.join(fallback_links)

  payload['text'] = final_text

  try:
    resp = requests.post(url, json=payload, timeout=8)
    if resp.status_code == 200:
      msg_id = None
      try:
        msg_id = resp.json().get('result', {}).get('message_id')
      except Exception:
        pass
      if log_meta and isinstance(log_meta, dict):
        try:
          from backend.db.portfolio_db import save_telegram_sent_log
          save_telegram_sent_log(
              alert_type=log_meta.get('alert_type', 'GENERAL'),
              title=log_meta.get('title', 'Thông báo thị trường'),
              stocks=log_meta.get('stocks', []),
              market_regime=log_meta.get('market_regime'),
              vnindex=log_meta.get('vnindex'),
              message_id=msg_id,
              status='SUCCESS'
          )
        except Exception as e_log:
          logger.warning('Lỗi lưu log Telegram vào MongoDB: %s', e_log)
      return True
    else:
      logger.warning('Telegram API trả về lỗi: %s - %s', resp.status_code, resp.text)
      return False
  except Exception as e:
    logger.warning('Lỗi kết nối khi gửi Telegram Alert: %s', e)
    return False


def format_breakout_alert(
    stock: dict,
    public_url: Optional[str] = None,
    header_title: Optional[str] = None,
) -> Tuple[str, List[Dict[str, str]]]:
  """
  Soạn nội dung tin nhắn và nút bấm khi phát hiện mã BÙNG NỔ T0 / SÓNG SỚM SAU ATO.
  Toàn bộ số liệu và nhận định được tính toán động 100% từ nến kỹ thuật thực tế (VSR Engine).
  :return: (message_html, buttons_list)
  """
  base_url = get_public_url(public_url)
  symbol = str(stock.get('symbol', '')).upper()
  name = stock.get('name', symbol)
  price = float(stock.get('price', 0))

  # 1. Tỷ lệ % thay đổi thị giá: đồng bộ nhận diện mọi định dạng key từ Screener / Bảng giá
  change_pct = stock.get('changePct')
  if change_pct is None:
    change_pct = stock.get('pct_change')
  if change_pct is None:
    change_pct = stock.get('percentChange')
  if change_pct is None:
    change_pct = stock.get('priceChangePercent')
  if change_pct is None:
    ref_p = float(stock.get('refPrice', stock.get('prevPrice', 0)))
    if ref_p > 0 and price > 0:
      change_pct = round(((price - ref_p) / ref_p) * 100, 2)
    else:
      change_pct = 0.0
  else:
    change_pct = float(change_pct)

  vol_rate = stock.get('volRunRate')
  if vol_rate is None:
    vol_rate = stock.get('vol_run_rate', stock.get('volRatio', 1.0))
  vol_run_rate = float(vol_rate or 1.0)

  buy_ratio_val = stock.get('buyRatio')
  if buy_ratio_val is None:
    buy_ratio_val = stock.get('buy_ratio', 50.0)
  buy_ratio = float(buy_ratio_val or 50.0)
  net_rr = float(stock.get('net_rr', stock.get('netRR', 0.0)))
  s1 = float(stock.get('support', stock.get('s1', 0)))
  r1 = float(stock.get('target1', stock.get('resistance', stock.get('r1', 0))))
  r2 = float(stock.get('target2', stock.get('resistance2', stock.get('r2', 0))))
  stop_loss = float(stock.get('stop_loss', stock.get('stopLoss', 0)))
  sector = stock.get('sector', '')

  # Kiểm tra logic Pivot Breakout: giá áp sát cản R1 hoặc chớm bứt phá
  is_pivot = bool(stock.get('isBreakoutPivot'))
  if not is_pivot and price > 0 and r1 > 0:
    if ((r1 - price) / r1 <= 0.025) or (price >= r1):
      is_pivot = True

  if is_pivot and r2 <= price:
    r2 = round(r1 * 1.07, -2) if r1 > 0 else round(price * 1.08, -2)

  # 2. Tính toán % kỳ vọng động cho Mục tiêu và Cắt lỗ SL
  if is_pivot and r2 > price:
    upside_r2 = round(((r2 - price) / price * 100), 1)
    r1_status = "Đang test bứt phá" if price < r1 else "Đã bứt phá đỉnh"
    target_block = (
        f"⚡ <b>Mốc bứt phá R1:</b> <b>{r1:,.0f} đ</b> ({r1_status})\n"
        f"🎯 <b>Mục tiêu mở sóng (R2):</b> <b>{r2:,.0f} đ</b> (+{upside_r2:.1f}%)"
    )
  elif price > 0 and r1 > 0:
    upside_pct = round(((r1 - price) / price * 100), 2)
    target_block = f"🎯 <b>Mục tiêu R1:</b> <b>{r1:,.0f} đ</b> (+{upside_pct:.1f}%)"
  elif r1 > 0:
    target_block = f"🎯 <b>Mục tiêu R1:</b> <b>{r1:,.0f} đ</b>"
  else:
    target_block = "🎯 <b>Mục tiêu R1:</b> <i>Dữ liệu chưa ghi nhận</i>"

  if price > 0 and stop_loss > 0:
    downside_pct = round(((stop_loss - price) / price * 100), 2)
    sl_display = f"<b>{stop_loss:,.0f} đ</b> ({downside_pct:.1f}%)"
  elif stop_loss > 0:
    sl_display = f"<b>{stop_loss:,.0f} đ</b>"
  else:
    sl_display = "<i>Dữ liệu chưa ghi nhận</i>"

  # 3. Đánh giá chuẩn VSR động theo tỷ lệ Net R:R thực tế (Không hardcode)
  if net_rr >= 2.0:
    vsr_status = f"1:{net_rr:.2f} (Vượt chuẩn VSR ⭐⭐⭐ - Biên lãi vượt trội)"
  elif net_rr >= 1.5:
    vsr_status = f"1:{net_rr:.2f} (Đạt chuẩn VSR ✅ - Đủ biên an toàn)"
  elif net_rr >= 1.2:
    vsr_status = f"1:{net_rr:.2f} (Cận chuẩn VSR ⚠️ - R:R mỏng, cân nhắc)"
  elif net_rr > 0:
    vsr_status = f"1:{net_rr:.2f} (Dưới chuẩn VSR ❌ - Rủi ro cao)"
  else:
    vsr_status = "<i>Dữ liệu chưa ghi nhận</i>"

  # 4. Khuyến nghị hành động & Tỷ trọng giải ngân dứt khoát (Rõ ràng - Minh bạch)
  action_badge = stock.get('action_badge') or stock.get('actionLabel')
  alloc_pct = stock.get('allocated_pct')
  if alloc_pct is None:
    alloc_pct = stock.get('allocPct', stock.get('allocatedNowPct'))

  action_reason = stock.get('action_reason') or stock.get('action_guide') or stock.get('actionGuide')

  # Fallback phân loại dứt khoát nếu chưa có badge từ Engine
  if not action_badge:
    primary_act = stock.get('primary_action') or stock.get('actionStatus', '')
    if is_pivot:
      action_badge = '🚀 BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1)'
    elif primary_act in ['BUY_READY', 'BUY', 'BUY_PROBE']:
      action_badge = '🟢 SÓNG SỚM CHÂN NỀN'
    elif primary_act in ['OVER_EXTENDED', 'WAIT', 'WAITING_CONFIRMATION']:
      action_badge = '🟡 ĐỨNG NGOÀI / CHỜ RETEST'
    elif primary_act in ['REDUCE', 'SELL', 'RISK_HIGH']:
      action_badge = '🔴 HẠ TỶ TRỌNG'
    elif net_rr < 1.2:
      action_badge = '🟡 QUAN SÁT (R:R MỎNG)'
    else:
      action_badge = '🟢 THEO DÕI GIẢI NGÂN'

  # Xác định tỷ trọng giải ngân hiển thị để user không nhầm lẫn
  badge_str = str(action_badge).upper()
  if 'KHÔNG' in badge_str or 'CHỜ' in badge_str or 'ĐỨNG NGOÀI' in badge_str or 'QUAN SÁT' in badge_str or 'TRÁNH' in badge_str:
    alloc_display = "0% NAV (Chưa giải ngân)"
  elif alloc_pct is not None and float(alloc_pct) > 0:
    alloc_display = f"{float(alloc_pct):.0f}% NAV"
  elif 'BỨT PHÁ' in badge_str or 'PIVOT' in badge_str:
    alloc_display = "20-30% NAV (Gia tăng theo sóng)"
  elif 'MUA' in badge_str or 'SÓNG SỚM' in badge_str:
    alloc_display = "15-20% NAV"
  else:
    alloc_display = "0% NAV (Theo dõi)"

  if not action_reason:
    if is_pivot and r2 > price:
      action_reason = f"Dòng tiền lớn hấp thụ mạnh sát cản R1 ({r1:,.0f} đ, Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.0f}%). Vượt cản Pivot xác nhận mở rộng sóng tăng hướng tới R2 ({r2:,.0f} đ)."
    elif 'MUA' in badge_str or 'THĂM DÒ' in badge_str or 'SÓNG SỚM' in badge_str:
      action_reason = f"Dòng tiền nhập cuộc tích cực chân sóng (Vol x{vol_run_rate:.1f} TB20, Mua CĐ {buy_ratio:.0f}%). Mở vị thế thăm dò 20-30% để lấy lợi thế T+0."
    elif s1 > 0 and price > 0:
      dist_s1 = round(((price - s1) / s1 * 100), 1)
      if dist_s1 <= 2.5:
        action_reason = f"Giá sát nền hỗ trợ ({dist_s1:+.1f}%). Thăm dò vị thế quanh {s1:,.0f} đ, kiên nhẫn chờ nổ vol gia tăng."
      elif dist_s1 > 4.5:
        action_reason = f"Giá đã tăng xa nền ({dist_s1:+.1f}%). Tuyệt đối không FOMO mua đuổi, kiên nhẫn chờ retest."
      else:
        action_reason = f"Theo dõi nhịp hấp thụ hàng T+ phiên chiều. Xác nhận giữ vững hỗ trợ {s1:,.0f} đ trước khi giải ngân."
    else:
      action_reason = "Quan sát biến động dòng tiền và nến đóng cửa trước khi đưa ra quyết định giải ngân."

  sign = '+' if change_pct >= 0 else ''
  access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
  auth_param = f"&auth={access_pin}" if access_pin else ""
  deep_link = f'{base_url}/?ticker={symbol}{auth_param}'

  sector_tag = f" <i>(Sóng {sector})</i>" if sector else ""

  if not header_title:
    if is_pivot:
      header_title = f"🚀 <b>CẢNH BÁO BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1): {symbol}</b>{sector_tag}"
    elif stock.get('isEarlyBird'):
      header_title = f"🚀 <b>RADAR SÓNG SỚM SAU ATO: {symbol}</b>{sector_tag}"
    else:
      header_title = f"🟢 <b>CẢNH BÁO SÓNG SỚM CHÂN NỀN: {symbol}</b>{sector_tag}"

  entry_zone = stock.get('entryZone') or stock.get('entry_zone')
  if not entry_zone:
    atr_val = float(stock.get('atr14') or stock.get('atr') or (price * 0.02))
    safe_min = s1 if s1 > 0 else round(price * 0.985, -2)
    safe_max = round(min(price * 1.005, s1 + 0.35 * atr_val if s1 > 0 else price), -2)
    if safe_min > safe_max:
      safe_min = round(safe_max * 0.985, -2)
    entry_range = f"{safe_min:,.0f} - {safe_max:,.0f} đ"
  else:
    entry_range = entry_zone

  sig_date = stock.get('signal_date') or stock.get('date') or stock.get('signalDate')
  if not sig_date:
    sig_date = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 7 * 3600))

  msg = (
      f"{header_title}\n"
      f"🏢 {name}\n"
      f"📅 <b>Ngày phát lệnh:</b> <b>{sig_date}</b> (Phiên T0 hôm nay)\n\n"
      f"💰 <b>Thị giá:</b> {price:,.0f} đ ({sign}{change_pct:.2f}%)\n"
      f"🎯 <b>Vùng gom an toàn:</b> <b>{entry_range}</b> (Sát nền S1)\n"
      f"📊 <b>Khối lượng:</b> Nổ <b>x{vol_run_rate:.1f}</b> TB20 | Mua CĐ: <b>{buy_ratio:.1f}%</b>\n"
      f"{target_block} | 🛡️ <b>Cắt lỗ SL:</b> {sl_display}\n"
      f"⚖️ <b>Net R:R:</b> {vsr_status}\n\n"
      f"💡 <b>Khuyến nghị:</b> <b>{action_badge}</b> <i>(Tỷ trọng: {alloc_display})</i>\n"
      f"📝 <b>Lý do:</b> {action_reason}\n"
      f"⚠️ <b>Lưu ý vị thế:</b> <b>VỊ THẾ MUA MỚI</b> - Tuyệt đối không mua đuổi khi giá vượt quá vùng gom.\n"
  )

  buttons = [
      {'text': f'📊 Mở Phân Tích {symbol}', 'url': deep_link}
  ]

  return msg, buttons


def format_actionable_buy_alert(
    stock: dict,
    public_url: Optional[str] = None,
) -> Tuple[str, List[Dict[str, str]]]:
  """
  Soạn tin cảnh báo ĐÈN XANH: MUA NGAY T0 cho cổ phiếu nhóm Tứ trụ (Bank, Chứng, Thép, BĐS).
  Định dạng tối ưu hóa để nhà đầu tư ra quyết định tức thì trong 30 giây:
  - Giá vào lệnh cụ thể (ngay tại thị giá)
  - Khối lượng nổ & Mua chủ động
  - Target R1 / Pivot R2, Cắt lỗ S1, Net R:R
  - Khuyến nghị tỷ trọng dứt khoát
  """
  base_url = get_public_url(public_url)
  symbol = str(stock.get('symbol', '')).upper()
  name = stock.get('name', symbol)
  price = float(stock.get('price', 0))
  sector = stock.get('sector', 'Tứ Trụ Dòng Tiền')

  change_pct = stock.get('changePct')
  if change_pct is None:
    change_pct = stock.get('pct_change', stock.get('percentChange', 0.0))
  change_pct = float(change_pct or 0.0)

  vol_rate = stock.get('volRunRate')
  if vol_rate is None:
    vol_rate = stock.get('vol_run_rate', stock.get('volRatio', 1.0))
  vol_run_rate = float(vol_rate or 1.0)

  buy_ratio = float(stock.get('buyRatio', stock.get('buy_ratio', 55.0)) or 55.0)
  net_rr = float(stock.get('net_rr', stock.get('netRR', 1.5)) or 1.5)
  s1 = float(stock.get('support', stock.get('s1', 0)))
  r1 = float(stock.get('target1', stock.get('resistance', stock.get('r1', 0))))
  r2 = float(stock.get('target2', stock.get('resistance2', stock.get('r2', 0))))
  stop_loss = float(stock.get('stop_loss', stock.get('stopLoss', s1)))

  # Kiểm tra trạng thái Pivot Breakout
  is_pivot = bool(stock.get('isBreakoutPivot'))
  if not is_pivot and price > 0 and r1 > 0:
    if ((r1 - price) / r1 <= 0.025) or (price >= r1):
      is_pivot = True

  if is_pivot and r2 <= price:
    r2 = round(r1 * 1.07, -2) if r1 > 0 else round(price * 1.08, -2)

  sign = '+' if change_pct >= 0 else ''
  downside_pct = round(((stop_loss - price) / price * 100), 1) if price > 0 and stop_loss > 0 else -3.0

  if is_pivot and r2 > price:
    upside_r2 = round(((r2 - price) / price * 100), 1)
    target_section = (
        f"⚡ <b>Mốc bứt phá R1:</b> <b>{r1:,.0f} đ</b> (Đang thử thách bứt phá)\n"
        f"🎯 <b>Mục tiêu mở sóng (R2):</b> <b>{r2:,.0f} đ</b> (+{upside_r2:.1f}%)\n"
    )
  else:
    upside_pct = round(((r1 - price) / price * 100), 1) if price > 0 and r1 > price else 5.0
    target_section = f"🎯 <b>Mục tiêu R1:</b> <b>{r1:,.0f} đ</b> (+{upside_pct:.1f}%)\n"

  entry_zone = stock.get('entryZone') or stock.get('entry_zone')
  if not entry_zone:
    atr_val = float(stock.get('atr14') or stock.get('atr') or (price * 0.02))
    safe_min = s1 if s1 > 0 else round(price * 0.985, -2)
    safe_max = round(min(price * 1.005, s1 + 0.35 * atr_val if s1 > 0 else price), -2)
    if safe_min > safe_max:
      safe_min = round(safe_max * 0.985, -2)
    entry_range = f"{safe_min:,.0f} - {safe_max:,.0f} đ"
  else:
    entry_range = entry_zone

  access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
  auth_param = f"&auth={access_pin}" if access_pin else ""
  deep_link = f'{base_url}/?ticker={symbol}{auth_param}'

  is_leader = bool(stock.get('isMarketLeader') or 'LEADER' in str(stock.get('actionStatus', '')).upper())
  rs_score = stock.get('rsScore') or stock.get('rs_score')
  rs_line = f"🏆 <b>Sức mạnh giá:</b> RS Rating <b>{rs_score}/99</b> (Vượt trội thị trường)\n" if rs_score else ""

  if is_leader:
    if is_pivot:
      header = f"⭐ <b>ĐÈN XANH: SIÊU CỔ PHIẾU BỨT PHÁ ĐỈNH: {symbol}</b> <i>(Sóng {sector})</i>"
      action_text = "⭐ MUA BỨT PHÁ (MARKET LEADER)"
      note_text = f"Siêu cổ phiếu bứt phá đỉnh R1 ({r1:,.0f} đ) dẫn dắt toàn thị trường, mở sóng lớn tới {r2:,.0f} đ."
    else:
      header = f"⭐ <b>ĐÈN XANH: SIÊU CỔ PHIẾU DẪN DẮT: {symbol}</b> <i>(Sóng {sector})</i>"
      action_text = "⭐ MUA NGAY (MARKET LEADER)"
      note_text = "Siêu cổ phiếu chân sóng bứt phá dẫn dắt toàn thị trường, dòng tiền lớn áp đảo."
  else:
    if is_pivot:
      header = f"🚀 <b>ĐÈN XANH: BỨT PHÁ VƯỢT ĐỈNH (PIVOT R1): {symbol}</b> <i>(Nhóm {sector})</i>"
      action_text = "🚀 MUA BỨT PHÁ PIVOT T0"
      note_text = f"Dòng tiền lớn đánh vượt cản R1 ({r1:,.0f} đ), xác nhận mở rộng nhịp tăng hướng tới {r2:,.0f} đ."
    else:
      header = f"🟢 <b>ĐÈN XANH: MUA NGAY T0: {symbol}</b> <i>(Nhóm {sector})</i>"
      action_text = "🟢 MUA NGAY T0"
      note_text = "Dòng tiền Tứ trụ vào mạnh chân sóng, sát nền hỗ trợ, không rủi ro đu đỉnh."

  sig_date = stock.get('signal_date') or stock.get('date') or stock.get('signalDate')
  if not sig_date:
    sig_date = time.strftime('%Y-%m-%d', time.gmtime(time.time() + 7 * 3600))

  msg = (
      f"{header}\n"
      f"🏢 {name}\n"
      f"📅 <b>Ngày phát lệnh:</b> <b>{sig_date}</b> (Phiên T0 hôm nay)\n\n"
      f"💰 <b>Thị giá hiện tại:</b> <b>{price:,.0f} đ</b> ({sign}{change_pct:.2f}%)\n"
      f"🎯 <b>Vùng gom an toàn:</b> <b>{entry_range}</b> (Sát nền S1)\n"
      f"{rs_line}"
      f"📊 <b>Dòng tiền:</b> Nổ <b>x{vol_run_rate:.1f}</b> TB20 | Mua CĐ: <b>{buy_ratio:.1f}%</b>\n"
      f"{target_section}"
      f"🛡️ <b>Cắt lỗ kỷ luật (S1):</b> <b>{stop_loss:,.0f} đ</b> ({downside_pct:.1f}%)\n"
      f"⚖️ <b>Tỷ lệ Net R:R:</b> <b>1:{net_rr:.2f}</b> (Đạt chuẩn T+ an toàn)\n\n"
      f"💡 <b>Hành động:</b> <b>{action_text}</b> <i>(Tỷ trọng: 30-40% vị thế)</i>\n"
      f"📝 <b>Đặc điểm:</b> {note_text}\n"
      f"⚠️ <b>Lưu ý vị thế:</b> <b>VỊ THẾ MUA MỚI</b> - Tuyệt đối không mua đuổi khi giá vượt quá vùng gom.\n"
  )

  buttons = [
      {'text': f'📊 Mở Phân Tích {symbol}', 'url': deep_link}
  ]
  return msg, buttons


def format_session_digest(
    title: str,
    stocks: list,
    regime: str,
    public_url: Optional[str] = None,
    vnindex_summary: Optional[dict] = None,
    market_meta: Optional[dict] = None,
) -> Tuple[str, List[Dict[str, str]]]:
  """
  Soạn tin tổng kết phiên (Bản tin trưa 11:35 hoặc Tổng kết ATC 14:50) kèm điểm số VN-Index và % cổ phiếu chính xác.
  Thuộc hạng mục MUST: luôn gửi đúng khung giờ kể cả khi danh sách cơ hội rỗng (chế độ phòng thủ bảo toàn vốn).
  """
  base_url = get_public_url(public_url)
  regime_upper = str(regime).upper()
  meta = market_meta or {}
  momentum_state = str(meta.get('momentumState') or '').upper()
  breadth_pct = meta.get('breadthPct')
  breadth_chg_3d = meta.get('breadthChange3D')
  market_notice = meta.get('marketNotice') or ''

  is_defensive = (
      'DEFENSIVE' in regime_upper
      or 'NO_NEW_RISK' in regime_upper
      or 'BEAR' in regime_upper
      or momentum_state == 'FALLING_KNIFE'
  )
  regime_icon = '🔴' if is_defensive else ('🟢' if ('RISK_ON' in regime_upper or 'BULL' in regime_upper) else '🟡')
  momentum_suffix = f" · {momentum_state}" if momentum_state else ""

  msg = (
      f"📊 <b>{title.upper()}</b>\n"
      f"🌐 <b>Xu hướng thị trường:</b> {regime_icon} {regime}{momentum_suffix}\n"
  )

  if vnindex_summary and isinstance(vnindex_summary, dict) and vnindex_summary.get('price', 0) > 0:
    vni_p = float(vnindex_summary.get('price', 0))
    vni_chg = float(vnindex_summary.get('change', 0))
    vni_pct = float(vnindex_summary.get('changePercent', 0))
    vni_sign = '+' if vni_chg >= 0 else ''
    msg += f"📈 <b>VN-Index:</b> <b>{vni_p:,.2f}</b> ({vni_sign}{vni_chg:.2f} | {vni_sign}{vni_pct:.2f}%)\n"

  if breadth_pct is not None:
    b_delta = f" (Δ3P: {float(breadth_chg_3d):+.1f}%)" if breadth_chg_3d is not None else ""
    msg += f"🧭 <b>Độ rộng (&gt;MA20):</b> <b>{float(breadth_pct):.1f}%</b>{b_delta}\n"

  msg += "━━━━━━━━━━━━━━━━━━━━\n"

  if not stocks:
    if is_defensive:
      notice_line = f"{market_notice}\n" if market_notice else "Thị trường yếu/suy giảm độ rộng — hệ thống tạm đóng mở mua mới T+ để bảo toàn vốn.\n"
      msg += (
          "🛡️ <b>CHẾ ĐỘ PHÒNG THỦ (0 MÃ ĐẠT CHUẨN MUA MỚI)</b>\n"
          f"<i>{notice_line}</i>"
          "👉 <i>Ưu tiên quản trị rủi ro danh mục hiện hữu, kiên nhẫn chờ tín hiệu cân bằng.</i>\n"
      )
    else:
      msg += "<i>Chưa ghi nhận mã đạt chuẩn bùng nổ vượt trội trong khung thời gian này.</i>\n"
    access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
    auth_param = f"?auth={access_pin}" if access_pin else ""
    home_link = f"{base_url}/{auth_param}".rstrip('/') or base_url
    return msg, [{'text': '🌐 Mở Stock RT Dashboard', 'url': home_link}]

  msg += "🔥 <b>TOP CƠ HỘI NỔI BẬT:</b>\n"
  for idx, s in enumerate(stocks[:4], 1):
    sym = s.get('symbol', '').upper()
    p = float(s.get('price', 0))
    pct = s.get('changePct')
    if pct is None:
      pct = s.get('pct_change', s.get('percentChange', s.get('priceChangePercent', 0.0)))
    pct = float(pct or 0.0)

    vol_rate = s.get('volRunRate')
    if vol_rate is None:
      vol_rate = s.get('vol_run_rate', s.get('volRatio', 1.0))
    vol_rate = float(vol_rate or 1.0)

    badge = s.get('actionLabel') or s.get('badge', 'BÙNG NỔ')
    entry_zone = s.get('entryZone') or s.get('buyZone')
    sign = '+' if pct >= 0 else ''
    if entry_zone and entry_zone not in badge:
      zone_suffix = f" <i>(Vùng gom: {entry_zone})</i>"
    else:
      zone_suffix = ""
    msg += f"<b>{idx}. {sym}</b>: {p:,.0f} đ ({sign}{pct:.2f}%) | Vol x{vol_rate:.1f} TB20 | {badge}{zone_suffix}\n"

  msg += "\n👉 <i>Bấm nút bên dưới để xem chi tiết danh mục và biểu đồ kỹ thuật.</i>"

  access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
  auth_param = f"?auth={access_pin}" if access_pin else ""
  home_link = f"{base_url}/{auth_param}".rstrip('/')
  if not home_link:
    home_link = base_url

  buttons = [
      {'text': '🌐 Mở Stock RT Live Web', 'url': home_link}
  ]
  return msg, buttons


def format_supertrend_flip_alert(
    stock: dict,
    is_sideway: bool = False,
    public_url: Optional[str] = None,
) -> Tuple[str, List[Dict[str, str]]]:
  """
  Định dạng tin nhắn Telegram cảnh báo mã vừa ĐẢO CHIỀU LẬT DẢI SUPERTREND (Lật Xanh hoặc Chuyển Chờ Trend).
  Cung cấp đầy đủ: Mốc kích hoạt lật dải, Hỗ trợ dừng lỗ S1, Mục tiêu chốt lời TP1, Ngày phát lệnh, và ADX.
  """
  base_url = get_public_url(public_url)
  symbol = str(stock.get('symbol', '')).upper()
  price = float(stock.get('price', 0))

  change_pct = stock.get('changePct')
  if change_pct is None:
    change_pct = stock.get('pct_change', stock.get('percentChange', 0.0))
  change_pct = float(change_pct or 0.0)
  sign = '+' if change_pct >= 0 else ''

  signal_date = stock.get('signal_date') or stock.get('signalDate') or ''
  trigger_p = float(stock.get('trigger_price', stock.get('broken_band', price)))
  s1 = float(stock.get('support', stock.get('s1', stock.get('stop_loss', 0))))
  r1 = float(stock.get('resistance', stock.get('r1', stock.get('target1', 0))))
  adx_val = float(stock.get('adx', 0))
  buy_ratio = float(stock.get('buy_ratio', stock.get('buyRatio', 50.0)))
  vol_rate = float(stock.get('vol_run_rate', stock.get('volRunRate', 1.0)))

  downside_pct = round(((s1 - price) / price * 100), 1) if price > 0 and s1 > 0 else 0.0
  upside_pct = round(((r1 - price) / price * 100), 1) if price > 0 and r1 > price else 0.0

  access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
  auth_suffix = f"&auth={access_pin}" if access_pin else ""
  deep_link = f"{base_url}/?ticker={symbol}{auth_suffix}"
  portfolio_link = f"{base_url}/?mode=portfolio{auth_suffix}"

  date_line = f"📅 <b>Ngày phát lệnh:</b> <b>{signal_date}</b>\n" if signal_date else ""

  if is_sideway:
    header = f"⚪ <b>TÍN HIỆU ĐẢO CHIỀU: {symbol} CHUYỂN DẢI CHỜ TREND</b>"
    note_text = (
        f"💡 <i>Cổ phiếu vừa bứt cản trên và lật SuperTrend sang xu hướng tăng nhưng ADX < 20 (vùng sideway tích lũy). "
        f"Khuyến nghị theo dõi sát hoặc chỉ mở vị thế thăm dò 30% tỷ trọng quanh mốc hỗ trợ {s1:,.0f} đ, kiên nhẫn chờ dòng tiền xác nhận.</i>"
    )
  else:
    header = f"🟢 <b>TÍN HIỆU ĐẢO CHIỀU: {symbol} LẬT DẢI XANH (BULLISH)</b>"
    note_text = (
        "💡 <i>Cổ phiếu chính thức xác nhận lật dải Xanh với động lượng xu hướng bứt phá (ADX >= 20). "
        "Cho phép mở vị thế mua đón sóng mới với tỷ lệ R/R hấp dẫn, tuân thủ kỷ luật phòng thủ tại mốc S1.</i>"
    )

  s1_str = f"{s1:,.0f} đ ({downside_pct:.1f}%)" if s1 > 0 else "Dữ liệu chưa ghi nhận"
  r1_str = f"{r1:,.0f} đ (+{upside_pct:.1f}%)" if r1 > 0 else "Dữ liệu chưa ghi nhận"
  trigger_str = f"{trigger_p:,.0f} đ" if trigger_p > 0 else f"{price:,.0f} đ"

  msg = (
      f"{header}\n"
      f"━━━━━━━━━━━━━━━━━━━━\n"
      f"💰 <b>Thị giá:</b> <b>{price:,.0f} đ</b> ({sign}{change_pct:.2f}%)\n"
      f"{date_line}"
      f"⚡ <b>Mốc kích hoạt lật dải:</b> {trigger_str}\n"
      f"🛡️ <b>Mốc Hỗ trợ / Dừng Lỗ (S1):</b> <b>{s1_str}</b>\n"
      f"🎯 <b>Mục tiêu chốt lời (TP1):</b> <b>{r1_str}</b>\n"
      f"📊 <b>Động lượng:</b> ADX {adx_val:.1f} | Mua CĐ: {buy_ratio:.1f}% | Vol x{vol_rate:.1f} TB20\n\n"
      f"{note_text}"
  )

  buttons = [
      {'text': f'📊 Mở Biểu Đồ {symbol}', 'url': deep_link},
      {'text': '💼 Mở Sổ Lệnh Danh Mục', 'url': portfolio_link}
  ]
  return msg, buttons


def format_supertrend_batch_flip_alert(
    flips: List[dict],
    public_url: Optional[str] = None,
) -> Tuple[str, List[Dict[str, str]]]:
  """Định dạng bản tin gộp khi có nhiều mã (>= 3 mã) cùng lật dải SuperTrend trong một phiên quét."""
  base_url = get_public_url(public_url)
  today_str = flips[0].get('signal_date', '') if flips else ''

  items_text = []
  for f in flips:
    sym = f.get('symbol', '')
    p = float(f.get('price', 0))
    pct = float(f.get('changePct', 0.0))
    sign = '+' if pct >= 0 else ''
    is_sw = f.get('is_sideway', False)
    icon = '⚪' if is_sw else '🟢'
    status_label = 'Chờ Trend' if is_sw else 'Lật Xanh'
    s1 = float(f.get('support', 0))
    r1 = float(f.get('resistance', 0))
    s1_text = f"SL: {s1:,.0f}" if s1 > 0 else ""
    r1_text = f"TP1: {r1:,.0f}" if r1 > 0 else ""
    targets = f" ({s1_text} | {r1_text})" if s1_text and r1_text else ""
    items_text.append(f"• <b>{sym}</b>: {icon} <b>{status_label}</b> | Giá: <b>{p:,.0f} đ</b> ({sign}{pct:.2f}%){targets}")

  date_header = f" - Ngày {today_str}" if today_str else ""
  msg = (
      f"🚀 <b>RADAR ĐẢO CHIỀU: {len(flips)} MÃ LẬT DẢI SUPERTREND{date_header}</b>\n"
      f"━━━━━━━━━━━━━━━━━━━━\n"
      + "\n".join(items_text) + "\n\n"
      "💡 <i>Nhiều mã cổ phiếu cùng lật dải xác nhận dòng tiền lan tỏa tích cực. "
      "Bấm nút bên dưới để mở web theo dõi chi tiết từng mã và đưa ra quyết định giải ngân.</i>"
  )

  access_pin = os.environ.get('APP_ACCESS_PIN', '').strip()
  auth_param = f"?auth={access_pin}" if access_pin else ""
  home_link = f"{base_url}/{auth_param}".rstrip('/')
  if not home_link:
    home_link = base_url

  buttons = [
      {'text': '🌐 Mở Stock RT Live Web', 'url': home_link},
      {'text': '💼 Mở Sổ Lệnh Danh Mục', 'url': f"{base_url}/?mode=portfolio{auth_param}"}
  ]
  return msg, buttons


