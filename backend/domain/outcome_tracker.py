"""
Stock RT - Recommendation Outcome Tracker (Hậu kiểm vòng đời đề xuất T+2 / T+5)
Chỉ chấm kết quả từ phiên T+2 trở đi (tuân thủ nghiêm ngặt luật thanh toán T+2 tại Việt Nam),
đã trừ 0.4% phí/thuế hai chiều.
Tách biệt rõ engine_version: 'v1_legacy' (trước 2026-12-22) vs 'v2' (cơ chế mới),
tránh hiện tượng deadlock khi backfill dữ liệu cũ.
"""

import logging
import re
import time
from typing import Any, Dict, List, Optional

from backend.constants.db import COLL_RECOMMENDATION_OUTCOMES, COLL_TELEGRAM_SENT_LOGS
from backend.data_providers.entrade_provider import fetch_chart_data
from backend.models.db_models import RecommendationOutcome

logger = logging.getLogger('outcome_tracker')

V2_CUTOFF_DATE = '2026-12-22'
ROUNDTRIP_FEE_PCT = 0.4

_STATS_CACHE: Dict[str, Any] = {'ts': 0.0, 'data': None}
_STATS_CACHE_TTL_SEC = 300  # 5 phút


def _parse_price(val: Any) -> float:
  if val is None or val == '':
    return 0.0
  if isinstance(val, (int, float)):
    return float(val)
  m = re.search(r'[\d,\.]+', str(val))
  if not m:
    return 0.0
  try:
    v = float(m.group(0).replace(',', ''))
    return v * 1000.0 if 0 < v < 500 else v
  except ValueError:
    return 0.0


def evaluate_signal_outcome(
    bars: List[Dict[str, Any]],
    signal_date: str,
    entry_price: float,
    target1: float = 0.0,
    target2: float = 0.0,
    stop_loss: float = 0.0,
) -> Dict[str, Any]:
  """
  Hàm thuần định lượng chấm điểm 1 tín hiệu mua từ chuỗi nến 1D:
  - Chỉ xét khớp chốt lời/cắt lỗ từ phiên bar_idx >= signal_idx + 2 (chiều T+2).
  - Lợi nhuận ròng = % thay đổi - 0.4% phí/thuế.
  """
  out: Dict[str, Any] = {
      't2_date': '',
      't2_close': 0.0,
      't2_return_pct': None,
      't5_return_pct': None,
      'max_favorable_t2_t5_pct': None,
      'outcome': 'PENDING_T2',
  }
  if not bars or entry_price <= 0 or not signal_date:
    return out

  sig_idx = None
  for i, b in enumerate(bars):
    if b['date'] >= signal_date:
      sig_idx = i
      break
  if sig_idx is None or sig_idx + 2 >= len(bars):
    return out

  t2_bar = bars[sig_idx + 2]
  out['t2_date'] = t2_bar['date']
  out['t2_close'] = round(float(t2_bar['c']), 2)
  out['t2_return_pct'] = round(((t2_bar['c'] - entry_price) / entry_price) * 100.0 - ROUNDTRIP_FEE_PCT, 2)

  sell_window = bars[sig_idx + 2 : min(len(bars), sig_idx + 7)]
  if sig_idx + 5 < len(bars):
    t5_c = bars[sig_idx + 5]['c']
    out['t5_return_pct'] = round(((t5_c - entry_price) / entry_price) * 100.0 - ROUNDTRIP_FEE_PCT, 2)

  if sell_window:
    max_h = max(b['h'] for b in sell_window)
    out['max_favorable_t2_t5_pct'] = round(((max_h - entry_price) / entry_price) * 100.0, 2)

  eff_tp1 = target1 if target1 > entry_price else entry_price * 1.05
  eff_tp2 = target2 if target2 > eff_tp1 else 0.0
  eff_sl = stop_loss if (0 < stop_loss < entry_price) else entry_price * 0.95

  outcome = 'EXPIRED_T5' if len(sell_window) >= 4 else 'OPEN_T2'
  for b in sell_window:
    if eff_tp2 > 0 and b['h'] >= eff_tp2:
      outcome = 'HIT_TP2'
      break
    if b['h'] >= eff_tp1:
      outcome = 'HIT_TP1'
      break
    if b['c'] <= eff_sl or b['l'] <= eff_sl:
      outcome = 'HIT_SL'
      break

  out['outcome'] = outcome
  return out


def compute_outcome_summary(outcomes: List[Dict[str, Any]]) -> Dict[str, Any]:
  """Tính Win-Rate T+2, Avg Net T+2, Hit TP1/TP2, Profit Factor (không hardcode)."""
  completed = [o for o in outcomes if o.get('t2_return_pct') is not None]
  if not completed:
    return {
        'total': len(outcomes),
        'completedT2': 0,
        'winRateT2Pct': None,
        'avgNetT2Pct': None,
        'avgNetT5Pct': None,
        'hitTpCount': 0,
        'hitSlCount': 0,
        'profitFactorT2': None,
        'sizingMultiplier': 1.0,
    }

  wins = [o for o in completed if float(o['t2_return_pct']) > 0]
  t5_vals = [float(o['t5_return_pct']) for o in completed if o.get('t5_return_pct') is not None]
  pos_sum = sum(float(o['t2_return_pct']) for o in completed if float(o['t2_return_pct']) > 0)
  neg_sum = sum(abs(float(o['t2_return_pct'])) for o in completed if float(o['t2_return_pct']) <= 0)
  win_rate = round(len(wins) / len(completed) * 100.0, 1)

  # Cầu chì mềm (không deadlock): chỉ giảm 50% size khi mẫu >= 10 và win-rate < 40%
  sizing_mult = 0.5 if (len(completed) >= 10 and win_rate < 40.0) else 1.0

  return {
      'total': len(outcomes),
      'completedT2': len(completed),
      'winRateT2Pct': win_rate,
      'avgNetT2Pct': round(sum(float(o['t2_return_pct']) for o in completed) / len(completed), 2),
      'avgNetT5Pct': round(sum(t5_vals) / len(t5_vals), 2) if t5_vals else None,
      'hitTpCount': sum(1 for o in completed if o.get('outcome') in ('HIT_TP1', 'HIT_TP2')),
      'hitSlCount': sum(1 for o in completed if o.get('outcome') == 'HIT_SL'),
      'profitFactorT2': round(pos_sum / neg_sum, 2) if neg_sum > 0 else None,
      'sizingMultiplier': sizing_mult,
  }


