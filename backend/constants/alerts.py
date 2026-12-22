"""
Stock RT - Alert Priority & Type Enum Registry
- MUST: Bản tin định kỳ bắt buộc theo lịch (DIGEST_MIDDAY, DIGEST_ATC).
- CONDITIONAL: Các tín hiệu mua/lật dải chỉ phát khi thỏa điều kiện định lượng.
"""

from enum import Enum


class AlertPriority(str, Enum):
    MUST = 'MUST'
    CONDITIONAL = 'CONDITIONAL'


class AlertType(str, Enum):
    DIGEST_MIDDAY = 'DIGEST_MIDDAY'
    DIGEST_ATC = 'DIGEST_ATC'
    EARLY_BIRD = 'EARLY_BIRD'
    ACTIONABLE_GREEN_BUY = 'ACTIONABLE_GREEN_BUY'
    ACTIONABLE_LEADER_BUY = 'ACTIONABLE_LEADER_BUY'
    BREAKOUT_PIVOT = 'BREAKOUT_PIVOT'
    BREAKOUT_T0 = 'BREAKOUT_T0'
    GOLDEN_HOUR = 'GOLDEN_HOUR'
    SUPERTREND_FLIP_BUY = 'SUPERTREND_FLIP_BUY'
    SUPERTREND_WAIT_SIDEWAY = 'SUPERTREND_WAIT_SIDEWAY'
    SUPERTREND_FLIP_BATCH = 'SUPERTREND_FLIP_BATCH'

    @property
    def priority(self) -> AlertPriority:
        return AlertPriority.MUST if self in _MUST_TYPES else AlertPriority.CONDITIONAL


_MUST_TYPES = frozenset({AlertType.DIGEST_MIDDAY, AlertType.DIGEST_ATC})


def get_alert_priority(alert_type) -> AlertPriority:
    if isinstance(alert_type, AlertType):
        return alert_type.priority
    try:
        return AlertType(str(alert_type).strip().upper()).priority
    except ValueError:
        return AlertPriority.CONDITIONAL


def is_must_alert(alert_type) -> bool:
    return get_alert_priority(alert_type) == AlertPriority.MUST
