import { formatStockPrice, formatCompactNumber } from '../utils.js?v=4.0';
import {
  TPLUS_SUPERTREND_PERIOD,
  TPLUS_SUPERTREND_MULTIPLIER,
  MIDTERM_SUPERTREND_PERIOD,
  MIDTERM_SUPERTREND_MULTIPLIER,
  ADX_PERIOD,
  ADX_SIDEWAY_THRESHOLD
} from '../constants/indicators.js?v=4.0';

let chart = null;
let candleSeries = null;
let volumeSeries = null;
let ma20Series = null;
let ma50Series = null;
let superTrendCloudPrimitive = null;

// Quản lý Price Lines & Observers tránh memory leak
let activePriceLines = [];
let cachedPriceLinesConfig = null;
let chartResizeObserver = null;
let isResizeListenerAttached = false;

// State for SuperTrend Ribbon Indicator (ATR Volatility Band & Directional Trend)
let isSuperTrendEnabled = true;
let cachedCandles = [];
let cachedResolution = '1D';
let isSuperTrendToggleAttached = false;
let isStHudToggleAttached = false;
let isStHudVisibilityAttached = false;
let hasActiveStHudData = false;
let lastHudViewportIsMobile = null;
const ST_HUD_STORAGE_PREFIX = 'stock_rt_st_hud_visible_';

function isMobileHudViewport() {
  return typeof window !== 'undefined' && window.innerWidth < 640;
}

function getStHudVisibilityPreference() {
  const isMob = isMobileHudViewport();
  const key = `${ST_HUD_STORAGE_PREFIX}${isMob ? 'mobile' : 'desktop'}`;
  try {
    const saved = window.localStorage.getItem(key);
    if (saved === '1') return true;
    if (saved === '0') return false;
  } catch (_) {}
  // Mặc định thu gọn trên điện thoại (<640px) để không che biểu đồ, mở rộng trên màn hình lớn
  return !isMob;
}

function setStHudVisibilityPreference(isVisible) {
  const isMob = isMobileHudViewport();
  const key = `${ST_HUD_STORAGE_PREFIX}${isMob ? 'mobile' : 'desktop'}`;
  try {
    window.localStorage.setItem(key, isVisible ? '1' : '0');
  } catch (_) {}
}

function applyStHudVisibility(isVisible) {
  const wrapEl = document.getElementById("superTrendStatsHudWrap");
  const hudEl = document.getElementById("superTrendStatsHud");
  const showBtn = document.getElementById("btnShowStStatsHud");
  const hideBtn = document.getElementById("btnHideStStatsHud");
  if (!wrapEl || !hudEl) return;

  if (!hasActiveStHudData) {
    wrapEl.classList.add("hidden");
    hudEl.classList.add("hidden");
    if (showBtn) showBtn.classList.add("hidden");
    return;
  }

  wrapEl.classList.remove("hidden");
  if (isVisible) {
    hudEl.classList.remove("hidden");
    if (showBtn) {
      showBtn.classList.add("hidden");
      showBtn.setAttribute("aria-expanded", "true");
    }
    if (hideBtn) hideBtn.setAttribute("aria-expanded", "true");
  } else {
    hudEl.classList.add("hidden");
    if (showBtn) {
      showBtn.classList.remove("hidden");
      showBtn.setAttribute("aria-expanded", "false");
    }
    if (hideBtn) hideBtn.setAttribute("aria-expanded", "false");
  }
}

/**
 * Helper: Vẽ hình chữ nhật bo góc trên Canvas 2D
 */
function drawRoundedRect(ctx, x, y, width, height, radius) {
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + width - radius, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + radius);
  ctx.lineTo(x + width, y + height - radius);
  ctx.quadraticCurveTo(x + width, y + height, x + width - radius, y + height);
  ctx.lineTo(x + radius, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - radius);
  ctx.lineTo(x, y + radius);
  ctx.quadraticCurveTo(x, y, x + radius, y);
  ctx.closePath();
}

/**
 * SuperTrend Cloud Primitive (TradingView Lightweight Charts Series Primitive)
 * - Layer đáy (zOrder: 'bottom'): Vẽ "VÙNG XANH - VÙNG HỒNG" (Filled Cloud) với độ mờ tinh chỉnh (opacity 0.20)
 *   giúp thân nến xanh biển / đỏ hiển thị nổi bật, tương phản rõ nét.
 * - Layer đỉnh (zOrder: 'top'): Vẽ trực tiếp mũi tên đề xuất (Xanh lá / Đỏ) và nhãn MUA/BÁN
 *   bọc trong ô màu tương ứng với chữ trắng (#ffffff) chuẩn phong cách STB.
 */
class SuperTrendCloudPrimitive {
  constructor() {
    this._chart = null;
    this._series = null;
    this._requestUpdate = null;
    this._cloudData = [];
    this._signals = [];
  }

  attached({ chart, series, requestUpdate }) {
    this._chart = chart;
    this._series = series;
    this._requestUpdate = requestUpdate;
  }

  detached() {
    this._chart = null;
    this._series = null;
    this._requestUpdate = null;
  }

  setData(cloudData = [], signals = []) {
    this._cloudData = cloudData || [];
    this._signals = signals || [];
    if (this._requestUpdate) {
      this._requestUpdate();
    }
  }

  updateAllViews() {}

  paneViews() {
    return [
      {
        zOrder: () => 'bottom',
        renderer: () => ({
          draw: (target) => {
            const drawCloud = (ctx) => this._drawCloud(ctx);
            if (target && typeof target.useMediaCoordinateSpace === 'function') {
              target.useMediaCoordinateSpace(({ context: ctx }) => drawCloud(ctx));
            } else if (target && target.context) {
              drawCloud(target.context);
            }
          }
        })
      },
      {
        zOrder: () => 'top',
        renderer: () => ({
          draw: (target) => {
            const drawSignals = (ctx) => this._drawSignals(ctx);
            if (target && typeof target.useMediaCoordinateSpace === 'function') {
              target.useMediaCoordinateSpace(({ context: ctx }) => drawSignals(ctx));
            } else if (target && target.context) {
              drawSignals(target.context);
            }
          }
        })
      }
    ];
  }

  _drawCloud(ctx) {
    if (!this._chart || !this._series || !this._cloudData || this._cloudData.length === 0) return;

    const timeScale = this._chart.timeScale();
    const series = this._series;

    // Chuyển đổi dữ liệu chuỗi nến sang tọa độ pixel trên canvas
    const points = [];
    for (let i = 0; i < this._cloudData.length; i++) {
      const item = this._cloudData[i];
      const x = timeScale.timeToCoordinate(item.time);
      const yUpper = series.priceToCoordinate(item.upper);
      const yLower = series.priceToCoordinate(item.lower);
      if (x !== null && yUpper !== null && yLower !== null) {
        points.push({ x, yUpper, yLower, trend: item.trend });
      }
    }

    if (points.length < 2) return;

    // Nhóm thành các đoạn liên tục có cùng xu hướng (Vùng Xanh / Vùng Hồng)
    let currentSegment = [points[0]];
    for (let i = 1; i < points.length; i++) {
      const p = points[i];
      const prev = points[i - 1];

      if (p.trend === prev.trend) {
        currentSegment.push(p);
      } else {
        // Nối điểm giao thoa để dải mây đổi màu mượt mà không bị đứt đoạn
        currentSegment.push(p);
        this._renderSegment(ctx, currentSegment, prev.trend);
        currentSegment = [prev, p];
      }
    }
    if (currentSegment.length >= 2) {
      this._renderSegment(ctx, currentSegment, currentSegment[currentSegment.length - 1].trend);
    }
  }

  _renderSegment(ctx, seg, trend) {
    if (!seg || seg.length < 2) return;
    const isBull = trend === 1;

    ctx.save();

    // 1. Tô vùng mây (Cloud Polygon) - Giảm opacity xuống 0.20 để nến xanh biển / đỏ nổi bật
    ctx.beginPath();
    ctx.moveTo(seg[0].x, seg[0].yUpper);
    for (let i = 1; i < seg.length; i++) {
      ctx.lineTo(seg[i].x, seg[i].yUpper);
    }
    for (let i = seg.length - 1; i >= 0; i--) {
      ctx.lineTo(seg[i].x, seg[i].yLower);
    }
    ctx.closePath();

    // Vùng Xanh mướt dịu mắt hoặc Vùng Hồng êm ái
    ctx.fillStyle = isBull ? 'rgba(74, 222, 128, 0.20)' : 'rgba(244, 114, 182, 0.20)';
    ctx.fill();

    // 2. Viền ngoài trên & dưới mềm mại
    ctx.lineWidth = 1.2;
    ctx.strokeStyle = isBull ? 'rgba(34, 197, 94, 0.65)' : 'rgba(236, 72, 153, 0.65)';

    // Viền trên
    ctx.beginPath();
    ctx.moveTo(seg[0].x, seg[0].yUpper);
    for (let i = 1; i < seg.length; i++) {
      ctx.lineTo(seg[i].x, seg[i].yUpper);
    }
    ctx.stroke();

    // Viền dưới
    ctx.beginPath();
    ctx.moveTo(seg[0].x, seg[0].yLower);
    for (let i = 1; i < seg.length; i++) {
      ctx.lineTo(seg[i].x, seg[i].yLower);
    }
    ctx.stroke();

    ctx.restore();
  }

