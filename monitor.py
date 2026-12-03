#!/usr/bin/env python3
"""监控指数回撤，并按人民币金额发送场内加仓提醒。"""

from __future__ import annotations

import datetime as dt
import json
import os
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from statistics import mean
from typing import Any

import requests


LOOKBACK = 252
MA_CONFIRM = 60
MA_LONG = 200
RSI_PERIOD = 14
STAGES = (
    (0.10, "第一档", 3000),
    (0.15, "第二档", 5000),
    (0.20, "第三档", 6000),
)
STAGE4_AMOUNT = 6000


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}


@dataclass(frozen=True)
class MarketConfig:
    key: str
    cnbc_symbol: str
    tencent_symbol: str
    yahoo_symbol: str
    fred_series: str
    eastmoney_secid: str
    display_name: str
    short_name: str


MARKETS = {
    "ndx": MarketConfig("ndx", ".NDX", "us.NDX", "^NDX", "NASDAQ100", "100.NDX", "纳斯达克100", "NDQ"),
    "sp500": MarketConfig("sp500", ".SPX", "us.INX", "^GSPC", "SP500", "100.SPX", "标普500", "SP500"),
}


@dataclass(frozen=True)
class DailyMetric:
    date: dt.date
    close: float
    reference_high: float
    drawdown: float
    ma60: float | None
    ma60_reclaim_3d: bool
    ma200: float | None = None
    rsi14: float | None = None


VIX_CONFIG = MarketConfig("vix", ".VIX", "us.VIX", "^VIX", "VIXCLS", "100.VIX", "VIX 恐慌指数", "VIX")


