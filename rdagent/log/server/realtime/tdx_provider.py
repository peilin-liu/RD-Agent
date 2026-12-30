"""Tongdaxin (TDX) domestic server rotation, manual probing, quote snapshots, live fundamentals, and 1m bars."""

from __future__ import annotations

import atexit
from collections import OrderedDict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dt_time
import gzip
import json
import logging
import math
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from rdagent.log.server.realtime.calendar import (
    SHANGHAI_TZ,
    detect_tdx_trade_date,
    elapsed_trading_minutes,
)
from rdagent.log.server.realtime.models import (
    DiskBaselineSnapshot,
    RealtimeDataError,
    RealtimeDataIntegrityError,
    TDXBatchFetchResult,
    TDXShareCapitalRecord,
    tdx_recoverable_errors,
)

logger = logging.getLogger(__name__)

# Curated Mainland China domestic broker 7709 servers (excluding HK/Macau/overseas/futures).
_BUILTIN_DOMESTIC_BROKER_HOSTS: tuple[tuple[str, str, int], ...] = (
    ("长城国瑞电信1", "218.85.139.19", 7709),
    ("长城国瑞电信2", "218.85.139.20", 7709),
    ("长城国瑞网通", "58.23.131.163", 7709),
    ("上证云成都电信一", "218.6.170.47", 7709),
    ("上证云北京联通一", "123.125.108.14", 7709),
    ("上海电信主站Z1", "180.153.18.170", 7709),
    ("上海电信主站Z2", "180.153.18.171", 7709),
    ("北京联通主站Z1", "202.108.253.130", 7709),
    ("北京联通主站Z2", "202.108.253.131", 7709),
    ("杭州电信主站J1", "60.191.117.167", 7709),
    ("杭州电信主站J2", "115.238.56.198", 7709),
    ("杭州电信主站J3", "218.75.126.9", 7709),
    ("杭州电信主站J4", "115.238.90.165", 7709),
    ("杭州联通主站J1", "124.160.88.183", 7709),
    ("杭州联通主站J2", "60.12.136.250", 7709),
    ("杭州华数主站J1", "218.108.98.244", 7709),
    ("杭州华数主站J2", "218.108.47.69", 7709),
    ("义乌移动主站J1", "223.94.89.115", 7709),
    ("青岛联通主站W1", "218.57.11.101", 7709),
    ("青岛电信主站W1", "58.58.33.123", 7709),
    ("深圳电信主站Z1", "14.17.75.71", 7709),
    ("云行情上海电信Z1", "114.80.63.12", 7709),
    ("云行情上海电信Z2", "114.80.63.35", 7709),
    ("上海电信主站Z3", "180.153.39.51", 7709),
    ("招商证券深圳行情", "119.147.212.81", 7709),
    ("华泰证券南京电信", "221.231.141.60", 7709),
    ("华泰证券上海电信", "101.227.73.20", 7709),
    ("华泰证券上海电信二", "101.227.77.254", 7709),
    ("华泰证券深圳电信", "14.215.128.18", 7709),
    ("华泰证券武汉电信", "59.173.18.140", 7709),
    ("华泰证券天津联通", "60.28.23.80", 7709),
    ("华泰证券沈阳联通", "218.60.29.136", 7709),
    ("华泰证券南京联通", "122.192.35.44", 7709),
    ("安信1", "112.95.140.74", 7709),
    ("安信2", "112.95.140.92", 7709),
    ("安信3", "112.95.140.93", 7709),
    ("安信4", "114.80.149.19", 7709),
    ("安信5", "114.80.149.21", 7709),
    ("安信6", "114.80.149.22", 7709),
    ("安信7", "114.80.149.91", 7709),
    ("安信8", "114.80.149.92", 7709),
    ("安信9", "121.14.104.60", 7709),
    ("安信10", "121.14.104.66", 7709),
    ("安信11", "123.126.133.13", 7709),
    ("安信12", "123.126.133.14", 7709),
    ("安信13", "123.126.133.21", 7709),
    ("安信14", "211.139.150.61", 7709),
    ("广发1", "119.29.19.242", 7709),
    ("广发2", "123.138.29.107", 7709),
    ("广发3", "123.138.29.108", 7709),
    ("广发4", "124.232.142.29", 7709),
    ("广发5", "183.57.72.11", 7709),
    ("广发6", "183.57.72.12", 7709),
    ("广发7", "183.57.72.13", 7709),
    ("广发8", "183.57.72.15", 7709),
    ("广发9", "183.57.72.21", 7709),
    ("广发10", "183.57.72.22", 7709),
    ("广发11", "183.57.72.23", 7709),
    ("广发12", "183.57.72.24", 7709),
    ("广发13", "183.60.224.177", 7709),
    ("广发14", "183.60.224.178", 7709),
    ("国泰君安1", "113.105.92.100", 7709),
    ("国泰君安2", "113.105.92.101", 7709),
    ("国泰君安3", "113.105.92.102", 7709),
    ("国泰君安4", "113.105.92.103", 7709),
    ("国泰君安5", "113.105.92.104", 7709),
    ("国泰君安6", "113.105.92.99", 7709),
    ("国信1", "182.131.3.252", 7709),
    ("国信2", "183.60.224.11", 7709),
    ("国信3", "58.210.106.91", 7709),
    ("国信4", "58.63.254.216", 7709),
    ("国信5", "58.63.254.219", 7709),
    ("国信6", "58.63.254.247", 7709),
    ("海通1", "123.125.108.90", 7709),
    ("海通2", "175.6.5.153", 7709),
    ("海通3", "182.118.47.151", 7709),
    ("海通4", "182.131.3.245", 7709),
    ("海通5", "202.100.166.27", 7709),
    ("海通6", "222.161.249.156", 7709),
    ("海通7", "42.123.69.62", 7709),
    ("海通8", "58.63.254.191", 7709),
    ("海通9", "58.63.254.217", 7709),
    ("华林1", "120.55.172.97", 7709),
    ("华林2", "139.217.20.27", 7709),
    ("华林3", "202.100.166.21", 7709),
    ("华林4", "202.96.138.90", 7709),
    ("华林5", "218.106.92.182", 7709),
    ("华林6", "218.106.92.183", 7709),
    ("华林7", "220.178.55.71", 7709),
    ("华林8", "220.178.55.86", 7709),
)

_EXCLUDED_HOST_KEYWORDS = ("港澳", "海外", "国际", "美国", "美股", "港股", "期货", "期权", "扩展", "HK", "US")

DEFAULT_TDX_SERVERS_CACHE_PATH = Path.home() / ".rd-agent" / "tdx_servers.json"

_EXCHANGE_TO_MARKET_ID = {"sz": 0, "sh": 1, "bj": 2}