  _drawSignals(ctx) {
    if (!this._chart || !this._series || !this._signals || this._signals.length === 0) return;

    const timeScale = this._chart.timeScale();
    const series = this._series;

    // Nhận diện kích thước hiển thị Responsive cho Mobile / Tablet
    const containerEl = document.getElementById("chartContainer");
    const containerW = (containerEl && containerEl.clientWidth) || window.innerWidth || 800;
    const isMobile = containerW < 640;
    const isTablet = containerW >= 640 && containerW < 1024;

    ctx.save();
    const fontSize = isMobile ? 8.5 : (isTablet ? 9.5 : 10.5);
    ctx.font = `bold ${fontSize}px ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif`;
    const placedTopBoxes = [];

    for (let i = 0; i < this._signals.length; i++) {
      const s = this._signals[i];
      const x = timeScale.timeToCoordinate(s.time);
      if (x === null) continue;

      const isBuy = s.type === 'BUY';
      const isProbe = s.type === 'PROBE_REVERSAL';
      let labelText = s.text || (isBuy ? 'MUA' : (isProbe ? 'THĂM DÒ' : 'BÁN'));

      // Tối ưu độ dài nhãn trên Mobile / Tablet để tránh che lấp nến
      if (isMobile) {
        if (labelText.includes('TP1')) labelText = 'TP1';
        else if (labelText.includes('TP2')) labelText = 'TP2';
        else if (labelText.includes('Khóa') || labelText.includes('KHÓA')) labelText = 'KHÓA';
        else if (labelText.includes('Chờ') || labelText.includes('CHỜ')) labelText = 'CHỜ';
        else if (labelText.includes('Thăm') || labelText.includes('THĂM')) labelText = 'THĂM DÒ';
      }

      const textMetrics = ctx.measureText(labelText);
      const textW = textMetrics.width;

      const boxHeight = isMobile ? 15 : 18;
      const boxWidth = Math.max(textW + (isMobile ? 8 : 12), isMobile ? 32 : 44);
      const boxX = x - boxWidth / 2;

      if (isBuy || s.type === 'WAIT_SIDEWAY' || isProbe) {
        const isSideway = s.type === 'WAIT_SIDEWAY';
        const priceVal = s.low !== undefined ? s.low : s.price;
        const yBase = series.priceToCoordinate(priceVal);
        if (yBase === null) continue;

        const arrowTipY = yBase + (isMobile ? 3 : 4);
        const arrowBaseY = yBase + (isMobile ? 9 : 11);
        const boxY = yBase + (isMobile ? 11 : 13);

        // 1. Mũi tên tam giác
        ctx.beginPath();
        ctx.moveTo(x, arrowTipY);
        ctx.lineTo(x - (isMobile ? 4 : 5), arrowBaseY);
        ctx.lineTo(x + (isMobile ? 4 : 5), arrowBaseY);
        ctx.closePath();
        ctx.fillStyle = isProbe ? '#f59e0b' : (isSideway ? '#64748b' : '#16a34a');
        ctx.fill();
        ctx.strokeStyle = isProbe ? '#d97706' : (isSideway ? '#475569' : '#15803d');
        ctx.lineWidth = 1;
        ctx.stroke();

        // 2. Ô chữ nhật bo góc
        drawRoundedRect(ctx, boxX, boxY, boxWidth, boxHeight, 3);
        ctx.fillStyle = isProbe ? '#b45309' : (isSideway ? '#475569' : '#16a34a');
        ctx.shadowColor = 'rgba(0, 0, 0, 0.45)';
        ctx.shadowBlur = 4;
        ctx.shadowOffsetY = 1;
        ctx.fill();

        ctx.shadowColor = 'transparent';
        ctx.strokeStyle = isProbe ? '#f59e0b' : (isSideway ? '#94a3b8' : '#22c55e');
        ctx.lineWidth = 1;
        ctx.stroke();

        // 3. Text chữ màu trắng
        ctx.fillStyle = '#ffffff';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(labelText, x, boxY + boxHeight / 2);
      } else {
        // Tín hiệu trỏ trên đỉnh nến: CHỐT LỜI TP1 (Hổ phách) / CHỐT LỜI TP2 (Tím) / KHÓA LÃI (Cam) / HỒNG (Đỏ)
        const priceVal = s.high !== undefined ? s.high : s.price;
        const yBase = series.priceToCoordinate(priceVal);
        if (yBase === null) continue;

        let bgColor = '#dc2626';
        let borderColor = '#ef4444';
        let arrowColor = '#dc2626';
        let strokeArrow = '#b91c1c';

        if (s.type === 'TAKE_PROFIT_1' || s.type === 'TAKE_PROFIT') {
          // TP1: Màu Hổ Phách / Vàng Cam Chốt 50%
          bgColor = '#d97706';
          borderColor = '#f59e0b';
          arrowColor = '#d97706';
          strokeArrow = '#b45309';
        } else if (s.type === 'TAKE_PROFIT_2') {
          // TP2: Màu Tím Hoàng Gia (Purple / Violet) Chốt Toàn Bộ Đỉnh
          bgColor = '#7c3aed';
          borderColor = '#a78bfa';
          arrowColor = '#7c3aed';
          strokeArrow = '#6d28d9';
        } else if (s.type === 'LOCK_PROFIT') {
          // Khóa Lãi: Màu Cam Đậm
          bgColor = '#ea580c';
          borderColor = '#fb923c';
          arrowColor = '#ea580c';
          strokeArrow = '#c2410c';
        }

        const arrowTipY = yBase - (isMobile ? 3 : 4);
        const arrowBaseY = yBase - (isMobile ? 9 : 11);
        let boxY = yBase - (isMobile ? 11 : 13) - boxHeight;

        // Chống đè chữ: nếu tín hiệu trước đó quá sát về tọa độ X và Y, đẩy boxY lên thêm 1 tầng
        for (const prev of placedTopBoxes) {
          if (Math.abs(prev.x - x) < (boxWidth / 2 + prev.width / 2 + (isMobile ? 4 : 6))) {
            if (Math.abs(prev.y - boxY) < boxHeight + 3) {
              boxY = Math.min(boxY, prev.y - boxHeight - (isMobile ? 3 : 5));
            }
          }
        }
        placedTopBoxes.push({ x, y: boxY, width: boxWidth });

        // 1. Mũi tên tam giác
        ctx.beginPath();
        ctx.moveTo(x, arrowTipY);
        ctx.lineTo(x - (isMobile ? 4 : 5), arrowBaseY);
        ctx.lineTo(x + (isMobile ? 4 : 5), arrowBaseY);
        ctx.closePath();
        ctx.fillStyle = arrowColor;
        ctx.fill();
        ctx.strokeStyle = strokeArrow;
        ctx.lineWidth = 1;
        ctx.stroke();

        // 2. Ô chữ nhật bo góc
        drawRoundedRect(ctx, boxX, boxY, boxWidth, boxHeight, 3);
        ctx.fillStyle = bgColor;
        ctx.shadowColor = 'rgba(0, 0, 0, 0.45)';
        ctx.shadowBlur = 4;
        ctx.shadowOffsetY = 1;
        ctx.fill();

        ctx.shadowColor = 'transparent';
        ctx.strokeStyle = borderColor;
        ctx.lineWidth = 1;
        ctx.stroke();

        // 3. Text chữ màu trắng
        ctx.fillStyle = '#ffffff';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        ctx.fillText(labelText, x, boxY + boxHeight / 2);

        // 4. Nếu có mốc Kháng cự động khi gãy mây (như _ KC: 11.1 trong AmiBroker)
        if (s.kc) {
          ctx.font = isMobile ? 'bold 7.5px ui-sans-serif, system-ui, sans-serif' : 'bold 9px ui-sans-serif, system-ui, sans-serif';
          ctx.fillStyle = '#f87171';
          ctx.fillText(`_ KC: ${formatStockPrice(s.kc)}`, x, boxY - (isMobile ? 3 : 5));
          ctx.font = `bold ${fontSize}px ui-sans-serif, system-ui, sans-serif`;
        }
      }
    }

    ctx.restore();
  }
}

function safeSetText(id, text) {
  const el = document.getElementById(id);
  if (el) el.innerText = (text !== undefined && text !== null) ? text : "--";
}

export function clearChartPriceLines() {
  if (!candleSeries || activePriceLines.length === 0) return;
  for (const line of activePriceLines) {
    try {
      candleSeries.removePriceLine(line);
    } catch (e) {
      // Bỏ qua nếu dòng đã bị gỡ
    }
  }
  activePriceLines = [];
}

export function syncSummaryPriceCard(config = cachedPriceLinesConfig, currentPrice = null) {
  if (!config) return;
  const isMidTerm = cachedResolution === '1W' || cachedResolution === '1M';
  const isProhibited = !!config.isProhibited;

  if (!currentPrice && cachedCandles && cachedCandles.length > 0) {
    currentPrice = cachedCandles[cachedCandles.length - 1].close;
  }

  // 1. Target 1
  const targetLabelEl = document.getElementById("stbSummaryTargetLabel");
  const targetPctEl = document.getElementById("stbSummaryTargetPct");
  const targetEl = document.getElementById("stbSummaryTarget");
  if (targetLabelEl) {
    targetLabelEl.innerText = isProhibited 
      ? "KHÁNG CỰ (HẠ TỶ TRỌNG)" 
      : (isMidTerm ? "TARGET 1 (FA)" : "TARGET 1 (T+)");
  }
  const targetPrice = config.target;
  const targetPct = (targetPrice && currentPrice > 0)
    ? (((targetPrice - currentPrice) / currentPrice) * 100).toFixed(1)
    : null;
  const targetPctFormatted = targetPct ? `(${targetPct >= 0 ? '+' : ''}${targetPct}%)` : "";
  safeSetText("stbSummaryTarget", targetPrice ? formatStockPrice(targetPrice) : "--");
  safeSetText("stbSummaryTargetPct", targetPrice ? targetPctFormatted : "");
  if (targetEl) {
    if (isProhibited) {
      targetEl.className = "font-bold text-amber-400 text-xs";
      if (targetPctEl) targetPctEl.className = "text-[10px] font-bold font-mono text-amber-400";
      targetEl.title = targetPrice
        ? `Kháng cự hạ tỷ trọng: ${formatStockPrice(targetPrice)} ${targetPctFormatted}`
        : '';
    } else {
      targetEl.className = "font-bold text-sky-400 text-xs";
      if (targetPctEl) targetPctEl.className = "text-[10px] font-bold font-mono text-sky-400";
      targetEl.title = targetPrice
        ? `${isMidTerm ? 'Target 1 (Định giá hợp lý)' : 'Target 1 (T+ Chốt 50%)'}: ${formatStockPrice(targetPrice)} ${targetPctFormatted}`
        : '';
    }
  }

  // 2. Target 2
  const target2Price = config.target2;
  const t2Box = document.getElementById("stbSummaryTarget2Box");
  if (t2Box) {
    if (!isProhibited && target2Price && target2Price > 0) {
      t2Box.classList.remove("hidden");
      const target2Pct = (target2Price && currentPrice > 0)
        ? (((target2Price - currentPrice) / currentPrice) * 100).toFixed(1)
        : null;
      const target2PctFormatted = target2Pct ? `(${target2Pct >= 0 ? '+' : ''}${target2Pct}%)` : "";
      const t2LabelEl = document.getElementById("stbSummaryTarget2Label") || t2Box.querySelector("span:first-child");
      if (t2LabelEl) t2LabelEl.innerText = isMidTerm ? "TARGET 2 (ĐỈNH CK)" : "TARGET 2 (TREND)";
      safeSetText("stbSummaryTarget2", formatStockPrice(target2Price));
      safeSetText("stbSummaryTarget2Pct", target2PctFormatted);
      const t2El = document.getElementById("stbSummaryTarget2");
      if (t2El) {
        t2El.title = `${isMidTerm ? 'Target 2 (Định giá đỉnh chu kỳ)' : 'Target 2 (Trend Gồng lãi)'}: ${formatStockPrice(target2Price)} ${target2PctFormatted}`;
      }
    } else {
      t2Box.classList.add("hidden");
    }
  }

  // 3. Stop Loss / Trailing / Hòa vốn / Ngưỡng thoát vị thế / Chặn lãi (Amber)
  const slPrice = config.stopLoss;
  const isBreakEven = config.stopLossLabel && config.stopLossLabel.includes("Hòa vốn");
  const isTrailing = config.stopLossLabel && config.stopLossLabel.includes("Trailing");
  const isLockProfit = !!config.isLockProfit || (config.stopLossLabel && (config.stopLossLabel.includes("Chặn lãi") || config.stopLossLabel.includes("Chốt hết") || config.stopLossLabel.includes("Khóa lãi")));
  const slLabelEl = document.getElementById("stbSummaryStopLossLabel");
  const slPctEl = document.getElementById("stbSummaryStopLossPct");
  const slEl = document.getElementById("stbSummaryStopLoss");
  if (slLabelEl) {
    if (isProhibited) slLabelEl.innerText = "NGƯỠNG THOÁT VỊ THẾ";
    else if (isLockProfit) slLabelEl.innerText = "HỖ TRỢ CHẶN LÃI (SL)";
    else if (isMidTerm) slLabelEl.innerText = "QTRR TUẦN (SL)";
    else if (isBreakEven) slLabelEl.innerText = "HÒA VỐN (BE)";
    else if (isTrailing) slLabelEl.innerText = "TRAILING SL";
    else slLabelEl.innerText = "CẮT LỖ (SL)";
  }

  const slPct = (slPrice && currentPrice > 0)
    ? (((currentPrice - slPrice) / currentPrice) * 100).toFixed(1)
    : null;
  const slPctFormatted = slPct ? `(-${slPct}%)` : "";
  safeSetText("stbSummaryStopLoss", slPrice ? formatStockPrice(slPrice) : "--");
  safeSetText("stbSummaryStopLossPct", slPrice ? slPctFormatted : "");
  if (slEl) {
    if (isProhibited) {
      slEl.className = "font-bold text-rose-400 text-xs";
      if (slPctEl) slPctEl.className = "text-[10px] font-bold font-mono text-rose-400";
    } else if (isLockProfit) {
      slEl.className = "font-bold text-amber-400 text-xs";
      if (slPctEl) slPctEl.className = "text-[10px] font-bold font-mono text-amber-400";
    } else {
      slEl.className = "font-bold text-rose-400 text-xs";
      if (slPctEl) slPctEl.className = "text-[10px] font-bold font-mono text-rose-400";
    }
    slEl.title = slPrice
      ? `${isProhibited ? 'Ngưỡng thoát vị thế bảo toàn vốn' : (isLockProfit ? 'Hỗ trợ Chặn Lãi / Chốt lời toàn bộ bảo toàn đệm lãi' : (isMidTerm ? 'Ngưỡng QTRR Tuần' : (isBreakEven ? 'Chặn hòa vốn' : (isTrailing ? 'Trailing Stop' : 'Giá cắt lỗ'))))}: ${formatStockPrice(slPrice)} ${slPctFormatted}`
      : '';
  }

  // 4. Mốc XX Đảo Chiều (Lật Xanh) / Mốc Invalid (Bảo vệ Mây)
  const revBox = document.getElementById("stbSummaryReversalBox");
  if (revBox) {
    const revPrice = config.reversalTrigger;
    if (revPrice && revPrice > 0) {
      revBox.classList.remove("hidden");
      const revLabelEl = document.getElementById("stbSummaryReversalLabel");
      const revEl = document.getElementById("stbSummaryReversal");
      const revPctEl = document.getElementById("stbSummaryReversalPct");

      if (revLabelEl) {
        revLabelEl.innerText = config.reversalTriggerLabel || "MỐC XX (LẬT XANH)";
      }
      safeSetText("stbSummaryReversal", formatStockPrice(revPrice));
      if (currentPrice > 0) {
        const diffPct = (((revPrice - currentPrice) / currentPrice) * 100).toFixed(1);
        safeSetText("stbSummaryReversalPct", `(${diffPct >= 0 ? '+' : ''}${diffPct}%)`);
      }
      if (revEl) {
        revEl.className = (config.reversalTriggerLabel && config.reversalTriggerLabel.includes("INVALID"))
          ? "font-bold text-sky-400 text-xs"
          : "font-bold text-amber-400 text-xs";
      }
      if (revPctEl) {
        revPctEl.className = (config.reversalTriggerLabel && config.reversalTriggerLabel.includes("INVALID"))
          ? "text-[10px] font-bold font-mono text-sky-400"
          : "text-[10px] font-bold font-mono text-amber-400";
      }
    } else {
      revBox.classList.add("hidden");
    }
  }
}