def _fetch_cnbc_bars(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """从 CNBC 行情接口获取指定指数的日线收盘价（美股机房高可用主源）。"""
    today = dt.datetime.now(dt.timezone.utc).date()
    start = (today - dt.timedelta(days=5 * 365)).strftime("%Y%m%d")
    end = (today + dt.timedelta(days=1)).strftime("%Y%m%d")
    url = (
        f"https://ts-api.cnbc.com/harmony/app/bars/{config.cnbc_symbol}"
        f"/1D/{start}000000/{end}000000/adjusted/EST5EDT.json"
    )
    response = requests.get(url, headers=DEFAULT_HEADERS, timeout=20)
    response.raise_for_status()
    bars = ((response.json().get("barData") or {}).get("priceBars")) or []
    rows_by_day: dict[dt.date, float] = {}
    for bar in bars:
        trade_time = str(bar.get("tradeTime") or "")
        close = bar.get("close")
        if len(trade_time) < 8 or close is None:
            continue
        day = dt.datetime.strptime(trade_time[:8], "%Y%m%d").date()
        rows_by_day[day] = float(close)
    return sorted(rows_by_day.items())


def _fetch_tencent_kline(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """从腾讯财经美股日K线接口获取指定指数的收盘价。"""
    response = requests.get(
        "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get",
        params={"param": f"{config.tencent_symbol},day,,,1300,qfq"},
        headers=DEFAULT_HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    klines = (((response.json().get("data") or {}).get(config.tencent_symbol) or {}).get("day")) or []
    rows = []
    for entry in klines:
        if len(entry) < 3:
            continue
        rows.append((dt.date.fromisoformat(entry[0]), float(entry[2])))
    return rows


def _fetch_yahoo_chart(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """从 Yahoo Finance chart API 获取指定指数的日线收盘价。"""
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    params = {
        "period1": now - 5 * 365 * 24 * 60 * 60,
        "period2": now + 24 * 60 * 60,
        "interval": "1d",
        "events": "history",
        "includeAdjustedClose": "true",
    }
    payload: dict[str, Any] | None = None
    errors: list[str] = []
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        try:
            response = requests.get(
                f"https://{host}/v8/finance/chart/{config.yahoo_symbol.replace('^', '%5E')}",
                params=params,
                headers=DEFAULT_HEADERS,
                timeout=20,
            )
            response.raise_for_status()
            candidate = response.json()
            if (candidate.get("chart") or {}).get("result"):
                payload = candidate
                break
            errors.append(f"{host}: empty result")
        except Exception as exc:  # noqa: BLE001 - try the secondary endpoint
            errors.append(f"{host}: {exc}")
    if payload is None:
        raise RuntimeError(
            f"Yahoo Finance 获取 {config.yahoo_symbol} 失败；" + " | ".join(errors)
        )
    result = (payload.get("chart") or {}).get("result")
    item = result[0]
    timestamps = item.get("timestamp") or []
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quotes.get("close") or []
    rows = []
    for timestamp, close in zip(timestamps, closes):
        if close is None:
            continue
        day = dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).date()
        rows.append((day, float(close)))
    return rows


def _fetch_fred_csv(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """从美联储 St. Louis FRED CSV 获取指数日线收盘价（美国机房高可用兜底）。"""
    since = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=5 * 365)).isoformat()
    last_exc: Exception | None = None
    response = None
    for attempt in range(3):
        try:
            response = requests.get(
                "https://fred.stlouisfed.org/graph/fredgraph.csv",
                params={"id": config.fred_series, "cosd": since},
                headers=DEFAULT_HEADERS,
                timeout=60,
            )
            response.raise_for_status()
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < 2:
                time.sleep(3 * (attempt + 1))
    if response is None:
        raise RuntimeError(str(last_exc))
    rows = []
    for line in response.text.splitlines()[1:]:
        if "," not in line:
            continue
        date_str, close_str = line.split(",", 1)
        close_str = close_str.strip()
        if not close_str or close_str == ".":
            continue
        rows.append((dt.date.fromisoformat(date_str.strip()), float(close_str)))
    return rows


def _fetch_eastmoney_kline(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """从东方财富日K线接口获取指定指数的收盘价（国内网络兜底）。"""
    response = requests.get(
        "https://push2his.eastmoney.com/api/qt/stock/kline/get",
        params={
            "secid": config.eastmoney_secid,
            "fields1": "f1,f2,f3",
            "fields2": "f51,f53",
            "klt": "101",
            "fqt": "0",
            "end": "20500101",
            "lmt": "1300",
        },
        headers=DEFAULT_HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    klines = ((response.json().get("data") or {}).get("klines")) or []
    rows = []
    for entry in klines:
        date_str, close_str = entry.split(",", 1)
        rows.append((dt.date.fromisoformat(date_str), float(close_str)))
    return rows


def _normalize_rows(rows: list[tuple[dt.date, float]]) -> list[tuple[dt.date, float]]:
    """按日期去重并升序排列，避免重复日期或乱序影响信号判断。"""
    by_date: dict[dt.date, float] = {}
    for day, close in rows:
        by_date[day] = close
    return sorted(by_date.items(), key=lambda item: item[0])


def fetch_market(config: MarketConfig) -> list[tuple[dt.date, float]]:
    """优先从 CNBC 获取日线收盘价，失败时依次切换腾讯财经 / FRED / 东方财富 / Yahoo Finance 兜底。"""
    errors: list[str] = []
    for source_name, fetcher in (
        ("CNBC", _fetch_cnbc_bars),
        ("Tencent", _fetch_tencent_kline),
        ("FRED", _fetch_fred_csv),
        ("Eastmoney", _fetch_eastmoney_kline),
        ("Yahoo Finance", _fetch_yahoo_chart),
    ):
        try:
            rows = _normalize_rows(fetcher(config))
            if len(rows) >= LOOKBACK + 3:
                return rows
            errors.append(
                f"{source_name}: 有效日线不足，需要至少 {LOOKBACK + 3} 条，实际 {len(rows)} 条"
            )
        except Exception as exc:  # noqa: BLE001 - fall back to next data source
            errors.append(f"{source_name}: {exc}")
    raise RuntimeError(
        f"获取 {config.yahoo_symbol} 行情失败；" + " | ".join(errors)
    )


def _fetch_cboe_vix() -> list[tuple[dt.date, float]]:
    """从 CBOE 官方 CDN 获取 VIX 历史日线收盘价（高可用兜底）。"""
    response = requests.get(
        "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv",
        headers=DEFAULT_HEADERS,
        timeout=20,
    )
    response.raise_for_status()
    rows = []
    for line in response.text.splitlines()[1:]:
        parts = line.split(",")
        if len(parts) < 5:
            continue
        date_str = parts[0].strip()
        close_str = parts[4].strip()
        if not date_str or not close_str:
            continue
        m, d, y = date_str.split("/")
        rows.append((dt.date(int(y), int(m), int(d)), float(close_str)))
    return rows


def fetch_vix() -> tuple[dt.date, float] | None:
    """获取最新 VIX 恐慌指数收盘价；失败时返回 None，不阻断主流程。"""
    for fetcher in (
        lambda: _fetch_cboe_vix(),
        lambda: _fetch_yahoo_chart(VIX_CONFIG),
        lambda: _fetch_fred_csv(VIX_CONFIG),
    ):
        try:
            rows = _normalize_rows(fetcher())
            if rows:
                return rows[-1]
        except Exception:  # noqa: BLE001
            continue
    return None


def fetch_ndx() -> list[tuple[dt.date, float]]:
    """兼容旧调用：获取 Nasdaq-100 日线收盘价。"""
    return fetch_market(MARKETS["ndx"])


def _compute_rsi(closes: list[float], period: int = RSI_PERIOD) -> list[float | None]:
    """使用 Wilder 平滑法计算每日 RSI。"""
    rsi: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return rsi
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, period + 1)]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, period + 1)]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    rsi[period] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = max(delta, 0.0)
        loss = max(-delta, 0.0)
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        rsi[i] = 100.0 if avg_loss == 0 else 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)
    return rsi


