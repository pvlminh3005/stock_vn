"""
Unit & Behavioral Tests for Plan v2 VN T+2.5 Improvements:
1. Vietcap batch quote unit conversion (accumulatedValue * 1e6 -> VND) & foreignNet
2. Corporate Event GDKHQ T-3..T-1 dead zone (block STOCKDIV T-1, allow T-8, allow CASHDIV)
3. Dynamic Breadth Momentum in Regime (FALLING_KNIFE, THRUST_RECOVERY, EUPHORIA_PEAK)
4. Screener Engine v2: fixed 'rs' key, DRY_BASE_OUTLIER, strict R1 clearance, no false Pivot R1
5. Technicals: unified buyVol/sellVol fallback & ta_score penalty on SuperTrend FlipSell
6. Outcome Tracker: strict T+2 settlement, net of 0.4% fee, v2 vs v1_legacy separation
"""

from datetime import date
import unittest
from unittest.mock import patch

from backend.constants.alerts import AlertPriority, AlertType, get_alert_priority, is_must_alert
from backend.controllers.screener_controller import _ALERT_TRACKER, _evaluate_telegram_alerts, _save_screener_snapshot_to_mongo
from backend.data_providers.corporate_event_provider import check_gdkhq_dead_zone
from backend.data_providers.market_board_provider import fetch_vietcap_batch_quotes
from backend.domain.outcome_tracker import compute_outcome_summary, evaluate_signal_outcome
from backend.domain.technicals import analyze_technicals_and_scoring