export function setChartPriceLines(config = {}) {
  cachedPriceLinesConfig = config;
  syncSummaryPriceCard(config);
  if (!chart || !candleSeries) return;
  clearChartPriceLines();

  const container = document.getElementById("chartContainer");
  const chartWidth = (container && container.clientWidth) || window.innerWidth || 800;
  const isMobile = chartWidth < 640;
  const isTablet = chartWidth >= 640 && chartWidth < 1024;

  const LineStyle = (window.LightweightCharts && window.LightweightCharts.LineStyle) || {
    Solid: 0,
    Dotted: 1,
    Dashed: 2,
    LargeDashed: 3,
    SparseDotted: 4
  };

  const isExit = !!config.isProhibited;
  const curP = (cachedCandles && cachedCandles.length > 0)
    ? cachedCandles[cachedCandles.length - 1].close
    : 0;

  // 1. Đường Target 1 (T+ / Chốt lời 50%) - Xanh dương nhạt / Sky HOẶC Kháng cự hạ tỷ trọng (Amber)
  if (config.target && config.target > 0) {
    try {
      const lineColor = isExit ? '#f59e0b' : '#38bdf8';
      const pct = curP > 0 ? (((config.target - curP) / curP) * 100).toFixed(1) : null;
      const pctStr = pct !== null ? ` (${pct >= 0 ? '+' : ''}${pct}%)` : '';

      let title = '';
      if (isMobile) {
        title = isExit ? `Cản${pctStr}` : `T1${pctStr}`;
      } else if (isTablet) {
        title = isExit ? `Kháng cự${pctStr}` : `Target 1${pctStr}`;
      } else {
        title = config.targetLabel || (isExit ? 'Kháng cự hạ tỷ trọng' : 'Target 1 (T+)');
        if (!title.includes('%')) title += pctStr;
      }

      const line = candleSeries.createPriceLine({
        price: config.target,
        color: lineColor,
        lineWidth: isMobile ? 1 : 1.5,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: title,
      });
      activePriceLines.push(line);
    } catch (err) {
      console.warn("Lỗi tạo đường Target 1:", err);
    }
  }

  // 1B. Đường Target 2 (Mục tiêu Xu hướng / Trend) - Tím / Purple / Indigo (Ẩn khi ở chế độ Cấm mua / Thoát vị thế)
  if (!isExit && config.target2 && config.target2 > 0) {
    try {
      const pct2 = curP > 0 ? (((config.target2 - curP) / curP) * 100).toFixed(1) : null;
      const pct2Str = pct2 !== null ? ` (${pct2 >= 0 ? '+' : ''}${pct2}%)` : '';

      let title2 = '';
      if (isMobile) {
        title2 = `T2${pct2Str}`;
      } else if (isTablet) {
        title2 = `Target 2${pct2Str}`;
      } else {
        title2 = config.target2Label || 'Target 2 (Trend)';
        if (!title2.includes('%')) title2 += pct2Str;
      }

      const line = candleSeries.createPriceLine({
        price: config.target2,
        color: '#a855f7',
        lineWidth: isMobile ? 1 : 1.5,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: title2,
      });
      activePriceLines.push(line);
    } catch (err) {
      console.warn("Lỗi tạo đường Target 2:", err);
    }
  }

  // 2. Đường Vùng Mua (Entry / Hỗ trợ) - Xanh lá / Emerald HOẶC Slate Grey nếu isProhibited (Cấm bắt đáy)
  if (config.buyZone && config.buyZone > 0) {
    try {
      const lineColor = isExit ? '#64748b' : '#10b981';
      const lineStyle = isExit ? LineStyle.SparseDotted : LineStyle.Dashed;

      let buyTitle = '';
      if (isMobile) {
        buyTitle = isExit ? 'S1 (Tránh)' : 'Mua';
      } else if (isTablet) {
        buyTitle = isExit ? 'Hỗ trợ S1' : 'Vùng mua';
      } else {
        buyTitle = config.buyZoneLabel || (isExit ? 'Hỗ trợ S1 (Cấm bắt đáy)' : 'Vùng mua');
      }

      const line = candleSeries.createPriceLine({
        price: config.buyZone,
        color: lineColor,
        lineWidth: isMobile ? 1 : 1.5,
        lineStyle: lineStyle,
        axisLabelVisible: true,
        title: buyTitle,
      });
      activePriceLines.push(line);
    } catch (err) {
      console.warn("Lỗi tạo đường Vùng mua:", err);
    }
  }

  // 3. Đường Cắt Lỗ (Stop Loss) / Chặn Lãi (Amber)
  if (config.stopLoss && config.stopLoss > 0) {
    try {
      const isLockProfit = !!config.isLockProfit || (config.stopLossLabel && (config.stopLossLabel.includes("Chặn lãi") || config.stopLossLabel.includes("Chốt hết") || config.stopLossLabel.includes("Khóa lãi")));
      const lineColor = isExit ? '#f43f5e' : (isLockProfit ? '#f59e0b' : '#f43f5e');
      const pctSL = curP > 0 ? (((config.stopLoss - curP) / curP) * 100).toFixed(1) : null;
      const pctSLStr = pctSL !== null ? ` (${pctSL >= 0 ? '+' : ''}${pctSL}%)` : '';

      let titleSL = '';
      if (isMobile) {
        titleSL = isExit ? `Thoát${pctSLStr}` : (isLockProfit ? `Khóa lãi${pctSLStr}` : `SL${pctSLStr}`);
      } else if (isTablet) {
        titleSL = isExit ? `Thoát vị thế${pctSLStr}` : (isLockProfit ? `Chặn Lãi${pctSLStr}` : `Cắt lỗ${pctSLStr}`);
      } else {
        titleSL = config.stopLossLabel || (isExit ? 'Ngưỡng thoát vị thế' : (isLockProfit ? 'Hỗ trợ Chặn Lãi' : 'Cắt lỗ'));
        if (!titleSL.includes('%')) titleSL += pctSLStr;
      }

      const line = candleSeries.createPriceLine({
        price: config.stopLoss,
        color: lineColor,
        lineWidth: isMobile ? 1 : ((isExit || isLockProfit) ? 2 : 1.5),
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: titleSL,
      });
      activePriceLines.push(line);
    } catch (err) {
      console.warn("Lỗi tạo đường Cắt lỗ:", err);
    }
  }

  // 4. Đường Mốc XX (Đảo chiều) / Invalid - Nét chấm màu hổ phách (Amber) hoặc xanh ngọc
  if (config.reversalTrigger && config.reversalTrigger > 0) {
    try {
      const isInvalid = config.reversalTriggerLabel && config.reversalTriggerLabel.includes("INVALID");
      const lineColor = isInvalid ? '#0ea5e9' : '#f59e0b';
      const pctRev = curP > 0 ? (((config.reversalTrigger - curP) / curP) * 100).toFixed(1) : null;
      const pctRevStr = pctRev !== null ? ` (${pctRev >= 0 ? '+' : ''}${pctRev}%)` : '';

      let titleRev = '';
      if (isMobile) {
        titleRev = isInvalid ? `Mốc Inv${pctRevStr}` : `Mốc XX${pctRevStr}`;
      } else if (isTablet) {
        titleRev = isInvalid ? `Mốc Invalid${pctRevStr}` : `Mốc XX${pctRevStr}`;
      } else {
        titleRev = config.reversalTriggerLabel || (isInvalid ? 'Mốc Invalid (Thủng mây)' : 'Mốc XX (Lật Xanh)');
        if (!titleRev.includes('%')) titleRev += pctRevStr;
      }

      const line = candleSeries.createPriceLine({
        price: config.reversalTrigger,
        color: lineColor,
        lineWidth: 1,
        lineStyle: LineStyle.Dotted,
        axisLabelVisible: true,
        title: titleRev,
      });
      activePriceLines.push(line);
    } catch (err) {
      console.warn("Lỗi tạo đường Mốc XX:", err);
    }
  }
}