def build_metrics(rows: list[tuple[dt.date, float]]) -> list[DailyMetric | None]:
    """按 Pine 脚本口径计算 252 日参考高点、回撤、MA60、MA200 和 RSI(14)。"""
    closes = [close for _, close in rows]
    rsi_series = _compute_rsi(closes, RSI_PERIOD)
    metrics: list[DailyMetric | None] = [None] * len(rows)
    for i in range(LOOKBACK, len(rows)):
        reference_high = max(closes[i - LOOKBACK : i])
        drawdown = 1.0 - closes[i] / reference_high
        ma60 = mean(closes[i - MA_CONFIRM + 1 : i + 1]) if i >= MA_CONFIRM - 1 else None
        ma200 = mean(closes[i - MA_LONG + 1 : i + 1]) if i >= MA_LONG - 1 else None
        reclaim = False
        if i >= MA_CONFIRM + 1:
            reclaim = all(
                closes[j] > mean(closes[j - MA_CONFIRM + 1 : j + 1])
                for j in (i - 2, i - 1, i)
            )
        metrics[i] = DailyMetric(
            date=rows[i][0],
            close=closes[i],
            reference_high=reference_high,
            drawdown=drawdown,
            ma60=ma60,
            ma60_reclaim_3d=reclaim,
            ma200=ma200,
            rsi14=rsi_series[i],
        )
    return metrics


def _cycle_triggered_stages(metrics: list[DailyMetric | None]) -> set[str]:
    """回溯当前 252 日高点周期内已经触发过的档位，防止同一轮震荡重复提醒。"""
    current = metrics[-1]
    if current is None:
        return set()
    triggered: set[str] = set()
    ref_high = current.reference_high
    for idx in range(len(metrics) - 2, -1, -1):
        curr_m = metrics[idx]
        if curr_m is None:
            break
        if abs(curr_m.reference_high - ref_high) > 1e-9 or curr_m.drawdown <= 0:
            break
        prev_m = metrics[idx - 1] if idx > 0 else None
        prev_dd = prev_m.drawdown if prev_m is not None else 0.0
        for threshold, name, _ in STAGES:
            if prev_dd < threshold <= curr_m.drawdown:
                triggered.add(name)
        s4_now = curr_m.drawdown >= 0.25 and curr_m.ma60_reclaim_3d
        s4_prev = prev_m is not None and prev_m.drawdown >= 0.25 and prev_m.ma60_reclaim_3d
        if s4_now and not s4_prev:
            triggered.add("第四档")
        if prev_m is None:
            break
    return triggered