def parse_tdx_connect_cfg_entries(path: Path) -> list[tuple[str, str]]:
    """Parse ``(name, 'ip:port')`` domestic 7709 entries from a Tongdaxin ``connect.cfg``."""
    if not path.is_file():
        return []
    raw_bytes = path.read_bytes()
    text = None
    for enc in ("gb18030", "utf-8-sig", "utf-8"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        logger.warning("Unable to decode Tongdaxin connect.cfg file: %s", path)
        return []

    in_hq = False
    names: dict[str, str] = {}
    ips: dict[str, str] = {}
    ports: dict[str, int] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith((";", "#")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_hq = line[1:-1].strip().upper() == "HQHOST"
            continue
        if not in_hq or "=" not in line:
            continue
        k, v = [part.strip() for part in line.split("=", 1)]
        ku = k.upper()
        m_name = re.match(r"^HOSTNAME(\d+)$", ku)
        if m_name:
            names[m_name.group(1)] = v
            continue
        m_ip = re.match(r"^IPADDRESS(\d+)$", ku)
        if m_ip:
            ips[m_ip.group(1)] = v
            continue
        m_port = re.match(r"^PORT(\d+)$", ku)
        if m_port and v.isdigit():
            ports[m_port.group(1)] = int(v)

    entries: list[tuple[str, str]] = []
    for idx in sorted(ips.keys()):
        ip = ips[idx].strip()
        if not ip:
            continue
        port = ports.get(idx, 7709)
        if port != 7709:
            continue
        hname = names.get(idx, "").strip()
        if any(kw.lower() in hname.lower() for kw in _EXCLUDED_HOST_KEYWORDS):
            continue
        entries.append((hname or f"本地配置主站 {idx}", f"{ip}:{port}"))
    return entries


def parse_tdx_connect_cfg(path: Path) -> list[str]:
    """Parse ``[HQHOST]`` domestic 7709 servers from a Tongdaxin ``connect.cfg`` file."""
    return [host for _, host in parse_tdx_connect_cfg_entries(path)]


class TDXServerRotator:
    """Rotates across domestic Tongdaxin 7709 servers with warm persistent client & intraday caches."""

    def __init__(
        self,
        health_ttl: float = 1800.0,
        window_size: int = 20,
        cache_path: Path | None = None,
        max_pooled_clients: int = 24,
        client_idle_ttl: float = 1800.0,
    ) -> None:
        self.health_ttl = health_ttl
        self.window_size = window_size
        self.cache_path = cache_path or DEFAULT_TDX_SERVERS_CACHE_PATH
        self.max_pooled_clients = max(4, int(max_pooled_clients))
        self.client_idle_ttl = float(client_idle_ttl)
        self._lock = threading.Lock()
        self._healthy_hosts: list[str] = []
        self._server_records: list[dict[str, Any]] = []
        self._probed_at_str: str = ""
        self._total_candidates: int = 0
        self._unreachable_count: int = 0
        self._source_mode: str = "uninitialized"
        self._last_probe_at: float = 0.0
        self._cursor: int = 0
        self._cooldown_until: dict[str, float] = {}
        self._live_codes_cache: set[str] = set()
        self._vol_ratio_base_cache: dict[str, float] = {}
        self._security_rows_cache: tuple[Any, ...] = ()
        self._live_codes_at: float = 0.0
        self._daily_shares_date: str = ""
        self._daily_shares_cache: dict[str, TDXShareCapitalRecord] = {}
        self._intraday_1m_date: str = ""
        self._intraday_1m_cache: dict[str, list[tuple[Any, float, float]]] = {}
        self._intraday_1m_fetched_el: dict[str, float] = {}
        self._client_pool_lock = threading.Lock()
        self._client_pool: OrderedDict[str, tuple[Any, int, float]] = OrderedDict()

    def seed_client_decimals(self, client: Any, rows: Iterable[Any] | None = None) -> bool:
        """Pre-seed ``TdxClient`` ``0x044d`` decimal cache in memory to avoid 14x redundant code-table downloads."""
        src_rows = tuple(rows) if rows is not None else None
        if src_rows is None:
            now = time.monotonic()
            with self._lock:
                if self._security_rows_cache and (now - self._live_codes_at) < self.health_ttl:
                    src_rows = self._security_rows_cache
        if not src_rows:
            return False
        try:
            dec_markets = getattr(client, "_decimal_markets", None)
            if isinstance(dec_markets, set) and {"sh", "sz", "bj"}.issubset(dec_markets):
                return True
            cache_fn = getattr(client, "_cache_security_rows", None)
            if callable(cache_fn) and isinstance(dec_markets, set):
                cache_fn(list(src_rows))
                dec_markets.update({"sh", "sz", "bj"})
                return True
        except Exception:
            pass
        return False

    def acquire_host_client(
        self,
        host_addr: str,
        *,
        connections_per_server: int = 3,
        timeout: float = 2.0,
        force_new: bool = False,
    ) -> tuple[Any, bool]:
        """Acquire a warm persistent ``TdxClient`` for ``host_addr`` (creating & connecting one on cache miss)."""
        from eltdx import TdxClient

        req_conns = max(1, int(connections_per_server))
        now = time.monotonic()
        stale_to_close: list[Any] = []

        with self._client_pool_lock:
            for h_key in list(self._client_pool.keys()):
                cli_old, _, last_ts = self._client_pool[h_key]
                if (now - last_ts) >= self.client_idle_ttl:
                    self._client_pool.pop(h_key, None)
                    stale_to_close.append(cli_old)

            if not force_new and host_addr in self._client_pool:
                cli_cached, cur_conns, _ = self._client_pool[host_addr]
                if cur_conns >= req_conns:
                    self._client_pool.move_to_end(host_addr)
                    self._client_pool[host_addr] = (cli_cached, cur_conns, now)
                    for c_old in stale_to_close:
                        _safe_close_client(c_old)
                    self.seed_client_decimals(cli_cached)
                    return cli_cached, True
                self._client_pool.pop(host_addr, None)
                stale_to_close.append(cli_cached)
            elif force_new and host_addr in self._client_pool:
                cli_evicted, _, _ = self._client_pool.pop(host_addr)
                stale_to_close.append(cli_evicted)

        for c_old in stale_to_close:
            _safe_close_client(c_old)

        new_cli = TdxClient.from_hosts(
            [host_addr],
            server_count=1,
            connections_per_server=req_conns,
            connect_concurrency=req_conns,
            connect_concurrency_per_host=req_conns,
            probe_hosts=False,
            heartbeat_interval=25.0,
            timeout=timeout,
        )
        try:
            new_cli.connect()
            self.seed_client_decimals(new_cli)
        except BaseException:
            _safe_close_client(new_cli)
            raise

        evicted_lru: list[Any] = []
        with self._client_pool_lock:
            existing = self._client_pool.pop(host_addr, None)
            if existing is not None:
                evicted_lru.append(existing[0])
            self._client_pool[host_addr] = (new_cli, req_conns, time.monotonic())
            while len(self._client_pool) > self.max_pooled_clients:
                _, (lru_cli, _, _) = self._client_pool.popitem(last=False)
                evicted_lru.append(lru_cli)

        for c_lru in evicted_lru:
            _safe_close_client(c_lru)
        return new_cli, False

    def evict_host_client(self, host_addr: str) -> None:
        """Remove and close a cached ``TdxClient`` for ``host_addr`` if present."""
        victim = None
        with self._client_pool_lock:
            entry = self._client_pool.pop(host_addr, None)
            if entry is not None:
                victim = entry[0]
        if victim is not None:
            _safe_close_client(victim)

    def close_all_clients(self) -> None:
        """Close all persistent ``TdxClient`` instances held in this rotator's pool."""
        with self._client_pool_lock:
            victims = [entry[0] for entry in self._client_pool.values()]
            self._client_pool.clear()
        for cli in victims:
            _safe_close_client(cli)

    def filter_live_codes_with_vol_base(
        self,
        client,
        candidate_codes: list[str],
    ) -> tuple[list[str], dict[str, float]]:
        """Filter ``candidate_codes`` against TDX's active ``0x044e`` market table and return 5d ``volume_ratio_base``."""
        now = time.monotonic()
        with self._lock:
            has_cache = bool(self._live_codes_cache) and (now - self._live_codes_at) < self.health_ttl
            cached_codes = set(self._live_codes_cache) if has_cache else None
            cached_vbase = dict(self._vol_ratio_base_cache) if has_cache else {}
            cached_rows = self._security_rows_cache if has_cache else ()

        if cached_codes is None:
            rows = tuple(client.codes.all_markets() or ())
            live: set[str] = set()
            vbase: dict[str, float] = {}
            for r in rows:
                fc = getattr(r, "full_code", None)
                if not fc:
                    continue
                fc_l = str(fc).lower()
                live.add(fc_l)
                vb = getattr(r, "volume_ratio_base", None)
                if vb is not None and math.isfinite(float(vb)) and float(vb) > 0.0:
                    vbase[fc_l] = float(vb)
            if live:
                with self._lock:
                    self._live_codes_cache = live
                    self._vol_ratio_base_cache = vbase
                    self._security_rows_cache = rows
                    self._live_codes_at = time.monotonic()
                cached_codes = live
                cached_vbase = vbase
                cached_rows = rows

        if cached_rows:
            self.seed_client_decimals(client, cached_rows)

        if not cached_codes:
            return candidate_codes, cached_vbase
        return [c for c in candidate_codes if c in cached_codes], cached_vbase

    def filter_live_codes(self, client, candidate_codes: list[str]) -> list[str]:
        """Filter ``candidate_codes`` against TDX's active market code tables (cached 30 min)."""
        filtered, _ = self.filter_live_codes_with_vol_base(client, candidate_codes)
        return filtered

    def get_cached_daily_shares(self, trade_date: str) -> dict[str, TDXShareCapitalRecord]:
        """Return a shallow copy of verified TDX daily share capital cached for ``trade_date``."""
        with self._lock:
            if self._daily_shares_date != trade_date:
                return {}
            return dict(self._daily_shares_cache)

    def put_cached_daily_shares(self, trade_date: str, entries: dict[str, TDXShareCapitalRecord]) -> None:
        """Cache ONLY complete, strictly positive share-capital records so transient upstream NaNs never poison retries."""
        if not trade_date or not entries:
            return
        valid_only = {sym: rec for sym, rec in entries.items() if rec.is_cacheable_valid}
        if not valid_only:
            return
        with self._lock:
            if self._daily_shares_date != trade_date:
                self._daily_shares_date = trade_date
                self._daily_shares_cache = valid_only
            else:
                self._daily_shares_cache.update(valid_only)

    def get_cached_intraday_1m(
        self,
        trade_date: str,
        symbols: Iterable[str],
    ) -> tuple[dict[str, list[tuple[Any, float, float]]], dict[str, float]]:
        """Return cached same-day 1-minute bars and their last fetched ``session_el_mins`` for ``trade_date``."""
        with self._lock:
            if self._intraday_1m_date != trade_date or not self._intraday_1m_cache:
                return {}, {}
            out: dict[str, list[tuple[Any, float, float]]] = {}
            fetched_el: dict[str, float] = {}
            for sym in symbols:
                su = sym.upper()
                pts = self._intraday_1m_cache.get(su)
                if pts:
                    out[su] = list(pts)
                    fetched_el[su] = self._intraday_1m_fetched_el.get(su, 0.0)
            return out, fetched_el

    def merge_cached_intraday_1m(
        self,
        trade_date: str,
        updates: dict[str, list[tuple[Any, float, float]]],
        *,
        session_el_mins: float = 0.0,
    ) -> dict[str, list[tuple[Any, float, float]]]:
        """Merge incremental same-day 1-minute bars by exact timestamp so finalized minutes overwrite partial bars."""
        if not trade_date or not updates:
            return {}
        merged_snapshot: dict[str, list[tuple[Any, float, float]]] = {}
        with self._lock:
            if self._intraday_1m_date != trade_date:
                self._intraday_1m_date = trade_date
                self._intraday_1m_cache = {}
                self._intraday_1m_fetched_el = {}
            for sym, new_pts in updates.items():
                if not new_pts:
                    continue
                su = sym.upper()
                prev_pts = self._intraday_1m_cache.get(su)
                if not prev_pts:
                    combined = sorted(new_pts, key=lambda p: p[0])
                else:
                    by_time = {pt[0]: pt for pt in prev_pts}
                    for pt in new_pts:
                        by_time[pt[0]] = pt
                    combined = [by_time[k] for k in sorted(by_time.keys())]
                self._intraday_1m_cache[su] = combined
                if session_el_mins > 0.0:
                    self._intraday_1m_fetched_el[su] = max(
                        self._intraday_1m_fetched_el.get(su, 0.0), float(session_el_mins)
                    )
                merged_snapshot[su] = list(combined)
        return merged_snapshot

    def candidate_catalog(self, extra_hosts: list[str] | None = None) -> list[dict[str, str]]:
        """Return deduplicated domestic candidate server metadata ``[{host, name, source}]``."""
        from eltdx.hosts import DEFAULT_HOSTS, load_money_flow_hosts

        broker_name_by_host = {
            f"{ip}:{port}": name
            for name, ip, port in _BUILTIN_DOMESTIC_BROKER_HOSTS
            if not any(kw.lower() in name.lower() for kw in _EXCLUDED_HOST_KEYWORDS)
        }
        seen: set[str] = set()
        catalog: list[dict[str, str]] = []

        for h in extra_hosts or []:
            hs = h.strip()
            if hs and hs not in seen:
                seen.add(hs)
                catalog.append({"host": hs, "name": broker_name_by_host.get(hs, "自定义主站"), "source": "custom"})

        cfg_paths = [
            Path.home() / ".rd-agent" / "tdx_connect.cfg",
            Path(__file__).resolve().parents[4] / "config" / "tdx_connect.cfg",
        ]
        for p in cfg_paths:
            for hname, hs in parse_tdx_connect_cfg_entries(p):
                if hs not in seen:
                    seen.add(hs)
                    catalog.append({"host": hs, "name": hname, "source": "connect.cfg"})

        for idx, hs in enumerate(DEFAULT_HOSTS, start=1):
            if hs not in seen:
                seen.add(hs)
                catalog.append({
                    "host": hs,
                    "name": broker_name_by_host.get(hs, f"通达信云行情主站 #{idx:02d}"),
                    "source": "eltdx默认池",
                })

        for idx, hs in enumerate(load_money_flow_hosts() or (), start=1):
            if hs not in seen:
                seen.add(hs)
                catalog.append({
                    "host": hs,
                    "name": broker_name_by_host.get(hs, f"通达信高速行情主站 #{idx:02d}"),
                    "source": "eltdx扩展池",
                })

        for name, ip, port in _BUILTIN_DOMESTIC_BROKER_HOSTS:
            if any(kw.lower() in name.lower() for kw in _EXCLUDED_HOST_KEYWORDS):
                continue
            hs = f"{ip}:{port}"
            if hs not in seen:
                seen.add(hs)
                catalog.append({"host": hs, "name": name, "source": "国内券商主站"})

        return catalog

    def candidate_hosts(self, extra_hosts: list[str] | None = None) -> list[str]:
        return [item["host"] for item in self.candidate_catalog(extra_hosts=extra_hosts)]

    def _ensure_loaded_locked(self, extra_hosts: list[str] | None = None) -> list[str]:
        """Load persisted server list from disk or fall back to built-in ``DEFAULT_HOSTS`` without probing."""
        if not self._healthy_hosts:
            loaded = False
            if self.cache_path.is_file():
                try:
                    payload = json.loads(self.cache_path.read_text(encoding="utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("expected JSON object")
                    srv_list = payload.get("servers") or []
                    hosts = [str(s["host"]) for s in srv_list if isinstance(s, dict) and s.get("host")]
                    if hosts:
                        self._healthy_hosts = hosts
                        self._server_records = srv_list
                        self._probed_at_str = str(payload.get("probed_at") or "")
                        self._total_candidates = int(payload.get("total_candidates") or len(hosts))
                        self._unreachable_count = int(payload.get("unreachable_count") or 0)
                        self._source_mode = "persisted_probe"
                        loaded = True
                except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    logger.warning("Ignoring corrupt/unreadable TDX server cache %s: %s", self.cache_path, exc)
                    loaded = False

            if not loaded:
                from eltdx.hosts import DEFAULT_HOSTS, unique_hosts

                cat_by_host = {c["host"]: c for c in self.candidate_catalog(extra_hosts=extra_hosts)}
                default_list = unique_hosts(list(extra_hosts or []) + list(DEFAULT_HOSTS))
                self._healthy_hosts = default_list
                self._server_records = [
                    {
                        "host": h,
                        "name": cat_by_host.get(h, {}).get("name", "通达信国内主站"),
                        "source": cat_by_host.get(h, {}).get("source", "eltdx默认池"),
                        "latency_ms": None,
                        "ok": True,
                    }
                    for h in default_list
                ]
                self._total_candidates = len(cat_by_host)
                self._unreachable_count = 0
                self._source_mode = "builtin_default"

        now = time.monotonic()
        active = [h for h in self._healthy_hosts if self._cooldown_until.get(h, 0.0) <= now]
        if self._server_records and len(active) > max(self.window_size, 18):
            lat_by_host = {
                str(s["host"]): float(s["latency_ms"])
                for s in self._server_records
                if isinstance(s, dict) and s.get("host") and s.get("latency_ms") is not None
            }
            fast_active = [h for h in active if lat_by_host.get(h, 0.0) <= 65.0]
            if len(fast_active) >= max(self.window_size, 18):
                return fast_active
        return active if len(active) >= min(5, len(self._healthy_hosts)) else list(self._healthy_hosts)

    def probe_all_servers(self, extra_hosts: list[str] | None = None) -> dict[str, Any]:
        """Manually probe all candidate domestic TDX 7709 servers and persist to ``cache_path``."""
        from eltdx import TdxClient
        from eltdx.hosts import DEFAULT_HOSTS, probe_hosts

        t0 = time.perf_counter()
        catalog = self.candidate_catalog(extra_hosts=extra_hosts)
        meta_by_host = {item["host"]: item for item in catalog}
        all_candidates = [item["host"] for item in catalog]
        default_set = set(DEFAULT_HOSTS)

        probes = probe_hosts(all_candidates, timeout=1.2, max_workers=min(48, max(1, len(all_candidates))))
        tcp_ok = [p for p in sorted(probes, key=lambda x: x.latency_ms or 9999.0) if p.ok]

        recoverable = tdx_recoverable_errors()
        need_verify = [p.host for p in tcp_ok if p.host not in default_set]
        verified_extra: set[str] = set()
        if need_verify:
            def _verify_054c(host: str) -> str | None:
                try:
                    with TdxClient(host=host, timeout=1.8, probe_hosts=False, heartbeat_interval=None) as cli:
                        snaps = cli.quotes.get_snapshots(["sz000001"], on_missing="skip")
                        if not (snaps and snaps[0].pre_close_price > 0):
                            return None
                        cli.codes.list("sz", start=0, limit=80)
                        cli.codes.list("sh", start=0, limit=80)
                        return host
                except recoverable as exc:
                    logger.debug("TDX 0x054c verification rejected %s: %s", host, exc)
                    return None

            with ThreadPoolExecutor(max_workers=min(24, len(need_verify))) as ex:
                for h in ex.map(_verify_054c, need_verify):
                    if h:
                        verified_extra.add(h)

        records: list[dict[str, Any]] = []
        for p in tcp_ok:
            if p.host in default_set or p.host in verified_extra:
                m = meta_by_host.get(p.host, {})
                records.append({
                    "host": p.host,
                    "name": m.get("name", p.host),
                    "source": m.get("source", "国内主站"),
                    "latency_ms": round(float(p.latency_ms), 2) if p.latency_ms is not None else None,
                    "ok": True,
                })

        if not records:
            raise RuntimeError("未探测到任何可用的国内通达信 7709 行情主站，请检查网络连接")

        probed_at = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S")
        unreachable = max(0, len(all_candidates) - len(records))
        elapsed = round(time.perf_counter() - t0, 3)

        live: set[str] = set()
        vbase: dict[str, float] = {}
        probed_rows: tuple[Any, ...] = ()
        try:
            with TdxClient(
                host=records[0]["host"],
                probe_hosts=False,
                heartbeat_interval=None,
                timeout=4.0,
            ) as cli:
                probed_rows = tuple(cli.codes.all_markets() or ())
                for r in probed_rows:
                    fc = getattr(r, "full_code", None)
                    if fc:
                        fc_l = str(fc).lower()
                        live.add(fc_l)
                        vb = getattr(r, "volume_ratio_base", None)
                        if vb is not None and math.isfinite(float(vb)) and float(vb) > 0.0:
                            vbase[fc_l] = float(vb)
        except recoverable as exc:
            logger.warning("TDX live security code table prewarm failed during probe: %s", exc)

        payload = {
            "probed_at": probed_at,
            "total_candidates": len(all_candidates),
            "healthy_count": len(records),
            "unreachable_count": unreachable,
            "elapsed_sec": elapsed,
            "servers": records,
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_p = self.cache_path.with_suffix(".json.tmp")
        tmp_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_p.replace(self.cache_path)

        self.close_all_clients()
        with self._lock:
            self._healthy_hosts = [r["host"] for r in records]
            self._server_records = records
            self._probed_at_str = probed_at
            self._total_candidates = len(all_candidates)
            self._unreachable_count = unreachable
            self._source_mode = "persisted_probe"
            self._last_probe_at = time.monotonic()
            self._cooldown_until.clear()
            self._cursor = 0
            if live:
                self._live_codes_cache = live
                self._vol_ratio_base_cache = vbase
                self._security_rows_cache = probed_rows
                self._live_codes_at = time.monotonic()

        status = self.get_status()
        status["elapsed_sec"] = elapsed
        return status

    def get_status(self) -> dict[str, Any]:
        """Return current TDX server pool status without triggering network probes."""
        with self._lock:
            self._ensure_loaded_locked()
            now = time.monotonic()
            servers_out = []
            for idx, rec in enumerate(self._server_records):
                h = rec["host"]
                cd_left = max(0.0, self._cooldown_until.get(h, 0.0) - now)
                servers_out.append({
                    "rank": idx + 1,
                    "host": h,
                    "name": rec.get("name") or h,
                    "source": rec.get("source") or "国内主站",
                    "latency_ms": rec.get("latency_ms"),
                    "in_cooldown": cd_left > 0.0,
                    "cooldown_remaining_sec": round(cd_left, 1) if cd_left > 0.0 else 0,
                })
            return {
                "source_mode": self._source_mode,
                "cache_path": str(self.cache_path),
                "cache_exists": self.cache_path.is_file(),
                "probed_at": self._probed_at_str or None,
                "total_candidates": self._total_candidates or len(self.candidate_catalog()),
                "healthy_count": len(self._healthy_hosts),
                "unreachable_count": self._unreachable_count,
                "window_size": self.window_size,
                "cursor": self._cursor,
                "servers": servers_out,
            }

    def next_window(self, extra_hosts: list[str] | None = None, force_probe: bool = False) -> tuple[list[str], int]:
        """Return a rotated slice of healthy domestic servers without network probing."""
        with self._lock:
            active = self._ensure_loaded_locked(extra_hosts=extra_hosts)
            total = len(active)
            win = min(self.window_size, total)
            start = self._cursor % total
            selected = [active[(start + i) % total] for i in range(win)]
            self._cursor = (start + win) % total
            return selected, total

    def mark_cooldown(self, hosts: list[str], seconds: float = 300.0) -> None:
        until = time.monotonic() + seconds
        with self._lock:
            for h in hosts:
                self._cooldown_until[h] = until
        for h in hosts:
            self.evict_host_client(h)


def _safe_close_client(client: Any) -> None:
    try:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception:
        pass


GLOBAL_TDX_ROTATOR = TDXServerRotator()
atexit.register(GLOBAL_TDX_ROTATOR.close_all_clients)


def _to_wan_shares(raw_shares: float | None) -> float:
    if raw_shares is None:
        return float("nan")
    val = float(raw_shares)
    return (val / 1e4) if (math.isfinite(val) and val > 0.0) else float("nan")


def _extract_cached_tdx_valuations(client) -> tuple[dict[str, float], Any]:
    """Extract in-memory ``bps_yuan`` (``FINANCE(34)``) and ``zhb.zip`` stats already loaded by ``daily_share_capital``."""
    bps_by_fc: dict[str, float] = {}
    stats_res = None
    try:
        fin_cache = getattr(client.helpers, "_finance_cache", None) or {}
        for cached_group in fin_cache.values():
            items = cached_group.values() if isinstance(cached_group, dict) else cached_group
            for rec in items or ():
                fc = getattr(rec, "full_code", None)
                bps = getattr(rec, "mei_gu_jing_zi_chan_raw_float", None)
                if fc and bps is not None and math.isfinite(float(bps)):
                    bps_by_fc[str(fc).lower()] = float(bps)
        shortline_svc = getattr(client.helpers, "_shortline", None)
        stats_cache = getattr(shortline_svc, "_stats_cache", None) or {}
        stats_res = stats_cache.get("zhb.zip")
    except Exception:
        pass
    return bps_by_fc, stats_res


def _fetch_daily_shares_on_client(
    client,
    equity_tdx_codes: list[str],
    tdx_to_sym: dict[str, str],
    vol_base_by_fc: dict[str, float] | None = None,
) -> dict[str, TDXShareCapitalRecord]:
    """Fetch authoritative daily share capital, ``PE_TTM``, common-equity ``BPS`` (``PB``), and 5d volume base from TDX."""
    if not equity_tdx_codes:
        return {}
    # Preload zhb.zip with maximum 60KB chunk size on real TdxClient instances (halves sequential file-chunk RTTs)
    try:
        from eltdx.client import TdxClient as _RealTdxClient

        if isinstance(client, _RealTdxClient):
            shortline_svc = getattr(client.helpers, "_shortline", None)
            stats_cache = getattr(shortline_svc, "_stats_cache", None)
            if isinstance(stats_cache, dict) and "zhb.zip" not in stats_cache:
                stats_cache["zhb.zip"] = client.resources.read_stats("zhb.zip", chunk_size=60000)
    except Exception:
        pass

    table = client.helpers.daily_share_capital(equity_tdx_codes)
    bps_by_fc, stats_res = _extract_cached_tdx_valuations(client)
    vbase_map = vol_base_by_fc or {}

    out: dict[str, TDXShareCapitalRecord] = {}
    for row in getattr(table, "rows", ()) or ():
        fc_l = str(row.full_code).lower()
        sym_u = tdx_to_sym.get(fc_l)
        if not sym_u:
            continue

        pe_prev = float("nan")
        if stats_res is not None and len(fc_l) == 8 and fc_l[:2] in _EXCHANGE_TO_MARKET_ID:
            try:
                stat_pair = stats_res.row(_EXCHANGE_TO_MARKET_ID[fc_l[:2]], fc_l[2:])
                stat_row = stat_pair[0] if isinstance(stat_pair, tuple) and stat_pair else None
                raw_pe = getattr(stat_row, "pe_ttm", None)
                if raw_pe is not None and math.isfinite(float(raw_pe)):
                    pe_prev = float(raw_pe)
            except Exception:
                pass

        out[sym_u] = TDXShareCapitalRecord(
            total_share_wan=_to_wan_shares(getattr(row, "total_shares", None)),
            float_share_wan=_to_wan_shares(getattr(row, "circulating_shares", None)),
            free_share_wan=_to_wan_shares(getattr(row, "free_float_shares", None)),
            share_source=str(getattr(row, "share_source", None) or "tdx"),
            pe_ttm_prev=pe_prev,
            bps_yuan=bps_by_fc.get(fc_l, float("nan")),
            vol_ratio_base_hand_per_min=vbase_map.get(fc_l, float("nan")),
        )
    return out


def _filter_reachable_slice_hosts(
    rotator: TDXServerRotator,
    hosts: list[str],
    timeout: float = 0.45,
) -> list[str]:
    """Fast parallel TCP connect check (<=0.45s) preventing eltdx sockets from blocking 63s on dropped SYNs."""
    if not hosts:
        return []

    def _tcp_ok(addr: str) -> tuple[str, bool]:
        if ":" not in addr:
            return addr, False
        ip_s, port_s = addr.rsplit(":", 1)
        try:
            with socket.create_connection((ip_s, int(port_s)), timeout=timeout):
                return addr, True
        except OSError:
            return addr, False

    with ThreadPoolExecutor(max_workers=len(hosts)) as ex:
        checked = list(ex.map(_tcp_ok, hosts))
    alive = [h for h, ok in checked if ok]
    dead = [h for h, ok in checked if not ok]
    if dead and alive:
        rotator.mark_cooldown(dead, seconds=600.0)
    return alive if alive else list(hosts)


def fetch_tdx_snapshots_with_failover(
    *,
    rotator: TDXServerRotator,
    tdx_to_sym: dict[str, str],
    baseline: DiskBaselineSnapshot,
    index_symbols: set[str] | None = None,
    extra_tdx_hosts: list[str] | None = None,
) -> TDXBatchFetchResult:
    """Fetch full-universe snapshots + live TDX share capital/valuation concurrently across warm rotated TDX servers."""
    recoverable = tdx_recoverable_errors()
    tdx_codes = sorted(tdx_to_sym.keys())
    idx_set = {s.upper() for s in (index_symbols or set())}
    last_err: BaseException | None = None

    for attempt in range(2):
        raw_selected_hosts, healthy_total = rotator.next_window(
            extra_hosts=extra_tdx_hosts,
            force_probe=(attempt > 0),
        )
        selected_hosts = _filter_reachable_slice_hosts(rotator, raw_selected_hosts, timeout=0.45)
        snaps_by_sym: dict[str, Any] = {}
        try:
            anchor_host = ""
            anchor_client = None
            trade_date = ""
            quote_clock = ""
            active_tdx_codes: list[str] = []
            equity_tdx_codes: list[str] = []
            active_equity_syms: frozenset[str] = frozenset()
            vol_base_by_fc: dict[str, float] = {}
            shares_by_sym: dict[str, TDXShareCapitalRecord] = {}
            missing_share_codes: list[str] = []
            anchor_err: BaseException | None = None

            for cand_anchor in selected_hosts[: min(4, len(selected_hosts))]:
                for retry_fresh in (False, True):
                    try:
                        cli, was_reused = rotator.acquire_host_client(
                            cand_anchor,
                            connections_per_server=3,
                            timeout=2.5,
                            force_new=retry_fresh,
                        )
                        # Warm 0x044d security table ONCE first so probe_snaps & all worker clients reuse _decimal_cache
                        active_tdx_codes, vol_base_by_fc = rotator.filter_live_codes_with_vol_base(cli, tdx_codes)
                        probe_keys = [c for c in ("sz000001", "sh600519", "sh600109", "sh000300") if c in tdx_to_sym]
                        probe_snaps = {
                            tdx_to_sym[s.full_code]: s
                            for s in cli.quotes.get_snapshots(probe_keys or ["sz000001"], on_missing="skip")
                            if s.full_code in tdx_to_sym
                        }
                        trade_date, quote_clock = detect_tdx_trade_date(
                            cli, baseline.disk_last_date, probe_snaps, baseline.baselines
                        )
                        if trade_date <= baseline.disk_last_date:
                            return TDXBatchFetchResult(
                                trade_date=trade_date,
                                quote_clock=quote_clock,
                                snaps_by_sym={},
                                selected_hosts=selected_hosts,
                                healthy_total=healthy_total,
                                up_to_date=True,
                                shares_by_sym={},
                                active_equity_syms=frozenset(),
                            )

                        equity_tdx_codes = [
                            c
                            for c in active_tdx_codes
                            if tdx_to_sym.get(c, "") not in idx_set
                            and not (
                                baseline.baselines.get(tdx_to_sym.get(c, "")) is not None
                                and baseline.baselines[tdx_to_sym[c]].is_index
                            )
                        ]
                        active_equity_syms = frozenset(tdx_to_sym[c] for c in equity_tdx_codes if c in tdx_to_sym)
                        shares_by_sym = rotator.get_cached_daily_shares(trade_date)
                        missing_share_codes = [c for c in equity_tdx_codes if tdx_to_sym.get(c) not in shares_by_sym]
                        anchor_host = cand_anchor
                        anchor_client = cli
                        anchor_err = None
                        break
                    except RealtimeDataError:
                        raise
                    except recoverable as a_exc:
                        if not retry_fresh and was_reused:
                            rotator.evict_host_client(cand_anchor)
                            continue
                        anchor_err = a_exc
                        logger.debug("TDX anchor host %s failed, trying next in slice: %s", cand_anchor, a_exc)
                        rotator.mark_cooldown([cand_anchor], seconds=600.0)
                        break
                if anchor_host:
                    break

            if not anchor_host or anchor_client is None:
                raise RuntimeError(f"通达信分片锚点主站均连接失败: {anchor_err}") from anchor_err

            # 2. Run daily share-capital fetch on anchor_client IN PARALLEL WITH multi-host snapshot fan-out.
            #    When daily shares are already cached for today, anchor_host joins snapshot_hosts directly!
            if missing_share_codes:
                snapshot_hosts = [h for h in selected_hosts if h != anchor_host] or [anchor_host]
            else:
                snapshot_hosts = list(selected_hosts)

            chunks = [active_tdx_codes[i : i + 80] for i in range(0, len(active_tdx_codes), 80)]
            n_workers = min(len(snapshot_hosts), max(1, len(chunks)))
            host_buckets: list[tuple[str, list[str]]] = [
                (snapshot_hosts[w], [code for ch in chunks[w::n_workers] for code in ch])
                for w in range(n_workers)
            ]

            def _fetch_host_bucket(item: tuple[str, list[str]]) -> tuple[str, list[Any], bool]:
                host_addr, host_codes = item
                if not host_codes:
                    return host_addr, [], True
                for retry_fresh in (False, True):
                    was_reused = False
                    try:
                        h_cli, was_reused = rotator.acquire_host_client(
                            host_addr,
                            connections_per_server=3,
                            timeout=1.8,
                            force_new=retry_fresh,
                        )
                        out_snaps = list(h_cli.quotes.get_snapshots(host_codes, on_missing="skip"))
                        return host_addr, out_snaps, True
                    except recoverable as h_err:
                        if not retry_fresh and was_reused:
                            rotator.evict_host_client(host_addr)
                            continue
                        logger.debug("TDX snapshot worker host %s timed out/closed, cooling down: %s", host_addr, h_err)
                        rotator.mark_cooldown([host_addr], seconds=600.0)
                        return host_addr, [], False
                return host_addr, [], False

            def _fetch_missing_shares() -> dict[str, TDXShareCapitalRecord]:
                for retry_fresh in (False, True):
                    try:
                        sh_cli = (
                            anchor_client
                            if not retry_fresh
                            else rotator.acquire_host_client(
                                anchor_host,
                                connections_per_server=3,
                                timeout=2.5,
                                force_new=True,
                            )[0]
                        )
                        return _fetch_daily_shares_on_client(
                            sh_cli,
                            missing_share_codes,
                            tdx_to_sym,
                            vol_base_by_fc=vol_base_by_fc,
                        )
                    except RealtimeDataError:
                        raise
                    except recoverable as s_exc:
                        try:
                            from eltdx.exceptions import ShortlineIndicatorsNotReadyError, TdxStatsDateError

                            if isinstance(s_exc, (ShortlineIndicatorsNotReadyError, TdxStatsDateError)):
                                raise RealtimeDataIntegrityError(
                                    f"通达信当日实时股本与统计资源尚未就绪 ({s_exc})，拒绝自行推算，请稍后重试。"
                                ) from s_exc
                        except ImportError:
                            pass
                        if not retry_fresh:
                            rotator.evict_host_client(anchor_host)
                            continue
                        rotator.mark_cooldown([anchor_host], seconds=600.0)
                        raise
                return {}

            with ThreadPoolExecutor(max_workers=n_workers + (1 if missing_share_codes else 0)) as ex:
                share_future = ex.submit(_fetch_missing_shares) if missing_share_codes else None
                bucket_results = list(ex.map(_fetch_host_bucket, host_buckets))
                if share_future is not None:
                    fetched_shares = share_future.result()
                    if not fetched_shares:
                        raise RealtimeDataIntegrityError(
                            f"通达信未返回当日 ({trade_date}) 实时股本数据，拒绝使用历史股本推算除权。"
                        )
                    rotator.put_cached_daily_shares(trade_date, fetched_shares)
                    shares_by_sym.update(fetched_shares)

            alive_hosts: list[str] = []
            for host_addr, batch, ok in bucket_results:
                if ok:
                    alive_hosts.append(host_addr)
                for s in batch:
                    sym_u = tdx_to_sym.get(s.full_code)
                    if sym_u:
                        snaps_by_sym[sym_u] = s

            # 3. Re-fetch any codes from dead/omitting hosts across proven-alive hosts in this slice,
            #    then strictly enforce 100% active equity snapshot coverage (never treating omissions as suspensions!).
            missing_all_codes = [c for c in active_tdx_codes if tdx_to_sym.get(c) not in snaps_by_sym]
            if missing_all_codes:
                rescue_hosts = alive_hosts[: min(6, len(alive_hosts))] or [anchor_host]
                r_workers = min(len(rescue_hosts), max(1, (len(missing_all_codes) + 79) // 80))
                rescue_buckets = [
                    (rescue_hosts[w], missing_all_codes[w::r_workers])
                    for w in range(r_workers)
                    if missing_all_codes[w::r_workers]
                ]
                with ThreadPoolExecutor(max_workers=len(rescue_buckets)) as ex:
                    for _, r_batch, _ in ex.map(_fetch_host_bucket, rescue_buckets):
                        for s in r_batch:
                            sym_u = tdx_to_sym.get(s.full_code)
                            if sym_u:
                                snaps_by_sym[sym_u] = s

            still_missing_syms = sorted(
                tdx_to_sym[c] for c in equity_tdx_codes if c in tdx_to_sym and tdx_to_sym[c] not in snaps_by_sym
            )
            if still_missing_syms:
                preview = ", ".join(still_missing_syms[:8])
                raise RealtimeDataIntegrityError(
                    f"通达信行情快照漏报 {len(still_missing_syms)} 只在市股票 ({preview})，"
                    "拒绝将行情漏报当作停牌处理，请重试。"
                )

            used_hosts = list(dict.fromkeys(([anchor_host] if anchor_host else []) + alive_hosts))
            return TDXBatchFetchResult(
                trade_date=trade_date,
                quote_clock=quote_clock,
                snaps_by_sym=snaps_by_sym,
                selected_hosts=used_hosts or [anchor_host],
                healthy_total=healthy_total,
                up_to_date=False,
                shares_by_sym=shares_by_sym,
                active_equity_syms=active_equity_syms,
            )
        except RealtimeDataError:
            raise
        except recoverable as err:
            last_err = err
            logger.warning(
                "TDX snapshot/share batch attempt %d/2 failed on slice %s: %s",
                attempt + 1,
                selected_hosts[:3],
                err,
            )
            rotator.mark_cooldown(selected_hosts[:3], seconds=180.0)

    raise RuntimeError(f"通达信实时行情拉取失败: {last_err}") from last_err


def _resolve_1m_request_count(
    cached_pts_by_sym: dict[str, list[tuple[Any, float, float]]],
    fetched_el_by_sym: dict[str, float],
    target_syms: list[str],
    session_el_mins: float,
) -> tuple[list[str], list[str], int, int]:
    """Split target symbols into uncached (full session count) and cached (incremental tail count)."""
    full_count = min(240, max(16, int(math.ceil(max(1.0, session_el_mins))) + 8))
    uncached_syms: list[str] = []
    cached_syms: list[str] = []
    min_fetched_el = 240.0

    for su in target_syms:
        pts = cached_pts_by_sym.get(su)
        if not pts:
            uncached_syms.append(su)
            continue
        cached_syms.append(su)
        prev_el = fetched_el_by_sym.get(su, 0.0)
        if prev_el <= 0.0:
            last_bt = pts[-1][0]
            bt_time = last_bt.time() if hasattr(last_bt, "time") else None
            prev_el = elapsed_trading_minutes(bt_time) if isinstance(bt_time, dt_time) else 0.0
        if prev_el < min_fetched_el:
            min_fetched_el = prev_el

    if not cached_syms:
        return uncached_syms, [], full_count, 0
    if not uncached_syms and min_fetched_el >= 240.0 and session_el_mins >= 240.0:
        # Full 240-minute session already fetched after 15:00 market close
        return [], [], full_count, 0

    delta_mins = max(0.0, session_el_mins - min_fetched_el)
    tail_count = min(full_count, max(10, int(math.ceil(delta_mins)) + 8))
    return uncached_syms, cached_syms, full_count, tail_count


def fetch_tdx_intraday_1m_bars(
    *,
    rotator: TDXServerRotator,
    sym_to_tdx: dict[str, str],
    trade_date: str,
    extra_tdx_hosts: list[str] | None = None,
    preferred_hosts: list[str] | None = None,
    session_el_mins: float = 240.0,
) -> dict[str, list[tuple[Any, float, float]]]:
    """Fetch today's 1-minute intraday ``(timestamp, open, close)`` bars using warm multi-connection clients & tail cache."""
    if not sym_to_tdx:
        return {}

    recoverable = tdx_recoverable_errors()
    tdx_to_sym = {tc.lower(): su.upper() for su, tc in sym_to_tdx.items() if tc}
    sym_to_tc = {su: tc for tc, su in tdx_to_sym.items()}
    all_target_syms = sorted(sym_to_tc.keys())

    cached_by_sym, fetched_el_by_sym = rotator.get_cached_intraday_1m(trade_date, all_target_syms)
    uncached_syms, cached_syms, full_count, tail_count = _resolve_1m_request_count(
        cached_by_sym, fetched_el_by_sym, all_target_syms, session_el_mins
    )
    if not uncached_syms and not cached_syms and cached_by_sym:
        return cached_by_sym

    last_err: BaseException | None = None

    for attempt in range(2):
        if attempt == 0 and preferred_hosts:
            selected_hosts = list(preferred_hosts)
        else:
            raw_selected_hosts, _ = rotator.next_window(
                extra_hosts=extra_tdx_hosts,
                force_probe=(attempt > 0),
            )
            selected_hosts = _filter_reachable_slice_hosts(rotator, raw_selected_hosts, timeout=0.45)

        try:
            def _run_bar_wave(
                wave_codes: list[str],
                bar_count: int,
                hosts_pool: list[str],
            ) -> tuple[dict[str, list[tuple[Any, float, float]]], list[str]]:
                if not wave_codes or bar_count <= 0:
                    return {}, list(hosts_pool)
                n_w = min(len(hosts_pool), max(1, len(wave_codes)))
                buckets = [(hosts_pool[w], wave_codes[w::n_w]) for w in range(n_w) if wave_codes[w::n_w]]

                def _fetch_1m_bucket(
                    item: tuple[str, list[str]],
                ) -> tuple[str, dict[str, list[tuple[Any, float, float]]], bool]:
                    host_addr, host_codes = item
                    for retry_fresh in (False, True):
                        was_reused = False
                        part: dict[str, list[tuple[Any, float, float]]] = {}
                        try:
                            h_cli, was_reused = rotator.acquire_host_client(
                                host_addr,
                                connections_per_server=3,
                                timeout=2.0,
                                force_new=retry_fresh,
                            )
                            resp_map = h_cli.bars.get(host_codes, period="1m", count=bar_count)
                            for fc, series in resp_map.items():
                                su = tdx_to_sym.get(str(fc).lower())
                                if not su or series is None:
                                    continue
                                pts: list[tuple[Any, float, float]] = []
                                for b in getattr(series, "bars", ()) or ():
                                    bt = getattr(b, "time", None)
                                    cl = float(getattr(b, "close", 0.0) or 0.0)
                                    if bt is not None and bt.date().isoformat() == trade_date and cl > 0.0:
                                        op = float(getattr(b, "open", 0.0) or cl)
                                        pts.append((bt, op if op > 0.0 else cl, cl))
                                if pts:
                                    part[su] = pts
                            return host_addr, part, True
                        except recoverable as h_err:
                            if not retry_fresh and was_reused:
                                rotator.evict_host_client(host_addr)
                                continue
                            logger.debug("TDX 1m bar worker host %s failed, cooling down: %s", host_addr, h_err)
                            rotator.mark_cooldown([host_addr], seconds=600.0)
                            return host_addr, {}, False
                    return host_addr, {}, False

                wave_out: dict[str, list[tuple[Any, float, float]]] = {}
                alive_w: list[str] = []
                with ThreadPoolExecutor(max_workers=len(buckets)) as ex:
                    for h_addr, sub, ok in ex.map(_fetch_1m_bucket, buckets):
                        if ok:
                            alive_w.append(h_addr)
                        wave_out.update(sub)

                missing_codes = [c for c in wave_codes if tdx_to_sym[c] not in wave_out]
                if missing_codes and alive_w:
                    r_hosts = alive_w[: min(6, len(alive_w))]
                    r_buckets = [
                        (r_hosts[w], missing_codes[w :: len(r_hosts)])
                        for w in range(len(r_hosts))
                        if missing_codes[w :: len(r_hosts)]
                    ]
                    with ThreadPoolExecutor(max_workers=len(r_buckets)) as ex:
                        for _, sub, _ in ex.map(_fetch_1m_bucket, r_buckets):
                            wave_out.update(sub)
                return wave_out, alive_w

            fresh_updates: dict[str, list[tuple[Any, float, float]]] = {}
            active_pool = selected_hosts
            if uncached_syms:
                u_codes = [sym_to_tc[s] for s in uncached_syms]
                u_out, alive_u = _run_bar_wave(u_codes, full_count, active_pool)
                fresh_updates.update(u_out)
                if alive_u:
                    active_pool = alive_u
            if cached_syms and tail_count > 0:
                c_codes = [sym_to_tc[s] for s in cached_syms]
                c_out, _ = _run_bar_wave(c_codes, tail_count, active_pool)
                fresh_updates.update(c_out)

            if fresh_updates:
                merged = rotator.merge_cached_intraday_1m(
                    trade_date, fresh_updates, session_el_mins=session_el_mins
                )
                out = dict(cached_by_sym)
                out.update(merged)
                return out
            if cached_by_sym:
                return cached_by_sym
            last_err = RuntimeError("所有分片节点均未返回当日 1 分钟分时数据")
        except RealtimeDataError:
            raise
        except recoverable as err:
            last_err = err
            rotator.mark_cooldown(selected_hosts[:3], seconds=180.0)

    raise RealtimeDataIntegrityError(
        f"无法从通达信获取成分股当日 1 分钟分时线以合成指数真实日内高低点: {last_err}"
    ) from last_err


def _read_csindex_json(url: str, headers: dict[str, str], timeout: float) -> Any:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        hdrs_obj = getattr(resp, "headers", None)
        enc = str(hdrs_obj.get("Content-Encoding", "") or "").lower() if hasattr(hdrs_obj, "get") else ""
    if enc == "gzip" or raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def fetch_csindex_realtime_quote(
    index_code: str,
    trade_date: str,
    prev_nom_fallback: float = 0.0,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """Fetch official CSI index intraday/daily OHLCV from ``www.csindex.com.cn`` (gzip-compressed)."""
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    url_intra = f"https://www.csindex.com.cn/csindex-home/perf/index-perf-oneday?indexCode={index_code}"
    try:
        payload = _read_csindex_json(url_intra, headers, timeout)
        data = payload.get("data") if isinstance(payload, dict) else None
        hdr = data.get("intraDayHeader") if isinstance(data, dict) else None
        if isinstance(hdr, dict) and str(hdr.get("tradeDate") or "") == trade_date:
            cur = float(hdr.get("current") or 0.0)
            if cur > 0.0:
                op = float(hdr.get("openToday") or cur)
                if op <= 0.0:
                    op = cur
                pre = float(hdr.get("closePre") or prev_nom_fallback or cur)
                pts = data.get("intraDayPerfList") or []
                hi = max(
                    [op, cur]
                    + [float(p["high"]) for p in pts if isinstance(p, dict) and p.get("high") and float(p["high"]) > 0]
                )
                lo = min(
                    [op, cur]
                    + [float(p["low"]) for p in pts if isinstance(p, dict) and p.get("low") and float(p["low"]) > 0]
                )
                vol_sh = float(hdr.get("tradingVol") or 0.0)
                amt_yuan = float(hdr.get("tradingValue") or 0.0) * 1e8
                return {
                    "open": op,
                    "high": hi,
                    "low": lo,
                    "close": cur,
                    "pre_close": pre,
                    "vol_shares": vol_sh,
                    "amount_yuan": amt_yuan,
                    "quote_clock": str(hdr.get("tradeTime") or ""),
                }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        logger.debug("CSIndex intraday endpoint unavailable for %s on %s: %s", index_code, trade_date, exc)

    ymd = trade_date.replace("-", "")
    url_perf = f"https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode={index_code}&startDate={ymd}&endDate={ymd}"
    try:
        payload = _read_csindex_json(url_perf, headers, timeout)
        rows = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(rows, list):
            for entry in rows:
                if isinstance(entry, dict) and str(entry.get("tradeDate") or "") == ymd:
                    cl = float(entry.get("close") or 0.0)
                    if cl > 0.0:
                        chg = float(entry.get("change") or 0.0)
                        pre = (cl - chg) if (cl - chg) > 0.0 else (prev_nom_fallback or cl)
                        op = float(entry["open"]) if entry.get("open") else cl
                        hi = float(entry["high"]) if entry.get("high") else max(op, cl)
                        lo = float(entry["low"]) if entry.get("low") else min(op, cl)
                        vol_sh = float(entry.get("tradingVol") or 0.0)
                        amt_yuan = float(entry.get("tradingValue") or 0.0) * 1e8
                        return {
                            "open": op,
                            "high": hi,
                            "low": lo,
                            "close": cl,
                            "pre_close": pre,
                            "vol_shares": vol_sh,
                            "amount_yuan": amt_yuan,
                            "quote_clock": "",
                        }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        logger.debug("CSIndex daily perf endpoint unavailable for %s on %s: %s", index_code, trade_date, exc)
    return None