export function initChart() {
  const container = document.getElementById("chartContainer");
  if (!container || !window.LightweightCharts) return;

  // Dọn dẹp price lines & observer cũ nếu đã từng khởi tạo
  clearChartPriceLines();
  if (chartResizeObserver) {
    chartResizeObserver.disconnect();
    chartResizeObserver = null;
  }

  container.innerHTML = "";

  const initialWidth = container.clientWidth || 800;
  const initialHeight = (container.clientHeight && container.clientHeight > 200) ? container.clientHeight : 520;
  const isMobile = initialWidth < 640;
  const isTablet = initialWidth >= 640 && initialWidth < 1024;
  const responsiveFontSize = isMobile ? 9 : (isTablet ? 10 : 11);

  chart = window.LightweightCharts.createChart(container, {
    width: initialWidth,
    height: initialHeight,
    localization: {
      locale: 'vi-VN',
      priceFormatter: formatStockPrice,
    },
    layout: {
      background: { color: '#090d16' },
      textColor: '#94a3b8',
      fontSize: responsiveFontSize,
      fontFamily: 'ui-sans-serif, system-ui, sans-serif'
    },
    grid: {
      vertLines: { color: '#1e293b' },
      horzLines: { color: '#1e293b' }
    },
    crosshair: {
      mode: window.LightweightCharts.CrosshairMode.Normal,
      vertLine: { color: '#475569', width: 1, style: 2 },
      horzLine: { color: '#475569', width: 1, style: 2 }
    },
    rightPriceScale: {
      borderColor: '#334155',
      scaleMargins: { top: 0.08, bottom: 0.22 },
      entireTextOnly: true,
      autoScale: true,
    },
    timeScale: {
      borderColor: '#334155',
      timeVisible: true,
      secondsVisible: false
    }
  });

  // Series 1: Candlestick (Nến) - Thân nến Xanh biển (Up) / Đỏ (Down)
  candleSeries = chart.addCandlestickSeries({
    upColor: '#2563eb',
    downColor: '#ef4444',
    borderUpColor: '#2563eb',
    borderDownColor: '#ef4444',
    wickUpColor: '#3b82f6',
    wickDownColor: '#ef4444',
    priceFormat: {
      type: 'custom',
      formatter: formatStockPrice,
      minMove: 10,
    }
  });

  // Series Primitive: VÙNG MÂY XANH - VÙNG MÂY HỒNG (STB Style)
  superTrendCloudPrimitive = new SuperTrendCloudPrimitive();
  candleSeries.attachPrimitive(superTrendCloudPrimitive);

  // Series 2: Volume Histogram (Cột khối lượng phía dưới)
  volumeSeries = chart.addHistogramSeries({
    color: '#3b82f6',
    priceFormat: { type: 'volume' },
    priceScaleId: '',
    lastValueVisible: false,
    priceLineVisible: false,
  });

  chart.priceScale('').applyOptions({
    scaleMargins: {
      top: 0.84,
      bottom: 0.0,
    },
  });

  // Series 3 & 4: Đường MA20 & MA50 (Ẩn đi khi bật SuperTrend để tránh rối mắt)
  ma20Series = chart.addLineSeries({
    color: '#3b82f6',
    lineWidth: 1.5,
    title: 'MA20',
    priceFormat: {
      type: 'custom',
      formatter: formatStockPrice,
    }
  });

  ma50Series = chart.addLineSeries({
    color: '#f59e0b',
    lineWidth: 1.5,
    title: 'MA50',
    priceFormat: {
      type: 'custom',
      formatter: formatStockPrice,
    }
  });

  // Sự kiện di chuột cập nhật Legend
  chart.subscribeCrosshairMove(param => {
    if (!param.time || !param.seriesData.get(candleSeries)) {
      return;
    }
    const cData = param.seriesData.get(candleSeries);
    const vData = param.seriesData.get(volumeSeries);
    if (cData) {
      safeSetText("legOpen", formatStockPrice(cData.open));
      safeSetText("legHigh", formatStockPrice(cData.high));
      safeSetText("legLow", formatStockPrice(cData.low));
      safeSetText("legClose", formatStockPrice(cData.close));
    }
    if (vData) {
      safeSetText("legVol", formatCompactNumber(vData.value));
    }
  });

  // Tự động co giãn bằng ResizeObserver (được gỡ trước khi tạo mới tránh leak)
  if (window.ResizeObserver) {
    chartResizeObserver = new ResizeObserver(entries => {
      if (!entries || entries.length === 0 || !chart) return;
      const entry = entries[0];
      const width = entry.contentRect.width;
      const height = entry.contentRect.height;
      if (width > 0 && height > 0) {
        const isMob = width < 640;
        const isTab = width >= 640 && width < 1024;
        const newFontSize = isMob ? 9 : (isTab ? 10 : 11);
        chart.applyOptions({
          width,
          height,
          layout: { fontSize: newFontSize }
        });
        if (cachedPriceLinesConfig) {
          setChartPriceLines(cachedPriceLinesConfig);
        }
      }
    });
    chartResizeObserver.observe(container);
  }

  // Lắng nghe window resize duy nhất 1 lần cho toàn vòng đời trang
  if (!isResizeListenerAttached) {
    window.addEventListener('resize', () => {
      const c = document.getElementById("chartContainer");
      if (chart && c) {
        const w = c.clientWidth;
        const isMob = w < 640;
        const isTab = w >= 640 && w < 1024;
        const newFontSize = isMob ? 9 : (isTab ? 10 : 11);
        chart.applyOptions({
          width: w,
          height: c.clientHeight || 520,
          layout: { fontSize: newFontSize },
        });
        if (cachedPriceLinesConfig) {
          setChartPriceLines(cachedPriceLinesConfig);
        }
        const nowMob = isMobileHudViewport();
        if (lastHudViewportIsMobile !== nowMob) {
          lastHudViewportIsMobile = nowMob;
          if (hasActiveStHudData) {
            applyStHudVisibility(getStHudVisibilityPreference());
          }
        }
      }
    });
    isResizeListenerAttached = true;
  }

  // SuperTrend Ribbon Toggle Event Listener
  const toggleBtn = document.getElementById("btnToggleSuperTrend");
  if (toggleBtn && !isSuperTrendToggleAttached) {
    toggleBtn.addEventListener("click", () => {
      toggleSuperTrend();
    });
    isSuperTrendToggleAttached = true;
  }

  // SuperTrend Stats HUD Trade List Toggle
  const hudToggleBtn = document.getElementById("btnToggleStTradeLog");
  if (hudToggleBtn && !isStHudToggleAttached) {
    hudToggleBtn.addEventListener("click", () => {
      const panel = document.getElementById("stHudTradeListPanel");
      const chevron = document.getElementById("stHudChevron");
      if (!panel) return;
      const isHidden = panel.classList.contains("hidden");
      panel.classList.toggle("hidden", !isHidden);
      if (chevron) {
        chevron.style.transform = isHidden ? "rotate(180deg)" : "rotate(0deg)";
      }
    });
    isStHudToggleAttached = true;
  }

  // SuperTrend Stats HUD Show/Hide Toggle (chống che biểu đồ trên màn hình nhỏ)
  const showHudBtn = document.getElementById("btnShowStStatsHud");
  const hideHudBtn = document.getElementById("btnHideStStatsHud");
  if ((showHudBtn || hideHudBtn) && !isStHudVisibilityAttached) {
    if (showHudBtn) {
      showHudBtn.addEventListener("click", () => {
        setStHudVisibilityPreference(true);
        applyStHudVisibility(true);
      });
    }
    if (hideHudBtn) {
      hideHudBtn.addEventListener("click", () => {
        setStHudVisibilityPreference(false);
        applyStHudVisibility(false);
      });
    }
    lastHudViewportIsMobile = isMobileHudViewport();
    isStHudVisibilityAttached = true;
  }
}

/**
 * Tính toán mảng ADX(14) theo chuẩn Wilder's Smoothing cho toàn bộ chuỗi nến.
 * Đo cường độ xu hướng để loại bỏ tín hiệu giả (whipsaw) khi thị trường đi ngang (ADX < 20).
 */
export function calculateADXSeries(candles, period = 14) {
  const n = candles ? candles.length : 0;
  const adxArr = new Array(n).fill(20.0);
  if (n < period * 2) return adxArr;

  const tr = new Array(n);
  const plusDM = new Array(n);
  const minusDM = new Array(n);

  for (let i = 1; i < n; i++) {
    const c = candles[i];
    const prev = candles[i - 1];
    tr[i] = Math.max(c.high - c.low, Math.abs(c.high - prev.close), Math.abs(c.low - prev.close));
    const upMove = c.high - prev.high;
    const downMove = prev.low - c.low;
    plusDM[i] = (upMove > downMove && upMove > 0) ? upMove : 0;
    minusDM[i] = (downMove > upMove && downMove > 0) ? downMove : 0;
  }

  let smoothTR = 0;
  let smoothPlusDM = 0;
  let smoothMinusDM = 0;
  for (let i = 1; i <= period; i++) {
    smoothTR += tr[i];
    smoothPlusDM += plusDM[i];
    smoothMinusDM += minusDM[i];
  }

  const dxList = [];
  const dxIndices = [];

  for (let i = period + 1; i < n; i++) {
    smoothTR = smoothTR - (smoothTR / period) + tr[i];
    smoothPlusDM = smoothPlusDM - (smoothPlusDM / period) + plusDM[i];
    smoothMinusDM = smoothMinusDM - (smoothMinusDM / period) + minusDM[i];

    const plusDI = smoothTR > 0 ? (smoothPlusDM / smoothTR) * 100 : 0;
    const minusDI = smoothTR > 0 ? (smoothMinusDM / smoothTR) * 100 : 0;
    const diSum = plusDI + minusDI;
    const dx = diSum > 0 ? (Math.abs(plusDI - minusDI) / diSum) * 100 : 0;

    dxList.push(dx);
    dxIndices.push(i);
  }

  if (dxList.length < period) {
    const avg = dxList.reduce((a, b) => a + b, 0) / (dxList.length || 1);
    for (let k = 0; k < n; k++) adxArr[k] = avg;
    return adxArr;
  }

  let adxVal = 0;
  for (let i = 0; i < period; i++) {
    adxVal += dxList[i];
  }
  adxVal /= period;
  adxArr[dxIndices[period - 1]] = adxVal;

  for (let i = period; i < dxList.length; i++) {
    adxVal = (adxVal * (period - 1) + dxList[i]) / period;
    adxArr[dxIndices[i]] = adxVal;
  }

  const firstValid = dxIndices[period - 1];
  for (let i = 0; i < firstValid; i++) {
    adxArr[i] = adxArr[firstValid];
  }

  return adxArr;
}

/**
 * SuperTrend Ribbon Cloud (Chuẩn đồ thị AmiBroker STB "Xanh Vào - Hồng Ra")
 * - Vùng Xanh: Khi sóng tăng, phủ dải mây màu xanh ngọc bọc ngoài nến
 * - Vùng Hồng: Khi sóng giảm, phủ dải mây màu hồng bọc ngoài nến
 * - Nến giữ màu tự nhiên (Xanh tăng / Đỏ giảm)
 * - Mũi tên & Huy hiệu: MUA: [Giá] / BÁN: [Giá]
 * - Tích hợp bộ lọc ADX(14) để tránh bẫy Sideway biên hẹp (hiển thị CHỜ TREND khi ADX < 20)
 */