def find_signals(metrics: list[DailyMetric | None]) -> list[tuple[str, int]]:
    """只检测最新一根日线在当前高点周期内首次跨越的档位，避免震荡重复推送。"""
    current = metrics[-1]
    previous = metrics[-2]
    if current is None or previous is None:
        return []

    already_triggered = _cycle_triggered_stages(metrics)
    signals: list[tuple[str, int]] = []
    for threshold, name, amount in STAGES:
        if name not in already_triggered and previous.drawdown < threshold <= current.drawdown:
            signals.append((name, amount))

    stage4_now = current.drawdown >= 0.25 and current.ma60_reclaim_3d
    stage4_before = previous.drawdown >= 0.25 and previous.ma60_reclaim_3d
    if "第四档" not in already_triggered and stage4_now and not stage4_before:
        signals.append(("第四档", STAGE4_AMOUNT))
    return signals


def _vix_regime(vix: float) -> str:
    if vix >= 30:
        return "极端恐慌（左侧高赔率区）"
    if vix >= 20:
        return "波动升温（谨慎/关注）"
    if vix >= 15:
        return "正常波动"
    return "低波动偏乐观"


def _rsi_regime(rsi: float) -> str:
    if rsi <= 30:
        return "超卖区"
    if rsi >= 70:
        return "超买区"
    return "中性"


def format_message(
    current: DailyMetric,
    signals: list[tuple[str, int]],
    market: MarketConfig = MARKETS["ndx"],
    vix_latest: tuple[dt.date, float] | None = None,
) -> str:
    date_text = current.date.isoformat()
    total_amount = sum(amount for _, amount in signals)
    lines = [
        f"📉 {market.short_name} {market.display_name}加仓提醒",
        "━━━━━━━━━━━━━━",
        f"🗓️ 美股日线：{date_text}",
        f"💵 指数收盘：{current.close:,.2f}",
        f"🏔️ 252日最高收盘：{current.reference_high:,.2f}",
        f"📊 当前回撤：{current.drawdown * 100:.2f}%",
    ]
    if current.ma60 is not None:
        ma60_diff = (current.close / current.ma60 - 1.0) * 100
        lines.append(f"📐 MA60：{current.ma60:,.2f}（{ma60_diff:+.2f}%）")
    if current.ma200 is not None:
        ma200_diff = (current.close / current.ma200 - 1.0) * 100
        lines.append(f"📏 MA200：{current.ma200:,.2f}（{ma200_diff:+.2f}%）")
    if current.rsi14 is not None:
        lines.append(f"🧭 RSI(14)：{current.rsi14:.1f}（{_rsi_regime(current.rsi14)}）")
    if vix_latest is not None:
        vix_date, vix_val = vix_latest
        lines.append(f"😱 VIX 恐慌指数：{vix_val:.2f}（{_vix_regime(vix_val)}，{vix_date}）")
    lines.append("")
    for name, amount in signals:
        suffix = "（需同时满足 MA60 三日确认）" if name == "第四档" else ""
        lines.append(f"🚦 触发{name}：场内加仓 {amount:,} 元{suffix}")
    lines.extend(
        [
            "",
            f"💰 本次建议合计：{total_amount:,} 元",
            "🛒 执行方式：场内 ETF 按金额买入",
            "📌 场外基金定投：按原计划执行",
            "⚠️ 这是策略提醒，请结合资金和风险承受能力判断。",
        ]
    )
    return "\n".join(lines)