def sync_and_get_recommendation_stats(limit: int = 120, force_refresh: bool = False) -> Dict[str, Any]:
  """
  Đồng bộ hậu kiểm từ telegram_sent_logs sang recommendation_outcomes trên MongoDB Atlas
  và trả về thống kê tách riêng `v2` vs `v1_legacy`.
  """
  now = time.time()
  if not force_refresh and _STATS_CACHE['data'] and (now - _STATS_CACHE['ts'] < _STATS_CACHE_TTL_SEC):
    return _STATS_CACHE['data']

  from backend.db.portfolio_db import get_mongo_db
  db = get_mongo_db()
  if db is None:
    return {
        'v2': compute_outcome_summary([]),
        'v1Legacy': compute_outcome_summary([]),
        'recent': [],
        'dataAvailable': False,
        'note': 'Dữ liệu chưa ghi nhận (MongoDB chưa kết nối).',
    }

  try:
    logs = list(db[COLL_TELEGRAM_SENT_LOGS].find().sort('sent_at', -1).limit(limit))
  except Exception as e:
    logger.warning('Lỗi đọc telegram_sent_logs: %s', e)
    logs = []

  charts_cache: Dict[str, List[Dict[str, Any]]] = {}

  def _get_bars(sym: str) -> List[Dict[str, Any]]:
    if sym in charts_cache:
      return charts_cache[sym]
    try:
      d = fetch_chart_data(sym, days=90, resolution='1D')
      if not d or not d.get('c'):
        charts_cache[sym] = []
        return []
      scale = 1000 if d['c'][-1] < 1000 else 1
      bars = []
      for i in range(len(d['t'])):
        dt = time.strftime('%Y-%m-%d', time.gmtime(d['t'][i] + 7 * 3600))
        bars.append({
            'date': dt,
            'o': float(d['o'][i] * scale),
            'h': float(d['h'][i] * scale),
            'l': float(d['l'][i] * scale),
            'c': float(d['c'][i] * scale),
            'v': int(d['v'][i]),
        })
      charts_cache[sym] = bars
      return bars
    except Exception:
      charts_cache[sym] = []
      return []

  evaluated_all: List[Dict[str, Any]] = []
  seen_keys = set()

  for l in logs:
    alert_type = str(l.get('alert_type') or '').upper()
    if alert_type == 'TEST_ALERT' or not alert_type:
      continue
    sent_time_vn = str(l.get('sent_time_vn') or '')
    sig_date = sent_time_vn[:10]
    if not sig_date:
      continue
    engine_ver = 'v2' if sig_date >= V2_CUTOFF_DATE else 'v1_legacy'
    regime_str = str(l.get('market_regime') or '')

    for s in (l.get('stocks') or []):
      if not isinstance(s, dict):
        continue
      sym = str(s.get('symbol') or '').strip().upper()
      entry = _parse_price(s.get('price'))
      if not sym or entry <= 0:
        continue
      key = f'{engine_ver}_{sig_date}_{alert_type}_{sym}'
      if key in seen_keys:
        continue
      seen_keys.add(key)

      tp1 = _parse_price(s.get('target1'))
      tp2 = _parse_price(s.get('target2'))
      sl = _parse_price(s.get('stop_loss'))

      bars = _get_bars(sym)
      ev = evaluate_signal_outcome(bars, sig_date, entry, tp1, tp2, sl)

      rec_obj = RecommendationOutcome(
          key=key,
          symbol=sym,
          alert_type=alert_type,
          signal_date=sig_date,
          engine_version=engine_ver,
          market_regime=regime_str,
          entry_price=entry,
          target1=tp1,
          target2=tp2,
          stop_loss=sl,
          t2_date=ev['t2_date'],
          t2_close=ev['t2_close'],
          t2_return_pct=ev['t2_return_pct'],
          t5_return_pct=ev['t5_return_pct'],
          max_favorable_t2_t5_pct=ev['max_favorable_t2_t5_pct'],
          outcome=ev['outcome'],
      )
      rec_dict = rec_obj.to_dict()
      evaluated_all.append(rec_dict)
      try:
        db[COLL_RECOMMENDATION_OUTCOMES].update_one(
            RecommendationOutcome.filter_by_key(key),
            {'$set': rec_obj.to_doc()},
            upsert=True,
        )
      except Exception:
        pass

  v2_list = [r for r in evaluated_all if r.get('engine_version') == 'v2']
  v1_list = [r for r in evaluated_all if r.get('engine_version') == 'v1_legacy']

  payload = {
      'dataAvailable': True,
      'engineVersion': 'v2',
      'v2CutoffDate': V2_CUTOFF_DATE,
      'v2': compute_outcome_summary(v2_list),
      'v1Legacy': compute_outcome_summary(v1_list),
      'recent': evaluated_all[:25],
      'updatedAt': int(now),
  }
  _STATS_CACHE['ts'] = now
  _STATS_CACHE['data'] = payload
  return payload