export function calculateSuperTrend(candles, period = TPLUS_SUPERTREND_PERIOD, multiplier = TPLUS_SUPERTREND_MULTIPLIER, resolution = '1D') {
  if (!candles || candles.length === 0) {
    return { standardCandles: [], cloudData: [], signals: [], markers: [], currentSignal: null, volColors: [], summary: null, tradeStats: null };
  }

  const n = candles.length;
  const adxSeries = calculateADXSeries(candles, ADX_PERIOD);
  const tr = new Array(n);
  const atr = new Array(n);
  const emaClose = new Array(n);
  const upperBand = new Array(n);
  const lowerBand = new Array(n);
  const finalUpper = new Array(n);
  const finalLower = new Array(n);
  const trend = new Array(n); // 1: XANH (BULL), -1: HỒNG (BEAR)
  const markers = [];
  const signals = [];
  const standardCandles = [];
  const cloudData = [];
  const volColors = [];

  // 1. Tính True Range (TR), EMA Close, EMA 9 & MA20
  const kClose = 2 / (period + 1);
  const kEma9 = 2 / (9 + 1);
  const ema9Arr = new Array(n);
  const ma20Arr = new Array(n);
  let sumTR = 0;

  for (let i = 0; i < n; i++) {
    const c = candles[i];
    if (i === 0) {
      tr[i] = c.high - c.low;
      emaClose[i] = c.close;
      ema9Arr[i] = c.close;
    } else {
      const prevC = candles[i - 1].close;
      tr[i] = Math.max(c.high - c.low, Math.abs(c.high - prevC), Math.abs(c.low - prevC));
      emaClose[i] = c.close * kClose + emaClose[i - 1] * (1 - kClose);
      ema9Arr[i] = c.close * kEma9 + ema9Arr[i - 1] * (1 - kEma9);
    }

    if (i < period) {
      sumTR += tr[i];
      atr[i] = sumTR / (i + 1);
    } else {
      atr[i] = (atr[i - 1] * (period - 1) + tr[i]) / period;
    }

    let sum20 = 0;
    let count20 = 0;
    for (let j = Math.max(0, i - 19); j <= i; j++) {
      sum20 += candles[j].close;
      count20++;
    }
    ma20Arr[i] = sum20 / count20;
  }

  // 2. Tính Bands & Nhận diện điểm đảo chiều lật dải (Flip), Chốt lời Đa tầng (TP1/TP2) & Chặn lãi (Ratchet Trailing Stop)
  let lastFlipIdx = 0;
  let lastFlipPrice = candles[0].close;
  let lastFlipDate = candles[0].time;

  let lastBuyPrice = 0;
  let lastBuyIdx = -1;
  let tpStage = 0; // 0: Đang gồng TP1, 1: Đã chốt 50% TP1, 2: Đã chốt hết TP2 / Khóa lãi
  let runningTrailingStop = 0;
  let hasLockedProfitExit = false;
  let cycleProfitPct = 0;

  // Thống kê vòng đời cả 2 chiều: Dải XANH (Mua -> Thoát) & Dải HỒNG (Bán/Tránh lỗ -> Lật Xanh lại)
  const VN_ROUNDTRIP_FEE_PCT = 0.4;
  const trades = [];
  let activeTrade = null;      // Lệnh XANH đang mở
  let activePinkWave = null;   // Lệnh HỒNG đang mở (đo hiệu quả né lỗ vs bán hớ)
  let skippedSidewayCount = 0;
  let probeCount = 0;
  let belowLowerStreak = 0;

  const finalizeActiveTrade = (exitIdx, exitDate, exitPrice, exitReason) => {
    if (!activeTrade || !activeTrade.entryPrice || activeTrade.entryPrice <= 0) {
      activeTrade = null;
      return;
    }
    const restPct = ((exitPrice - activeTrade.entryPrice) / activeTrade.entryPrice) * 100;
    const grossPct = activeTrade.tp1Hit
      ? (0.5 * activeTrade.tp1Pct + 0.5 * restPct)
      : restPct;
    const netPct = grossPct - VN_ROUNDTRIP_FEE_PCT;
    trades.push({
      side: 'GREEN',
      entryDate: activeTrade.entryDate,
      entryPrice: activeTrade.entryPrice,
      exitDate,
      exitPrice,
      exitReason,
      tp1Hit: activeTrade.tp1Hit,
      netPct,
      isWin: netPct > 0,
      holdingBars: Math.max(1, exitIdx - activeTrade.entryIdx)
    });
    activeTrade = null;
  };

  const finalizeActivePink = (exitIdx, exitDate, nextBuyPrice) => {
    if (!activePinkWave || !activePinkWave.entryPrice || activePinkWave.entryPrice <= 0) {
      activePinkWave = null;
      return;
    }
    // Tránh lỗ (%) = (Giá báo HỒNG - Giá lật XANH lại) / Giá báo HỒNG
    // Dương (> 0%): Bán chuẩn, tránh được nhịp giảm / mua lại thấp hơn -> ĐÚNG
    // Âm (<= 0%): Bán hớ / rũ đáy, phải mua đuổi giá cao hơn -> SAI
    const avoidedPct = ((activePinkWave.entryPrice - nextBuyPrice) / activePinkWave.entryPrice) * 100;
    const maxDropPct = activePinkWave.minLow > 0
      ? ((activePinkWave.entryPrice - activePinkWave.minLow) / activePinkWave.entryPrice) * 100
      : 0;
    trades.push({
      side: 'PINK',
      entryDate: activePinkWave.entryDate,
      entryPrice: activePinkWave.entryPrice,
      exitDate,
      exitPrice: nextBuyPrice,
      exitReason: avoidedPct > 0 ? 'TRÁNH LỖ' : 'BÁN HỚ',
      maxDropPct,
      netPct: avoidedPct,
      isWin: avoidedPct > 0,
      holdingBars: Math.max(1, exitIdx - activePinkWave.entryIdx)
    });
    activePinkWave = null;
  };

  for (let i = 0; i < n; i++) {
    const c = candles[i];
    const hl2 = (c.high + c.low) / 2;
    upperBand[i] = hl2 + multiplier * atr[i];
    lowerBand[i] = hl2 - multiplier * atr[i];

    if (i === 0) {
      finalUpper[i] = upperBand[i];
      finalLower[i] = lowerBand[i];
      trend[i] = c.close >= c.open ? 1 : -1;
      lastFlipPrice = c.close;
      lastFlipDate = c.time;
      belowLowerStreak = 0;
      if (trend[i] === 1) {
        lastBuyPrice = c.close;
        lastBuyIdx = 0;
      }
    } else {
      if (trend[i - 1] === 1) {
        finalUpper[i] = upperBand[i];
        finalLower[i] = lowerBand[i] > finalLower[i - 1] ? lowerBand[i] : finalLower[i - 1];
        if (c.close < finalLower[i]) {
          belowLowerStreak++;
          // Bộ lọc chống rũ hàng 1 phiên (Anti-Shakeout T+):
          // Chỉ lật HỒNG khi đóng cửa dưới dải hỗ trợ 2 phiên liên tiếp HOẶC nến đỏ thủng sâu dứt khoát > 1.2 ATR
          const isDecisiveBreakdown = (c.close < c.open) && (c.close < (finalLower[i] - 1.2 * atr[i]));
          if (belowLowerStreak >= 2 || isDecisiveBreakdown) {
            trend[i] = -1;
            belowLowerStreak = 0;
          } else {
            trend[i] = 1;
          }
        } else {
          belowLowerStreak = 0;
          trend[i] = 1;
        }
      } else {
        belowLowerStreak = 0;
        finalUpper[i] = upperBand[i] < finalUpper[i - 1] ? upperBand[i] : finalUpper[i - 1];
        finalLower[i] = lowerBand[i];
        const isConfirmed = ma20Arr[i] > 0 ? (c.close >= ma20Arr[i]) : true;
        trend[i] = (c.close > finalUpper[i] && isConfirmed) ? 1 : -1;
      }

      // Cập nhật đáy thấp nhất trong dải HỒNG đang theo dõi
      if (activePinkWave && trend[i] === -1) {
        activePinkWave.minLow = Math.min(activePinkWave.minLow, c.low);
      }

      if (trend[i] !== trend[i - 1]) {
        lastFlipIdx = i;
        lastFlipDate = c.time;

        if (trend[i] === 1) {
          // Đóng chu kỳ HỒNG trước đó (nếu có) để chấm Đúng/Sai cho lệnh HỒNG
          if (activePinkWave) {
            finalizeActivePink(i, c.time, c.close);
          }

          // Lật XANH (BULLISH): Đã vượt cản mây VÀ được xác nhận đóng cửa trên MA20
          const triggerPrice = (finalUpper[i - 1] > 0 && finalUpper[i - 1] <= c.high) ? finalUpper[i - 1] : c.close;
          lastFlipPrice = triggerPrice;
          lastBuyPrice = triggerPrice;
          lastBuyIdx = i;
          tpStage = 0;
          hasLockedProfitExit = false;
          runningTrailingStop = finalLower[i];

          // Bộ lọc ADX để tránh bẫy thị trường đi ngang (Sideway Trap):
          const isSideway = adxSeries[i] < ADX_SIDEWAY_THRESHOLD;
          if (isSideway) {
            skippedSidewayCount++;
            activeTrade = null;
            signals.push({
              time: c.time,
              type: 'WAIT_SIDEWAY',
              price: triggerPrice,
              high: c.high,
              low: c.low,
              text: 'CHỜ TREND: ' + formatStockPrice(triggerPrice)
            });
            markers.push({
              time: c.time,
              position: 'belowBar',
              color: '#64748b',
              shape: 'arrowUp',
              text: 'CHỜ TREND: ' + formatStockPrice(triggerPrice),
              size: 2
            });
          } else {
            activeTrade = {
              entryDate: c.time,
              entryIdx: i,
              entryPrice: c.close,
              triggerPrice,
              tp1Hit: false,
              tp1Price: 0,
              tp1Pct: 0
            };
            const buyLabel = 'XANH: ' + formatStockPrice(triggerPrice);
            signals.push({
              time: c.time,
              type: 'BUY',
              price: triggerPrice,
              high: c.high,
              low: c.low,
              text: buyLabel
            });
            markers.push({
              time: c.time,
              position: 'belowBar',
              color: '#16a34a',
              shape: 'arrowUp',
              text: buyLabel,
              size: 2
            });
          }
        } else {
          // Lật HỒNG (BEARISH): Kích hoạt mốc hỗ trợ dưới vừa bị xuyên thủng
          const brokenSupport = (finalLower[i - 1] > 0 && finalLower[i - 1] >= c.low) ? finalLower[i - 1] : c.close;
          lastFlipPrice = brokenSupport;
          cycleProfitPct = lastBuyPrice > 0 ? ((brokenSupport - lastBuyPrice) / lastBuyPrice) * 100 : 0;
          const isProfitableExit = tpStage >= 1 || (lastBuyPrice > 0 && brokenSupport >= lastBuyPrice);
          const wasSidewayBuy = lastBuyIdx >= 0 && adxSeries[lastBuyIdx] < ADX_SIDEWAY_THRESHOLD;

          if (activeTrade) {
            finalizeActiveTrade(i, c.time, c.close, activeTrade.tp1Hit ? 'TP1 + HỒNG' : 'HỒNG');
          }

          // Mở theo dõi chu kỳ HỒNG để đánh giá xem báo bán có giúp tránh lỗ hay bị bán hớ
          activePinkWave = {
            entryDate: c.time,
            entryIdx: i,
            entryPrice: c.close,
            triggerPrice: brokenSupport,
            minLow: c.low
          };

          const kcPrice = Math.round(finalUpper[i]);
          const exitText = 'HỒNG: ' + formatStockPrice(brokenSupport);

          signals.push({
            time: c.time,
            type: isProfitableExit ? 'SELL_EXIT' : 'SELL',
            price: brokenSupport,
            high: c.high,
            low: c.low,
            text: exitText,
            kc: kcPrice
          });
          markers.push({
            time: c.time,
            position: 'aboveBar',
            color: '#dc2626',
            shape: 'arrowDown',
            text: exitText,
            size: 2
          });
          lastBuyPrice = 0;
        }
      } else if (trend[i] === -1 && c.close > finalUpper[i] && candles[i - 1].close <= finalUpper[i - 1]) {
        // Vượt mốc cản trên (Mốc XX) nhưng dưới MA20: Bẫy hồi kỹ thuật / Thăm dò tỷ trọng nhỏ trong dải mây Hồng
        probeCount++;
        const probeTriggerPrice = (finalUpper[i - 1] > 0 && finalUpper[i - 1] <= c.high) ? finalUpper[i - 1] : c.close;
        const probeLabel = '⚡ THĂM DÒ: ' + formatStockPrice(probeTriggerPrice);
        signals.push({
          time: c.time,
          type: 'PROBE_REVERSAL',
          price: probeTriggerPrice,
          high: c.high,
          low: c.low,
          text: probeLabel
        });
        markers.push({
          time: c.time,
          position: 'belowBar',
          color: '#f59e0b',
          shape: 'arrowUp',
          text: probeLabel,
          size: 2
        });
      } else if (trend[i] === 1 && lastBuyPrice > 0 && i > lastBuyIdx) {
        const gainPct = ((c.high - lastBuyPrice) / lastBuyPrice) * 100;
        const candleRange = c.high - c.low;
        const upperWick = c.high - Math.max(c.open, c.close);
        const isReversalCandle = (c.close < c.open) || (candleRange > 0 && upperWick >= 0.35 * candleRange);
        const breakEvenPrice = Math.round(lastBuyPrice * 1.004);

        if (tpStage === 0) {
          // Kiểm tra cơ chế Chốt lời TP1 khi đạt lợi nhuận T+ (>= 5.0% và nến có râu trên / hạ nhiệt)
          if (gainPct >= 5.0 && isReversalCandle) {
            tpStage = 1;
            runningTrailingStop = Math.max(runningTrailingStop, breakEvenPrice, finalLower[i]);
            if (activeTrade && !activeTrade.tp1Hit) {
              const tp1Fill = Math.min(c.high, Math.max(c.close, activeTrade.entryPrice * 1.05));
              activeTrade.tp1Hit = true;
              activeTrade.tp1Price = tp1Fill;
              activeTrade.tp1Pct = ((tp1Fill - activeTrade.entryPrice) / activeTrade.entryPrice) * 100;
            }
            signals.push({
              time: c.time,
              type: 'TAKE_PROFIT_1',
              price: c.high,
              high: c.high,
              low: c.low,
              text: 'CHỐT LỜI TP1: ' + formatStockPrice(c.high) + ' (+' + gainPct.toFixed(1) + '%)'
            });
            markers.push({
              time: c.time,
              position: 'aboveBar',
              color: '#d97706',
              shape: 'arrowDown',
              text: 'CHỐT LỜI TP1: ' + formatStockPrice(c.high),
              size: 2
            });
          } else {
            runningTrailingStop = Math.max(runningTrailingStop, finalLower[i]);
          }
        } else if (tpStage === 1) {
          // Đã chốt TP1 (50% vị thế). Nâng Trailing Stop động theo EMA9 & Break-even (Ratchet Stop)
          const currentEma9Stop = Math.round(ema9Arr[i] * 0.985);
          runningTrailingStop = Math.max(runningTrailingStop, breakEvenPrice, currentEma9Stop, finalLower[i]);

          // Nhánh A: Giá tiếp tục vượt đỉnh lên TP2 (>= 12.0% từ giá mua và có nến cao trào chốt lời)
          if (gainPct >= 12.0 && isReversalCandle) {
            tpStage = 2;
            if (activeTrade) {
              const tp2Fill = Math.min(c.high, Math.max(c.close, activeTrade.entryPrice * 1.12));
              finalizeActiveTrade(i, c.time, tp2Fill, 'TP2');
            }
            signals.push({
              time: c.time,
              type: 'TAKE_PROFIT_2',
              price: c.high,
              high: c.high,
              low: c.low,
              text: 'CHỐT LỜI TP2: ' + formatStockPrice(c.high) + ' (+' + gainPct.toFixed(1) + '%)'
            });
            markers.push({
              time: c.time,
              position: 'aboveBar',
              color: '#8b5cf6',
              shape: 'arrowDown',
              text: 'CHỐT LỜI TP2: ' + formatStockPrice(c.high),
              size: 2
            });
          }
          // Nhánh B: Giá không lên được TP2 mà quay đầu đóng cửa gãy Trailing Stop động
          else if (!hasLockedProfitExit && c.close < runningTrailingStop && runningTrailingStop >= breakEvenPrice) {
            hasLockedProfitExit = true;
            tpStage = 2;
            if (activeTrade) {
              finalizeActiveTrade(i, c.time, c.close, 'KHÓA LÃI');
            }
            const exitGainPct = ((c.close - lastBuyPrice) / lastBuyPrice) * 100;
            signals.push({
              time: c.time,
              type: 'LOCK_PROFIT',
              price: c.close,
              high: c.high,
              low: c.low,
              text: 'KHÓA LÃI: ' + formatStockPrice(c.close) + ' (+' + exitGainPct.toFixed(1) + '%)'
            });
            markers.push({
              time: c.time,
              position: 'aboveBar',
              color: '#f59e0b',
              shape: 'arrowDown',
              text: 'KHÓA LÃI: ' + formatStockPrice(c.close),
              size: 2
            });
          }
        }
      }
    }

    // Thân nến Xanh biển (Tăng) / Đỏ (Giảm) tương phản rõ rệt với mây SuperTrend xanh lá / hồng
    standardCandles.push({
      time: c.time,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
      color: c.close >= c.open ? '#2563eb' : '#ef4444',
      borderColor: c.close >= c.open ? '#2563eb' : '#ef4444',
      wickColor: c.close >= c.open ? '#3b82f6' : '#ef4444'
    });

    // Đường biên bao ngoài VÙNG MÂY (Cloud Upper / Lower Envelope) chuẩn SuperTrend
    const cloudUpper = trend[i] === 1
      ? Math.max(c.high + 0.3 * atr[i], emaClose[i] + 1.1 * atr[i])
      : finalUpper[i];
    const cloudLower = trend[i] === 1
      ? finalLower[i]
      : Math.min(c.low - 0.3 * atr[i], emaClose[i] - 1.1 * atr[i]);

    cloudData.push({
      time: c.time,
      upper: cloudUpper,
      lower: cloudLower,
      trend: trend[i]
    });

    volColors.push(c.close >= c.open ? 'rgba(37, 99, 235, 0.55)' : 'rgba(239, 68, 68, 0.55)');
  }

  const lastTrend = trend[n - 1];
  const holdingBars = n - 1 - lastFlipIdx;
  const currentPrice = candles[n - 1].close;

  let profitPct = 0;
  if (lastTrend === 1) {
    profitPct = lastBuyPrice > 0 ? ((currentPrice - lastBuyPrice) / lastBuyPrice) * 100 : 0;
  } else {
    profitPct = cycleProfitPct;
  }

  const savedPct = (lastTrend === -1 && lastFlipPrice > currentPrice && lastFlipPrice > 0)
    ? (((lastFlipPrice - currentPrice) / lastFlipPrice) * 100).toFixed(1)
    : null;

  const isCurrentSideway = adxSeries[n - 1] < 20.0;
  const lastWasSideway = lastBuyIdx >= 0 && adxSeries[lastBuyIdx] < 20.0;

  const isViolatingStopLoss = lastTrend === 1 && lastBuyPrice > 0 && profitPct <= -7.0;
  const isNearStopLoss = lastTrend === 1 && lastBuyPrice > 0 && profitPct <= -5.0 && profitPct > -7.0;

  const isProbingBounce = lastTrend === -1 && currentPrice > finalUpper[n - 1] && currentPrice < ma20Arr[n - 1];

  let signalActionText = 'XANH VÀO (GIỮ MUA)';
  let signalAction = 'BUY';
  let signalColor = 'emerald';

  if (lastTrend === 1) {
    if (isViolatingStopLoss) {
      signalActionText = 'VI PHẠM CẮT LỖ (ƯU TIÊN HẠ TỶ TRỌNG)';
      signalAction = 'EXIT';
      signalColor = 'rose';
    } else if (isNearStopLoss) {
      signalActionText = 'CẬN DẢI DỪNG LỖ (CHẶN BẢO VỆ VỐN)';
      signalAction = 'DEFENSIVE';
      signalColor = 'amber';
    } else if (tpStage === 2) {
      signalActionText = hasLockedProfitExit ? 'VÙNG XANH (ĐÃ KHÓA LÃI TOÀN BỘ)' : 'VÙNG XANH (ĐÃ ĐẠT TP2 TOÀN BỘ)';
      signalAction = 'EXIT';
      signalColor = 'purple';
    } else if (tpStage === 1) {
      signalActionText = 'VÙNG XANH (ĐÃ CHỐT TP1 - GỒNG TP2)';
      signalAction = 'HOLD';
      signalColor = 'emerald';
    } else if (lastWasSideway || isCurrentSideway) {
      signalActionText = 'CHỜ XU HƯỚNG (ADX < 20)';
      signalAction = 'WAIT';
      signalColor = 'slate';
    }
  } else {
    if (isProbingBounce) {
      signalActionText = '⚡ HỒI KỸ THUẬT (THĂM DÒ DƯỚI MA20)';
      signalAction = 'PROBE';
      signalColor = 'amber';
    } else {
      signalActionText = 'HỒNG RA (CANH BÁN)';
      signalAction = 'EXIT';
      signalColor = 'pink';
    }
  }

  const currentSignal = {
    direction: lastTrend === 1 ? 'BULLISH' : 'BEARISH',
    action: signalAction,
    text: signalActionText,
    color: signalColor
  };

  const unitLabel = resolution === '1W' ? 'tuần' : (resolution === '1M' ? 'tháng' : 'phiên');
  let summaryStatusText = '';
  if (lastTrend === 1) {
    if (isViolatingStopLoss) {
      summaryStatusText = `vùng xanh nhưng đã vi phạm ngưỡng cắt lỗ (${profitPct.toFixed(1)}%), ưu tiên bảo vệ vốn / thoát vị thế`;
    } else if (isNearStopLoss) {
      summaryStatusText = `vùng xanh nhưng mấp mé dải dừng lỗ (${profitPct.toFixed(1)}%), theo dõi sát kỷ luật`;
    } else if (tpStage === 2) {
      summaryStatusText = hasLockedProfitExit
        ? `vùng xanh, đã khóa lãi bảo vệ thành quả (${profitPct >= 0 ? '+' : ''}${profitPct.toFixed(1)}%) khi thủng Trailing Stop`
        : `vùng xanh, đã đạt mục tiêu chốt lời toàn bộ TP2 (+${profitPct.toFixed(1)}%)`;
    } else if (tpStage === 1) {
      summaryStatusText = `vùng xanh, đã chốt 50% TP1 (+${profitPct.toFixed(1)}%), 50% còn lại gồng lãi bám EMA9`;
    } else if (lastWasSideway || isCurrentSideway) {
      summaryStatusText = `vùng xanh nhưng ADX ${adxSeries[n - 1].toFixed(1)} < 20 (sideway), chờ xác nhận xu hướng`;
    } else {
      summaryStatusText = `vùng xanh, tiếp tục nắm giữ ${holdingBars} ${unitLabel}`;
    }
  } else {
    if (isProbingBounce) {
      summaryStatusText = `vùng hồng, nảy hồi kỹ thuật vượt cản mây (thăm dò 20-30% vị thế, bảo toàn vốn do dưới MA20)`;
    } else {
      summaryStatusText = `vùng hồng, canh bán / đứng ngoài ${holdingBars} ${unitLabel}`;
    }
  }

  let summaryBadgeText = '';
  if (lastTrend === 1) {
    if (isViolatingStopLoss) {
      summaryBadgeText = 'VÙNG XANH (VI PHẠM CẮT LỖ)';
    } else if (isNearStopLoss) {
      summaryBadgeText = 'VÙNG XANH (CẬN DẢI DỪNG LỖ)';
    } else if (tpStage === 2) {
      summaryBadgeText = hasLockedProfitExit ? 'VÙNG XANH (ĐÃ KHÓA LÃI)' : 'VÙNG XANH (ĐÃ ĐẠT TP2)';
    } else if (tpStage === 1) {
      summaryBadgeText = 'VÙNG XANH (GỒNG TP2 / BÁM EMA9)';
    } else if (lastWasSideway || isCurrentSideway) {
      summaryBadgeText = 'VÙNG XANH (CHỜ TREND)';
    } else {
      summaryBadgeText = 'VÙNG XANH (NẮM GIỮ)';
    }
  } else {
    summaryBadgeText = isProbingBounce ? 'VÙNG HỒNG (THĂM DÒ SÓNG HỒI)' : 'VÙNG HỒNG (CANH BÁN)';
  }

  let summaryLastSignalType = '';
  if (lastTrend === 1) {
    if (tpStage === 2) {
      summaryLastSignalType = hasLockedProfitExit ? 'KHÓA LÃI TOÀN BỘ' : 'CHỐT LỜI TP2 TOÀN BỘ';
    } else if (tpStage === 1) {
      summaryLastSignalType = 'ĐÃ CHỐT 50% TP1';
    } else if (lastWasSideway) {
      summaryLastSignalType = 'TÍN HIỆU CHỜ XU HƯỚNG';
    } else {
      summaryLastSignalType = 'LỆNH MUA';
    }
  } else {
    summaryLastSignalType = isProbingBounce
      ? 'THĂM DÒ SÓNG HỒI'
      : (tpStage >= 1 ? 'THOÁT HẾT VỊ THẾ' : (lastWasSideway ? 'THOÁT NHỊP QUAN SÁT' : 'LỆNH HỒNG (CANH BÁN)'));
  }

  const summary = {
    isBullish: lastTrend === 1,
    statusText: summaryStatusText,
    badgeText: summaryBadgeText,
    lastSignalType: summaryLastSignalType,
    lastSignalPrice: lastFlipPrice,
    lastSignalDate: lastFlipDate,
    profitPct: profitPct,
    savedPct: savedPct,
    tpStage: tpStage,
    hasTakenProfit: tpStage >= 1,
    hasLockedProfitExit: hasLockedProfitExit,
    currentPrice: currentPrice,
    reversalTriggerPrice: lastTrend === -1 ? finalUpper[n - 1] : finalLower[n - 1],
    upperBand: finalUpper[n - 1],
    lowerBand: finalLower[n - 1],
    trailingStop: lastTrend === 1 ? Math.max(finalLower[n - 1], runningTrailingStop) : finalUpper[n - 1],
    runningTrailingStop: runningTrailingStop,
    adx: adxSeries[n - 1],
    isSideway: isCurrentSideway
  };

  // Tổng hợp thống kê đếm lệnh Đúng / Sai cho cả Dải XANH (Mua) & Dải HỒNG (Bán/Tránh lỗ)
  const summarizeSide = (list) => {
    const total = list.length;
    let win = 0;
    let loss = 0;
    let winSum = 0;
    let lossSum = 0;
    for (let k = 0; k < total; k++) {
      const t = list[k];
      if (t.isWin) {
        win++;
        winSum += t.netPct;
      } else {
        loss++;
        lossSum += Math.abs(t.netPct);
      }
    }
    return {
      total,
      win,
      loss,
      winRate: total > 0 ? (win / total) * 100 : null,
      avgWinPct: win > 0 ? winSum / win : null,
      avgLossPct: loss > 0 ? -(lossSum / loss) : null,
      profitFactor: lossSum > 0 ? (winSum / lossSum) : (winSum > 0 ? Infinity : null)
    };
  };

  const greenTrades = trades.filter(t => t.side === 'GREEN');
  const pinkTrades = trades.filter(t => t.side === 'PINK');
  const greenStats = summarizeSide(greenTrades);
  const pinkStats = summarizeSide(pinkTrades);
  const overallStats = summarizeSide(trades);

  let openTrade = null;
  if (activeTrade && activeTrade.entryPrice > 0) {
    const restPct = ((currentPrice - activeTrade.entryPrice) / activeTrade.entryPrice) * 100;
    const estNetPct = (activeTrade.tp1Hit ? (0.5 * activeTrade.tp1Pct + 0.5 * restPct) : restPct) - VN_ROUNDTRIP_FEE_PCT;
    openTrade = {
      side: 'GREEN',
      entryDate: activeTrade.entryDate,
      entryPrice: activeTrade.entryPrice,
      currentPrice,
      tp1Hit: activeTrade.tp1Hit,
      unrealizedPct: estNetPct,
      holdingBars: Math.max(0, (n - 1) - activeTrade.entryIdx)
    };
  } else if (activePinkWave && activePinkWave.entryPrice > 0) {
    const estAvoidedPct = ((activePinkWave.entryPrice - currentPrice) / activePinkWave.entryPrice) * 100;
    openTrade = {
      side: 'PINK',
      entryDate: activePinkWave.entryDate,
      entryPrice: activePinkWave.entryPrice,
      currentPrice,
      unrealizedPct: estAvoidedPct,
      holdingBars: Math.max(0, (n - 1) - activePinkWave.entryIdx)
    };
  }

  const tradeStats = {
    totalTrades: overallStats.total,
    winCount: overallStats.win,
    lossCount: overallStats.loss,
    winRate: overallStats.winRate,
    avgWinPct: greenStats.avgWinPct,
    avgLossPct: greenStats.avgLossPct,
    profitFactor: greenStats.profitFactor,
    green: greenStats,
    pink: pinkStats,
    openTrade,
    skippedSidewayCount,
    probeCount,
    trades
  };

  return { standardCandles, cloudData, signals, markers, currentSignal, volColors, summary, tradeStats };
}

