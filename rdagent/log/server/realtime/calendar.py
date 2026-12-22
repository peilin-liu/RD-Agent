"""A-share trading calendar session detection, continuity verification, and dominant quote-clock resolution."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time as dt_time
import logging
from typing import Any
from zoneinfo import ZoneInfo

from rdagent.log.server.realtime.models import (
    RealtimeDataContinuityError,
    RealtimeDataError,
    RealtimeDataIntegrityError,
    SymbolDiskBaseline,
    tdx_recoverable_errors,
)

logger = logging.getLogger(__name__)

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def parse_quote_clock(clock_str: str | None) -> dt_time | None:
    """Parse ``'HH:MM:SS'`` (or ISO time string) into ``datetime.time`` without wall-clock fallback."""
    if not clock_str:
        return None
    s = clock_str.strip()
    if not s:
        return None
    try:
        return dt_time.fromisoformat(s)
    except ValueError:
        parts = s.split(":")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            sec = int(float(parts[2])) if len(parts) >= 3 else 0
            try:
                return dt_time(int(parts[0]), int(parts[1]), min(59, max(0, sec)))
            except ValueError:
                return None
        return None


def resolve_dominant_session_quote_time(
    equity_quote_times: list[dt_time],
    fallback_clock: str | None = None,
) -> dt_time:
    """Resolve authoritative market session clock from equity snapshots while rejecting isolated outliers.

    Prevents a single rogue ``15:00:00`` residual timestamp mixed into a ``10:00:00`` morning batch
    from inflating ``elapsed_trading_minutes`` from 30 mins to 240 mins (8x index volume_ratio distortion).
    """
    valid = [qt for qt in equity_quote_times if isinstance(qt, dt_time) and dt_time(9, 15) <= qt <= dt_time(16, 0)]
    if not valid:
        parsed_fb = parse_quote_clock(fallback_clock)
        if parsed_fb is not None and dt_time(9, 15) <= parsed_fb <= dt_time(16, 0):
            return parsed_fb
        raise RealtimeDataIntegrityError("实时行情缺少有效报价时间戳，拒绝退化为本机时间计算量比")

    if len(valid) == 1:
        return valid[0]

    mins_sorted = sorted(qt.hour * 60 + qt.minute for qt in valid)
    med_m = mins_sorted[len(mins_sorted) // 2]
    counts = Counter(qt.hour * 60 + qt.minute for qt in valid)
    # Modal minute; tie-break by proximity to median minute, then later minute within active cluster
    mode_m = max(counts.keys(), key=lambda m: (counts[m], -abs(m - med_m), m))
    anchor_m = max(mode_m, med_m) if abs(mode_m - med_m) <= 30 else med_m

    inliers = [
        qt
        for qt in valid
        if (anchor_m - 180) <= (qt.hour * 60 + qt.minute) <= (anchor_m + 15)
    ]
    if len(valid) >= 4 and (len(inliers) / len(valid)) < 0.70:
        raise RealtimeDataIntegrityError(
            f"实时行情快照存在严重跨时段报价混用 (主簇占比 {len(inliers)}/{len(valid)})，拒绝计算失真量比。"
        )
    return max(inliers) if inliers else max(valid)


def elapsed_trading_minutes(
    q_time: dt_time | None,
    *,
    allow_wall_clock_fallback: bool = False,
) -> float:
    """Compute elapsed A-share continuous trading minutes in ``(0, 240]`` from quote timestamp.

    By default ``q_time=None`` raises ``RealtimeDataIntegrityError`` instead of silently
    falling back to local machine wall clock.
    """
    if q_time is None:
        if not allow_wall_clock_fallback:
            raise RealtimeDataIntegrityError("实时行情缺少有效报价时间戳，拒绝退化为本机时间计算量比")
        q_time = datetime.now(SHANGHAI_TZ).time()
    mins = q_time.hour * 60 + q_time.minute + q_time.second / 60.0
    t_0930 = 9 * 60 + 30
    t_1130 = 11 * 60 + 30
    t_1300 = 13 * 60
    t_1500 = 15 * 60
    if mins <= t_0930:
        return 1.0
    if mins <= t_1130:
        return max(1.0, mins - t_0930)
    if mins <= t_1300:
        return 120.0
    if mins < t_1500:
        return 120.0 + (mins - t_1300)
    return 240.0


def _fetch_exchange_calendar_dates(client, count: int = 60) -> list[str]:
    """Fetch authoritative sorted exchange trading dates from ``sh000001`` (fallback ``sz399001``) daily bars."""
    recoverable = tdx_recoverable_errors()
    errors: list[str] = []
    for idx_code in ("sh000001", "sz399001"):
        try:
            bar_resp = client.bars.get(idx_code, period="day", count=count)
            bars = getattr(bar_resp, "bars", None) if bar_resp is not None else None
            if bars:
                dates = sorted({b.time.date().isoformat() for b in bars if getattr(b, "time", None) is not None})
                if dates:
                    return dates
            errors.append(f"{idx_code}=empty")
        except RealtimeDataError:
            raise
        except recoverable as exc:
            errors.append(f"{idx_code}={exc}")
            logger.warning("TDX %s daily bar calendar probe failed: %s", idx_code, exc)

    raise RuntimeError(
        f"无法从通达信主站获取基准指数日线以确认真实交易日历 ({'; '.join(errors)})"
    )


def verify_trading_day_continuity(
    client,
    *,
    disk_last_date: str,
    trade_date: str,
    tdx_trade_dates: list[str],
) -> None:
    """Ensure zero missing intermediate trading days exist between ``disk_last_date`` and ``trade_date``.

    Per design mandate, real-time overlay never backfills missing historical sessions;
    authoritative persisted data must be updated via the offline daily pipeline first.
    """
    if trade_date <= disk_last_date:
        return
    if not disk_last_date:
        raise RealtimeDataContinuityError(
            "本地 Qlib 正式数据交易日历为空，请先运行离线数据日更脚本初始化正式数据。"
        )

    cal_dates = list(tdx_trade_dates)
    if not cal_dates or cal_dates[0] > disk_last_date:
        cal_dates = _fetch_exchange_calendar_dates(client, count=250)

    if not cal_dates or cal_dates[0] > disk_last_date:
        raise RealtimeDataContinuityError(
            f"本地 Qlib 正式数据最后交易日为 {disk_last_date}，落后当前实时交易日 {trade_date} 超过 {len(cal_dates)} 个交易日。"
            "实时行情不插手正式历史数据补齐，请先运行离线数据日更脚本。"
        )

    missing_days = [d for d in cal_dates if disk_last_date < d < trade_date]
    if missing_days:
        preview = ", ".join(missing_days[:10])
        if len(missing_days) > 10:
            preview += f" 等共 {len(missing_days)} 个交易日"
        raise RealtimeDataContinuityError(
            f"本地 Qlib 正式数据最后交易日为 {disk_last_date}，与当前实时交易日 {trade_date} 之间缺失历史交易日 [{preview}]。"
            "实时行情不插手正式数据维护，请先运行离线数据日更脚本补齐落盘数据。"
        )


def _is_tdx_preopen_auction_session(
    client,
    *,
    hb_date: date,
    bar_last_date: str,
    disk_last_date: str,
    sample_snaps: dict[str, Any],
    baselines: dict[str, SymbolDiskBaseline],
) -> bool:
    """Confirm via TDX whether ``hb_date`` (> ``bar_last_date``) is an active [09:25, 09:32) trading session."""
    if hb_date.weekday() >= 5:
        return False

    # 1. Authoritative eltdx native market-date context when running against a real TdxClient
    try:
        from eltdx.client import TdxClient
        from eltdx.helpers.shortline import _resolve_market_date_context

        if isinstance(client, TdxClient):
            ctx = _resolve_market_date_context(client)
            if ctx.ready and ctx.target_trade_date == hb_date:
                return True
    except Exception:
        pass

    # 2. Protocol-level verification from [09:25, 09:32) live call-auction snapshots
    matched_new_session = 0
    for check_sym in ("000001.SZ", "600519.SH", "600109.SH"):
        snap = sample_snaps.get(check_sym)
        if snap is None or float(getattr(snap, "open_price", 0.0) or 0.0) <= 0.0 or int(getattr(snap, "total_hand", 0) or 0) <= 0:
            continue
        qt = getattr(snap, "quote_time", None)
        if not (isinstance(qt, dt_time) and dt_time(9, 25) <= qt < dt_time(9, 32)):
            continue
        bl = baselines.get(check_sym)
        if bar_last_date == disk_last_date and bl is not None and bl.last_factor > 0:
            disk_nom_close = bl.last_close_qlib / bl.last_factor
            if abs(float(snap.pre_close_price) - disk_nom_close) <= 0.02:
                matched_new_session += 1
        else:
            # Even when disk_last_date < bar_last_date (e.g. local missed Friday and today is Monday 09:26),
            # live [09:25, 09:32) auction ticks confirm Monday IS today's session so continuity check catches Friday!
            matched_new_session += 1
    return matched_new_session >= 2


def detect_tdx_trade_date(
    client,
    disk_last_date: str,
    sample_snaps: dict[str, Any],
    baselines: dict[str, SymbolDiskBaseline],
) -> tuple[str, str]:
    """Determine authoritative TDX current session date, enforce trading-day prerequisite, and verify continuity.

    Core invariants:
      1. Authoritative index daily bars (``sh000001`` / ``sz399001``) MUST succeed; never fall back to heartbeat date.
      2. Today (``hb.server_date``) MUST be confirmed by TDX as an active trading day (either ``bar_last_date == server_date``
         or confirmed ``[09:25, 09:32)`` call auction on ``server_date``).
         - On non-trading days (weekends/holidays) or pre-auction ``< 09:25``:
           * If ``disk_last_date >= bar_last_date``, returns ``bar_last_date`` (triggering ``up_to_date=True``).
           * If ``disk_last_date < bar_last_date``, raises ``RealtimeDataContinuityError`` (refusing to treat a past
             closed session as today's real-time data or assign Monday's auction quotes to a missed Friday!).
      3. Once today's ``trade_date`` is confirmed, ``verify_trading_day_continuity`` ensures zero missing
         intermediate trading days exist between ``disk_last_date`` and ``trade_date``.
    """
    tdx_trade_dates = _fetch_exchange_calendar_dates(client, count=60)
    bar_last_date = tdx_trade_dates[-1]

    sample_qts = [
        getattr(snap, "quote_time", None)
        for sym_k, snap in sample_snaps.items()
        if not (baselines.get(sym_k) is not None and baselines[sym_k].is_index)
        and isinstance(getattr(snap, "quote_time", None), dt_time)
        and dt_time(9, 15) <= getattr(snap, "quote_time") <= dt_time(16, 0)
    ]
    latest_clock = resolve_dominant_session_quote_time(sample_qts).strftime("%H:%M:%S") if sample_qts else ""

    recoverable = tdx_recoverable_errors()
    hb_date: date | None = None
    try:
        hb = client.session.heartbeat()
        srv_d = getattr(hb, "server_date", None)
        if isinstance(srv_d, date):
            hb_date = srv_d
    except RealtimeDataError:
        raise
    except recoverable as exc:
        logger.debug("TDX session heartbeat probe failed after bar date %s: %s", bar_last_date, exc)

    if hb_date is not None:
        hb_str = hb_date.isoformat()
        if hb_str > bar_last_date:
            # Server date is ahead of the last daily bar: either [09:25, 09:32) call auction on a new trading day,
            # OR today is a non-trading day (weekend / holiday) or pre-09:25 before today's session opens!
            if _is_tdx_preopen_auction_session(
                client,
                hb_date=hb_date,
                bar_last_date=bar_last_date,
                disk_last_date=disk_last_date,
                sample_snaps=sample_snaps,
                baselines=baselines,
            ):
                verify_trading_day_continuity(
                    client,
                    disk_last_date=disk_last_date,
                    trade_date=hb_str,
                    tdx_trade_dates=tdx_trade_dates,
                )
                return hb_str, latest_clock

            # Today is NOT an active trading session on TDX!
            if disk_last_date and bar_last_date > disk_last_date:
                raise RealtimeDataContinuityError(
                    f"通达信确认当前日期 {hb_str} 非交易日（或当日 09:25 集合竞价尚未开启），"
                    f"且本地正式数据最后交易日 {disk_last_date} 落后于最近已收盘交易日 {bar_last_date}。"
                    "实时行情仅在交易日盘中运行且不插手正式数据补齐，请先运行离线数据日更脚本。"
                )
            return bar_last_date, latest_clock

    # hb_date == bar_last_date (today IS a confirmed TDX trading day with active daily bar)
    # or hb_date unavailable in unit-test mock without server_date:
    if bar_last_date > disk_last_date:
        verify_trading_day_continuity(
            client,
            disk_last_date=disk_last_date,
            trade_date=bar_last_date,
            tdx_trade_dates=tdx_trade_dates,
        )
    return bar_last_date, latest_clock