def write_snapshot(
    current: DailyMetric,
    signals: list[tuple[str, int]],
    market: MarketConfig,
    vix_latest: tuple[dt.date, float] | None = None,
    snapshot_dir: str | Path = "state",
) -> Path:
    """保存最新行情快照到 state/<market>.json，供 GitHub Actions 提交保活。"""
    out_dir = Path(snapshot_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{market.key}.json"
    payload = {
        "market": market.key,
        "symbol": market.yahoo_symbol,
        "date": current.date.isoformat(),
        "close": round(current.close, 2),
        "reference_high": round(current.reference_high, 2),
        "drawdown_pct": round(current.drawdown * 100, 2),
        "ma60": round(current.ma60, 2) if current.ma60 is not None else None,
        "ma200": round(current.ma200, 2) if current.ma200 is not None else None,
        "rsi14": round(current.rsi14, 1) if current.rsi14 is not None else None,
        "vix": round(vix_latest[1], 2) if vix_latest is not None else None,
        "vix_date": vix_latest[0].isoformat() if vix_latest is not None else None,
        "signals": [name for name, _ in signals],
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


def send_email(message: str, market: MarketConfig = MARKETS["ndx"]) -> bool:
    """通过 SMTP 发送邮件；未配置完整 SMTP Secrets 时跳过并返回 False。"""
    host = os.environ.get("SMTP_HOST", "").strip()
    username = os.environ.get("SMTP_USERNAME", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "").strip()
    recipient = os.environ.get("EMAIL_TO", "").strip()
    if not all((host, username, password, recipient)):
        return False

    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError as exc:
        raise RuntimeError("SMTP_PORT 必须是数字") from exc

    sender = os.environ.get("EMAIL_FROM", "").strip() or username
    subject = f"{market.short_name} {market.display_name}加仓提醒"
    email = EmailMessage()
    email["From"] = formataddr((f"{market.short_name} {market.display_name}加仓提醒", sender))
    email["To"] = recipient
    email["Subject"] = subject
    email.set_content(message)

    use_ssl = os.environ.get("SMTP_USE_SSL", "false").strip().lower() in {"1", "true", "yes"}
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=ssl.create_default_context()) as smtp:
            smtp.login(username, password)
            smtp.send_message(email)
        return True

    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
        smtp.login(username, password)
        smtp.send_message(email)
    return True


def main() -> int:
    try:
        market_key = os.environ.get("MARKET", "ndx").strip().lower()
        market = MARKETS.get(market_key)
        if market is None:
            raise RuntimeError(
                f"MARKET 必须是 ndx 或 sp500，当前值为 {market_key!r}"
            )

        if os.environ.get("TEST_NOTIFICATION", "").strip().lower() in {"1", "true", "yes"}:
            message = (
                f"📉 {market.short_name} {market.display_name}加仓提醒\n"
                "━━━━━━━━━━━━━━\n"
                f"🕒 北京时间：{dt.datetime.now(dt.timezone(dt.timedelta(hours=8))):%Y-%m-%d %H:%M:%S}\n"
                "🧪 这是测试通知，不代表当前已触发加仓档位。\n"
                "📧 这是邮件通知测试。\n"
                "📡 后续只有达到策略信号时才会发送加仓提醒。"
            )
            sent = send_email(message, market)
            print("TEST_NOTIFICATION_SENT" if sent else "SKIPPED_MISSING_SMTP")
            return 0

        rows = fetch_market(market)
        metrics = build_metrics(rows)
        current = metrics[-1]
        if current is None:
            raise RuntimeError("当前没有可用指标")
        vix_latest = fetch_vix()
        signals = find_signals(metrics)
        extra = []
        if current.ma200 is not None:
            extra.append(f"ma200={current.ma200:.2f}")
        if current.rsi14 is not None:
            extra.append(f"rsi14={current.rsi14:.1f}")
        if vix_latest is not None:
            extra.append(f"vix={vix_latest[1]:.2f}")
        extra_str = (" " + " ".join(extra)) if extra else ""
        print(
            f"{market.short_name} {current.date} close={current.close:.2f} "
            f"reference_high={current.reference_high:.2f} "
            f"drawdown={current.drawdown * 100:.2f}%{extra_str}"
        )
        snapshot_dir = os.environ.get("SNAPSHOT_DIR", "").strip()
        if snapshot_dir:
            write_snapshot(current, signals, market, vix_latest=vix_latest, snapshot_dir=snapshot_dir)
        if not signals:
            print("NO_SIGNAL")
            return 0
        message = format_message(current, signals, market, vix_latest=vix_latest)
        print(message)
        sent = send_email(message, market)
        print("NOTIFICATION_SENT" if sent else "SKIPPED_MISSING_SMTP")
        return 0
    except Exception as exc:  # noqa: BLE001 - Actions 日志需要给出清晰错误
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