function formatTradeDateShort(timeVal) {
  if (timeVal === null || timeVal === undefined) return "--";
  if (typeof timeVal === "string") {
    const parts = timeVal.split("-");
    if (parts.length === 3) {
      return `${parts[2]}/${parts[1]}`;
    }
    return timeVal;
  }
  if (typeof timeVal === "number") {
    const d = new Date(timeVal * 1000);
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${dd}/${mm} ${hh}:${mi}`;
  }
  return String(timeVal);
}

function renderSuperTrendStatsHud(tradeStats) {
  const hudEl = document.getElementById("superTrendStatsHud");
  if (!hudEl) return;

  if (!tradeStats) {
    hasActiveStHudData = false;
    applyStHudVisibility(false);
    return;
  }
  hasActiveStHudData = true;
  applyStHudVisibility(getStHudVisibilityPreference());

  const { totalTrades, winCount, lossCount, winRate, profitFactor, green, pink, openTrade, skippedSidewayCount, trades } = tradeStats;

  const setBarSplit = (winBarId, lossBarId, wCount, tot) => {
    const wBar = document.getElementById(winBarId);
    const lBar = document.getElementById(lossBarId);
    if (!wBar || !lBar) return;
    if (tot > 0) {
      const pct = (wCount / tot) * 100;
      wBar.style.width = `${pct.toFixed(1)}%`;
      lBar.style.width = `${(100 - pct).toFixed(1)}%`;
    } else {
      wBar.style.width = "0%";
      lBar.style.width = "0%";
    }
  };

  const wrColorClass = (wr) => {
    if (wr === null || wr === undefined) return "text-slate-400";
    if (wr >= 55) return "text-emerald-400";
    if (wr >= 40) return "text-amber-400";
    return "text-rose-400";
  };

  // Tổng hợp cả 2 chiều XANH + HỒNG
  safeSetText("stHudTotalBadge", `${totalTrades} lệnh`);
  safeSetText("stHudWinCount", String(winCount));
  safeSetText("stHudLossCount", String(lossCount));
  safeSetText("stHudSideway", String(skippedSidewayCount || 0));

  const winRateEl = document.getElementById("stHudWinRate");
  if (winRateEl) {
    winRateEl.innerText = winRate === null ? "--" : `${winRate.toFixed(0)}%`;
    winRateEl.className = `text-[10px] sm:text-xs font-extrabold ${wrColorClass(winRate)}`;
  }
  const pillWinRateEl = document.getElementById("stHudPillWinRate");
  if (pillWinRateEl) {
    pillWinRateEl.innerText = winRate === null ? "--" : `${winRate.toFixed(0)}%`;
    pillWinRateEl.className = `px-1.5 py-0.2 rounded-full bg-slate-800/90 border border-slate-700/70 text-[9.5px] sm:text-[10px] font-extrabold ${wrColorClass(winRate)}`;
  }
  setBarSplit("stHudWinBar", "stHudLossBar", winCount, totalTrades);

  // Dải XANH (Vào Mua)
  if (green) {
    safeSetText("stHudGreenWin", String(green.win));
    safeSetText("stHudGreenLoss", String(green.loss));
    const gWrEl = document.getElementById("stHudGreenWR");
    if (gWrEl) {
      gWrEl.innerText = green.winRate === null ? "--" : `${green.winRate.toFixed(0)}%`;
      gWrEl.className = `text-[9px] font-extrabold ${wrColorClass(green.winRate)}`;
    }
    setBarSplit("stHudGreenBar", "stHudGreenLossBar", green.win, green.total);
    const gWinStr = green.avgWinPct !== null ? `+${green.avgWinPct.toFixed(1)}%` : "--";
    const gLossStr = green.avgLossPct !== null ? `${green.avgLossPct.toFixed(1)}%` : "--";
    safeSetText("stHudAvgWin", `TB ${gWinStr} / ${gLossStr}`);
  }

  // Dải HỒNG (Bán / Tránh lỗ)
  if (pink) {
    safeSetText("stHudPinkWin", String(pink.win));
    safeSetText("stHudPinkLoss", String(pink.loss));
    const pWrEl = document.getElementById("stHudPinkWR");
    if (pWrEl) {
      pWrEl.innerText = pink.winRate === null ? "--" : `${pink.winRate.toFixed(0)}%`;
      pWrEl.className = `text-[9px] font-extrabold ${wrColorClass(pink.winRate)}`;
    }
    setBarSplit("stHudPinkBar", "stHudPinkLossBar", pink.win, pink.total);
    const pSaveStr = pink.avgWinPct !== null ? `Né +${pink.avgWinPct.toFixed(1)}%` : "Né --";
    safeSetText("stHudPinkAvg", pSaveStr);
  }

  const pfEl = document.getElementById("stHudPF");
  if (pfEl) {
    if (profitFactor === null) {
      pfEl.innerText = "--";
      pfEl.className = "text-slate-400 font-bold";
    } else if (profitFactor === Infinity) {
      pfEl.innerText = "∞";
      pfEl.className = "text-emerald-400 font-bold";
    } else {
      pfEl.innerText = profitFactor.toFixed(2);
      pfEl.className = profitFactor >= 1.5
        ? "text-emerald-400 font-bold"
        : (profitFactor >= 1.0 ? "text-amber-400 font-bold" : "text-rose-400 font-bold");
    }
  }

  const openBadge = document.getElementById("stHudOpenBadge");
  if (openBadge) {
    if (openTrade) {
      const sign = openTrade.unrealizedPct >= 0 ? "+" : "";
      const sideLabel = openTrade.side === 'GREEN' ? 'Xanh' : 'Hồng';
      openBadge.innerText = `${sideLabel}: ${sign}${openTrade.unrealizedPct.toFixed(1)}%`;
      if (openTrade.side === 'GREEN') {
        openBadge.className = openTrade.unrealizedPct >= 0
          ? "px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 font-semibold"
          : "px-1.5 py-0.5 rounded bg-rose-500/15 text-rose-300 border border-rose-500/30 font-semibold";
      } else {
        openBadge.className = openTrade.unrealizedPct >= 0
          ? "px-1.5 py-0.5 rounded bg-pink-500/15 text-pink-300 border border-pink-500/30 font-semibold"
          : "px-1.5 py-0.5 rounded bg-amber-500/15 text-amber-300 border border-amber-500/30 font-semibold";
      }
      openBadge.classList.remove("hidden");
    } else {
      openBadge.classList.add("hidden");
    }
  }

  // Render danh sách chi tiết các lệnh đã đóng của cả 2 chiều XANH & HỒNG (mới nhất lên đầu)
  const listBody = document.getElementById("stHudTradeListBody");
  if (listBody) {
    if (!trades || trades.length === 0) {
      listBody.innerHTML = `<div class="px-3 py-2.5 text-center text-slate-400">Chưa ghi nhận lệnh đã đóng</div>`;
    } else {
      const reversed = [...trades].reverse();
      listBody.innerHTML = reversed.map((t) => {
        const isGreen = t.side === 'GREEN';
        const sideCls = isGreen
          ? "bg-emerald-950/80 text-emerald-300 border-emerald-500/40"
          : "bg-pink-950/80 text-pink-300 border-pink-500/40";
        const badgeCls = t.isWin
          ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
          : "bg-rose-500/20 text-rose-300 border-rose-500/40";
        const pctCls = t.isWin ? "text-emerald-400" : "text-rose-400";
        const sign = t.netPct >= 0 ? "+" : "";
        return `
          <div class="px-2.5 py-1.5 hover:bg-slate-900/70 transition">
            <div class="flex items-center justify-between gap-1">
              <div class="flex items-center gap-1 min-w-0">
                <span class="px-1 py-0.2 rounded border text-[8.5px] font-bold ${sideCls}">${isGreen ? "XANH" : "HỒNG"}</span>
                <span class="px-1 py-0.2 rounded border text-[8.5px] font-bold ${badgeCls}">${t.isWin ? "ĐÚNG" : "SAI"}</span>
                <span class="text-[9px] text-slate-400 truncate">${t.exitReason} (${t.holdingBars}n)</span>
              </div>
              <span class="font-bold flex-shrink-0 ${pctCls}">${sign}${t.netPct.toFixed(1)}%</span>
            </div>
            <div class="flex items-center justify-between text-[9px] text-slate-400 mt-0.5">
              <span>${formatTradeDateShort(t.entryDate)} → ${formatTradeDateShort(t.exitDate)}</span>
              <span class="text-slate-300">${formatStockPrice(t.entryPrice)} → ${formatStockPrice(t.exitPrice)}</span>
            </div>
          </div>`;
      }).join("");
    }
  }
}

export function updateChartData(candles, resolution = '1D') {
  if (!chart || !candleSeries) {
    initChart();
  }
  if (!chart || !candleSeries || !candles || candles.length === 0) return;

  cachedCandles = candles;
  cachedResolution = resolution;

  const isIntraday = resolution === '1H' || resolution === '30' || resolution === '15' || resolution === '5';
  chart.applyOptions({
    timeScale: {
      timeVisible: isIntraday,
      secondsVisible: false
    }
  });

  const isMidtermRes = resolution === '1W' || resolution === '1M';
  const stPeriod = isMidtermRes ? MIDTERM_SUPERTREND_PERIOD : TPLUS_SUPERTREND_PERIOD;
  const stMultiplier = isMidtermRes ? MIDTERM_SUPERTREND_MULTIPLIER : TPLUS_SUPERTREND_MULTIPLIER;
  const { standardCandles, cloudData, signals, currentSignal, volColors, summary, tradeStats } = calculateSuperTrend(candles, stPeriod, stMultiplier, resolution);

  // 1. Áp dụng nến tự nhiên & Dải VÙNG MÂY bọc ngoài
  candleSeries.setData(standardCandles);

  if (isSuperTrendEnabled) {
    if (superTrendCloudPrimitive) superTrendCloudPrimitive.setData(cloudData, signals);
    candleSeries.setMarkers([]);
    ma20Series.applyOptions({ visible: false });
    ma50Series.applyOptions({ visible: false });

    // Cập nhật Header Summary Card (chuẩn phong cách STB)
    const summaryCard = document.getElementById("superTrendSummaryCard");
    if (summaryCard && summary) {
      summaryCard.classList.remove("hidden");
      const tickerEl = document.getElementById("displayTicker") || document.getElementById("stockSymbol");
      safeSetText("stbSummaryTicker", tickerEl ? tickerEl.innerText : "--");
      const recEl = document.getElementById("stbSummaryRecommendation");
      if (recEl) {
        recEl.innerText = `Khuyến nghị: ${summary.statusText}`;
        if (currentSignal.color === 'rose' || currentSignal.action === 'EXIT') {
          recEl.className = "font-bold text-xs text-rose-400";
        } else if (currentSignal.color === 'amber' || currentSignal.action === 'DEFENSIVE') {
          recEl.className = "font-bold text-xs text-amber-400";
        } else if (summary.isBullish) {
          recEl.className = "font-bold text-xs text-emerald-400";
        } else {
          recEl.className = "font-bold text-xs text-pink-400";
        }
      }
      safeSetText("stbSummaryLastOrder", `${summary.lastSignalType} GIÁ: ${formatStockPrice(summary.lastSignalPrice)}`);

      const profitEl = document.getElementById("stbSummaryProfit");
      if (profitEl) {
        if (summary.isBullish) {
          profitEl.innerText = (summary.profitPct >= 0 ? '+' : '') + summary.profitPct.toFixed(2) + '% (Đang giữ)';
          profitEl.className = summary.profitPct >= 0 ? "font-bold text-emerald-400" : "font-bold text-rose-400";
        } else {
          const sign = summary.profitPct >= 0 ? '+' : '';
          const cycleStr = `${sign}${summary.profitPct.toFixed(2)}% (Chu kỳ)`;
          const savedStr = summary.savedPct ? ` | Tránh lỗ: +${summary.savedPct}%` : '';
          profitEl.innerText = cycleStr + savedStr;
          profitEl.className = summary.profitPct >= 0 ? "font-bold text-emerald-400" : (summary.savedPct ? "font-bold text-sky-400" : "font-bold text-slate-300");
        }
      }
      safeSetText("stbSummaryDate", summary.lastSignalDate || "--");
      safeSetText("stbSummaryCurrentPrice", formatStockPrice(summary.currentPrice));

      // Cập nhật các ô Target 1, Target 2, Stop Loss
      const defaultExit = !!summary.isViolatingStopLoss;
      if (cachedPriceLinesConfig && summary.isViolatingStopLoss) {
        cachedPriceLinesConfig.isProhibited = true;
      }
      syncSummaryPriceCard(cachedPriceLinesConfig || {
        stopLoss: summary.trailingStop,
        stopLossLabel: 'Trailing SL',
        isProhibited: defaultExit
      }, summary.currentPrice);
    }
    renderSuperTrendStatsHud(tradeStats);
  } else {
    if (superTrendCloudPrimitive) superTrendCloudPrimitive.setData([], []);
    candleSeries.setMarkers([]);
    ma20Series.applyOptions({ visible: true });
    ma50Series.applyOptions({ visible: true });
    const summaryCard = document.getElementById("superTrendSummaryCard");
    if (summaryCard) summaryCard.classList.add("hidden");
    renderSuperTrendStatsHud(null);
  }

  // Luôn đồng bộ các đường mốc giá (Target T+ > Vùng mua > Cắt lỗ) nếu có config
  if (cachedPriceLinesConfig) {
    setChartPriceLines(cachedPriceLinesConfig);
  }

  // 2. Volume Histogram
  const volData = [];
  const ma20Data = [];
  const ma50Data = [];
  const closePrices = candles.map(c => c.close);

  for (let i = 0; i < candles.length; i++) {
    const item = candles[i];
    const vColor = item.close >= item.open ? 'rgba(37, 99, 235, 0.50)' : 'rgba(239, 68, 68, 0.50)';

    volData.push({
      time: item.time,
      value: item.volume,
      color: vColor
    });

    if (i >= 19) {
      const slice20 = closePrices.slice(i - 19, i + 1);
      const avg20 = slice20.reduce((a, b) => a + b, 0) / 20;
      ma20Data.push({ time: item.time, value: avg20 });
    }

    if (i >= 49) {
      const slice50 = closePrices.slice(i - 49, i + 1);
      const avg50 = slice50.reduce((a, b) => a + b, 0) / 50;
      ma50Data.push({ time: item.time, value: avg50 });
    }
  }

  volumeSeries.setData(volData);
  ma20Series.setData(ma20Data);
  ma50Series.setData(ma50Data);

  chart.timeScale().fitContent();

  // 3. Update SuperTrend Signal Badge
  const signalBadgeEl = document.getElementById("superTrendSignalBadge");
  if (signalBadgeEl && currentSignal) {
    if (currentSignal.color === 'rose' || currentSignal.action === 'EXIT') {
      signalBadgeEl.className = "flex items-center gap-1.5 px-3 py-1 rounded-lg bg-rose-950/90 border border-rose-500 text-rose-300 font-mono text-xs font-bold shadow-md shadow-rose-950/50";
      signalBadgeEl.innerHTML = `<i class="fa-solid fa-triangle-exclamation text-rose-400 animate-pulse"></i> <span>TÍN HIỆU: ${currentSignal.text}</span>`;
    } else if (currentSignal.color === 'amber' || currentSignal.action === 'DEFENSIVE') {
      signalBadgeEl.className = "flex items-center gap-1.5 px-3 py-1 rounded-lg bg-amber-950/90 border border-amber-500 text-amber-300 font-mono text-xs font-bold shadow-md shadow-amber-950/50";
      signalBadgeEl.innerHTML = `<i class="fa-solid fa-shield text-amber-400"></i> <span>TÍN HIỆU: ${currentSignal.text}</span>`;
    } else if (currentSignal.direction === 'BULLISH') {
      signalBadgeEl.className = "flex items-center gap-1.5 px-3 py-1 rounded-lg bg-emerald-950/90 border border-emerald-500 text-emerald-300 font-mono text-xs font-bold shadow-md shadow-emerald-950/50";
      signalBadgeEl.innerHTML = `<i class="fa-solid fa-circle-arrow-up text-emerald-400 animate-bounce"></i> <span>TÍN HIỆU: ${currentSignal.text}</span>`;
    } else {
      signalBadgeEl.className = "flex items-center gap-1.5 px-3 py-1 rounded-lg bg-pink-950/90 border border-pink-500 text-pink-300 font-mono text-xs font-bold shadow-md shadow-pink-950/50";
      signalBadgeEl.innerHTML = `<i class="fa-solid fa-circle-arrow-down text-pink-400 animate-bounce"></i> <span>TÍN HIỆU: ${currentSignal.text}</span>`;
    }
  }

  const lastC = candles[candles.length - 1];
  safeSetText("legOpen", formatStockPrice(lastC.open));
  safeSetText("legHigh", formatStockPrice(lastC.high));
  safeSetText("legLow", formatStockPrice(lastC.low));
  safeSetText("legClose", formatStockPrice(lastC.close));
  safeSetText("legVol", formatCompactNumber(lastC.volume));
}

export function toggleSuperTrend() {
  isSuperTrendEnabled = !isSuperTrendEnabled;
  const toggleBtnLabel = document.getElementById("superTrendToggleLabel");
  const toggleBtnDot = document.getElementById("superTrendToggleDot");
  if (toggleBtnLabel) {
    toggleBtnLabel.innerText = isSuperTrendEnabled ? "SuperTrend: BẬT" : "SuperTrend: TẮT";
  }
  if (toggleBtnDot) {
    toggleBtnDot.className = isSuperTrendEnabled
      ? "w-2 h-2 rounded-full bg-emerald-400 inline-block animate-pulse"
      : "w-2 h-2 rounded-full bg-slate-500 inline-block";
  }
  if (cachedCandles && cachedCandles.length > 0) {
    updateChartData(cachedCandles, cachedResolution);
  }
}