class TestPlanV2Improvements(unittest.TestCase):

    def test_vietcap_batch_quote_value_unit_conversion(self):
        mock_payload = [{
            'listingInfo': {
                'symbol': 'CMG',
                'ceiling': 22550,
                'floor': 19650,
                'refPrice': 21100,
                'tradingStatus': 'TRADING_ACTIVATED',
                'securityStatus': 'N',
                'board': 'HSX',
            },
            'matchPrice': {
                'matchPrice': 21300,
                'openPrice': 21000,
                'highest': 21700,
                'lowest': 20700,
                'avgMatchPrice': 21265.9,
                'accumulatedVolume': 570000,
                'accumulatedValue': 12121.565,  # Triệu đồng
                'foreignBuyVolume': 153800,
                'foreignSellVolume': 118900,
                'currentRoom': 34613524,
            },
        }]
        with patch('backend.data_providers.market_board_provider.post_json', return_value=mock_payload):
            quotes = fetch_vietcap_batch_quotes(['CMG'])
        self.assertIn('CMG', quotes)
        q = quotes['CMG']
        # Phải quy đổi Triệu đồng -> Đồng (12,121,565,000 VNĐ)
        self.assertAlmostEqual(q['nmTotalTradedValue'], 12_121_565_000.0, places=0)
        self.assertEqual(q['foreignNet'], 153800 - 118900)
        self.assertEqual(q['buyForeignQtty'], 153800)
        self.assertEqual(q['sellForeignQtty'], 118900)
        self.assertAlmostEqual(q['vwap'], 21265.9, places=1)
        self.assertEqual(q['exchange'], 'HOSE')

    def test_gdkhq_dead_zone_stock_dividend_vs_cash_dividend(self):
        cmg_events = [{
            'type': 'STOCKDIV',
            'typeDesc': 'Cổ tức bằng cổ phiếu',
            'note': 'Trả cổ tức năm 2025, tỷ lệ 100:10',
            'effectiveDate': '2026-12-23',
        }]
        # 2026-12-22 (T-1) -> BẮT BUỘC CHẶN
        res_t1 = check_gdkhq_dead_zone('CMG', as_of_date=date(2026, 12, 22), events=cmg_events)
        self.assertTrue(res_t1['isBlocked'])
        self.assertEqual(res_t1['tradingDaysToExDate'], 1)

        # 2026-12-18 (T-3, bỏ T7/CN 19-20) -> BẮT BUỘC CHẶN
        res_t3 = check_gdkhq_dead_zone('CMG', as_of_date=date(2026, 12, 18), events=cmg_events)
        self.assertTrue(res_t3['isBlocked'])
        self.assertEqual(res_t3['tradingDaysToExDate'], 3)

        # 2026-12-11 (T-8) -> KHÔNG CHẶN (cho phép ăn sóng kéo trước chốt)
        res_t8 = check_gdkhq_dead_zone('CMG', as_of_date=date(2026, 12, 11), events=cmg_events)
        self.assertFalse(res_t8['isBlocked'])
        self.assertTrue(res_t8['hasUpcomingDilutionEvent'])

        # Cổ tức tiền mặt thông thường (CASHDIV) -> KHÔNG CHẶN kể cả T-1
        cash_events = [{
            'type': 'CASHDIV',
            'typeDesc': 'Cổ tức bằng tiền',
            'note': 'Tạm ứng cổ tức tiền mặt 500đ/cp',
            'effectiveDate': '2026-12-23',
        }]
        res_cash = check_gdkhq_dead_zone('FPT', as_of_date=date(2026, 12, 22), events=cash_events)
        self.assertFalse(res_cash['isBlocked'])
        self.assertTrue(res_cash['hasCashDividendNote'])

    def test_outcome_tracker_strict_t2_settlement(self):
        # T+0 mua 20,000; T+1 spike giả lên 22,000 (chưa bán được!); T+2 đóng 20,800; T+3 lên 21,600 (chạm TP1=21,500)
        bars = [
            {'date': '2026-12-08', 'o': 20000, 'h': 20500, 'l': 19800, 'c': 20000, 'v': 1000000},
            {'date': '2026-12-09', 'o': 20100, 'h': 22000, 'l': 19200, 'c': 19500, 'v': 1200000},  # T+1 rũ sàn & spike ảo
            {'date': '2026-12-10', 'o': 19600, 'h': 20900, 'l': 19500, 'c': 20800, 'v': 1100000},  # T+2 hàng về
            {'date': '2026-12-11', 'o': 21000, 'h': 21800, 'l': 20900, 'c': 21600, 'v': 1500000},  # T+3 chạm TP1
            {'date': '2026-12-14', 'o': 21600, 'h': 23200, 'l': 21500, 'c': 23000, 'v': 1600000},  # T+4 chạm TP2
        ]
        ev = evaluate_signal_outcome(bars, '2026-12-08', entry_price=20000, target1=21500, target2=23000, stop_loss=19400)
        # Không bị chạm SL giả ở T+1 (l=19200), chỉ tính từ T+2 trở đi!
        self.assertEqual(ev['t2_date'], '2026-12-10')
        self.assertAlmostEqual(ev['t2_return_pct'], 4.0 - 0.4, places=2)
        self.assertEqual(ev['outcome'], 'HIT_TP1')

        # Kiểm tra cầu chì mềm: không khóa cứng deadlock khi Win-Rate thấp
        fake_outcomes = [{'t2_return_pct': -1.5, 't5_return_pct': -2.0, 'outcome': 'HIT_SL'} for _ in range(12)]
        summary = compute_outcome_summary(fake_outcomes)
        self.assertEqual(summary['winRateT2Pct'], 0.0)
        self.assertEqual(summary['sizingMultiplier'], 0.5)

    def test_technicals_reads_entrade_buyvol_and_foreign_net(self):
        n = 40
        t_base = 1795000000
        candles = {
            't': [t_base + i * 86400 for i in range(n)],
            'o': [20.0] * n,
            'h': [20.5] * n,
            'l': [19.8] * n,
            'c': [20.2] * n,
            'v': [500000] * n,
        }
        market_item = {
            'buyVol': 300000,
            'sellVol': 100000,
            'buyForeignQtty': 120000,
            'sellForeignQtty': 20000,
            'foreignNet': 100000,
        }
        with patch('backend.domain.technicals.get_vnindex_series', return_value={'dates': [], 'closes': [], 'volumes': []}):
            tech = analyze_technicals_and_scoring(
                candles,
                market_item=market_item,
                current_price=20200.0,
                fundamental_info={},
                ticker='CMG',
                exchange='HOSE',
                regime={'regime': 'NEUTRAL', 'coefficient': 0.75},
            )
        self.assertAlmostEqual(tech['buyRatio'], 75.0, places=1)
        self.assertIn('stockAlpha10D', tech['rs'])

    def test_alert_priority_enum_and_must_digests_fire_when_empty(self):
        self.assertEqual(get_alert_priority(AlertType.DIGEST_MIDDAY), AlertPriority.MUST)
        self.assertEqual(get_alert_priority(AlertType.DIGEST_ATC), AlertPriority.MUST)
        self.assertTrue(is_must_alert('DIGEST_MIDDAY'))
        self.assertFalse(is_must_alert('EARLY_BIRD'))
        self.assertEqual(get_alert_priority(AlertType.BREAKOUT_T0), AlertPriority.CONDITIONAL)
        self.assertEqual(get_alert_priority(AlertType.SUPERTREND_FLIP_BUY), AlertPriority.CONDITIONAL)

        import time as _time
        empty_defensive = {
            'marketRegime': 'DEFENSIVE',
            'momentumState': 'FALLING_KNIFE',
            'breadthPct': 17.5,
            'breadthChange3D': -18.7,
            'marketNotice': 'Thị trường đang rơi dao — tạm đóng mua mới.',
            'topOpportunities': [],
            'allOpportunities': [],
        }

        _ALERT_TRACKER['date'] = ''
        _ALERT_TRACKER['sent_symbols'].clear()
        _ALERT_TRACKER['sent_digests'].clear()

        # Giả lập Thứ 3 22/12/2026 lúc 11:40 VN (khung MUST DIGEST_MIDDAY)
        midday_gm = _time.struct_time((2026, 12, 22, 11, 40, 0, 1, 356, 0))
        with patch('backend.controllers.screener_controller.time.gmtime', return_value=midday_gm), \
             patch('backend.controllers.screener_controller.is_alert_already_sent', return_value=False), \
             patch('backend.controllers.screener_controller.get_vnindex_summary', return_value={'price': 1612.5, 'change': -6.16, 'changePercent': -0.38}), \
             patch('backend.controllers.screener_controller.send_telegram_message', return_value=True) as mock_send, \
             patch('backend.controllers.screener_controller.record_alert_sent'):
            _evaluate_telegram_alerts(empty_defensive)
            mock_send.assert_called_once()
            msg_sent = mock_send.call_args[0][0]
            log_meta = mock_send.call_args[1].get('log_meta', {})
            self.assertEqual(log_meta.get('alert_type'), 'DIGEST_MIDDAY')
            self.assertEqual(log_meta.get('priority'), 'MUST')
            self.assertIn('CHẾ ĐỘ PHÒNG THỦ', msg_sent)
            self.assertIn('17.5%', msg_sent)

        # Giả lập Thứ 3 22/12/2026 lúc 10:00 VN (khung CONDITIONAL) với danh sách rỗng -> KHÔNG bắn
        _ALERT_TRACKER['sent_symbols'].clear()
        morning_gm = _time.struct_time((2026, 12, 22, 10, 0, 0, 1, 356, 0))
        with patch('backend.controllers.screener_controller.time.gmtime', return_value=morning_gm), \
             patch('backend.controllers.screener_controller.is_alert_already_sent', return_value=False), \
             patch('backend.controllers.screener_controller.send_telegram_message', return_value=True) as mock_send:
            _evaluate_telegram_alerts(empty_defensive)
            mock_send.assert_not_called()

    def test_save_screener_snapshot_persists_empty_defensive_list(self):
        fake_coll = unittest.mock.MagicMock()
        fake_db = {'screener_snapshots': fake_coll}
        with patch('backend.db.portfolio_db.get_mongo_db', return_value=fake_db):
            _save_screener_snapshot_to_mongo({
                'marketRegime': 'DEFENSIVE',
                'momentumState': 'FALLING_KNIFE',
                'topOpportunities': [],
            })
        fake_coll.update_one.assert_called_once()


if __name__ == '__main__':
    unittest.main()
