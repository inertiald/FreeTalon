"""Chirp v2 listener derivations — design 2026-12-30 §4, slice 2.

The sender side (gossip.build_chirp_packet, slice 1) ships cumulative
facts and nothing else: no rates, no ages, no verdicts (§3.4). Every
number a console shows about a peer is derived HERE, on the listener,
from the last K=64 verified packets it heard from that peer plus its
own receipt stamps.

Pure functions of (packets, listener mono): each derivation takes a
sequence of HeardPacket (a parsed chirp packet plus the listener wall
/ monotonic receipt instants, both in ms) and the listener's current
monotonic instant, and returns values or None. None is the module's
one spelling of "unknown": a derivation whose inputs are too few, too
young, or discontinuous renders unknown, never a stale or clamped
number (§4's horizon rule).

Ages are computed from the listener's monotonic receipt instant,
never from a sender's wall clock — the PeerTable rule, kept verbatim
in spirit. The sender's ``ts``/``mo`` pair is used only where §4 says
so (offset estimation, sender-elapsed rates).

BOUNDARY — same as gossip.PeerTable: derivations are hearsay for
displays. Never feed them to a control decision. See GOSSIP.md,
"The boundary".

Verification is the caller's job: ChirpCache.record accepts packets
that have already passed gossip.verify_packet (slice 3 wiring owns
that step); this module checks shape only.

Self-knowledge (§4.11): the pure functions apply to any packet
sequence, including the listener's own sampler output fed with
A = build instant. ChirpCache itself refuses self packets, exactly
like PeerTable.record; derive a self sequence by calling the pure
functions (or derive_peer) directly.

Stdlib only.
"""

from __future__ import annotations

import math
import statistics
import threading
import time
from typing import Any, Callable, NamedTuple, Sequence

try:  # repo import (freetalon.pairing.chirp_derive)
    from . import gossip as _gossip
except ImportError:  # sibling import, as deployed beside node_console
    import gossip as _gossip  # type: ignore[no-redef]

PACKET_TYPE_CHIRP = _gossip.PACKET_TYPE_CHIRP
DEFAULT_CADENCE_MS = _gossip.CHIRP_CADENCE_MS

CACHE_PACKETS = 64          # §4: the listener keeps the last K=64 packets
THETA_WINDOW_PACKETS = 32   # §4.2: min-filter window W, last 32 packets
THETA_WINDOW_MS = 600_000   # §4.2: ... or 10 min, whichever is shorter
THETA_WARM_PACKETS = 8      # §4.2: below this, offset renders "?"
LAG_MEDIAN_PACKETS = 8      # §4.2: displayed lag = median of last 8
RATE_MIN_PACKETS = 3        # §4.3: window covers >= 3 packets
RATE_MIN_SPAN_MS = 4_000    # §4.3: ... and >= 4 s of sender monotonic
DISK_MIN_PACKETS = 10       # §4.7: no projection from < 10 packets
DISK_WINDOW_PACKETS = 60    # §4.7: regression over last 60 packets
DISK_MIN_SLOPE_B_PER_MIN = 1_000_000  # §4.7: 1 MB/min sustained
DISK_MIN_R2 = 0.7           # §4.7
TEMP_TAU_S = 30.0           # §4.6 decay constant
TEMP_UNKNOWN_AGE_S = 90.0   # §4.6: past 3*tau the value is unknown
TEMP_STALE_PACKETS = 16     # §4.6: frozen-sensor run length
TEMP_STALE_BUSY_POINTS = 5.0  # §4.6: cj busy % movement that convicts
BOOT_WALL_TOLERANCE_MS = 5_000  # §4.8: implied boot instant shift
SVC_WINDOW_MS = 60_000      # §4.10: frozen-service window
LOAD_LAG_WINDOW_PACKETS = 32  # §4.5
LOAD_LAG_HIGH_MS = 250.0    # §4.5
LOAD_LAG_RHO_LOW = 0.2      # §4.5
LINK_AGREE_MIN = 0.8        # §4.4
LINK_SUSTAIN_WINDOWS = 5    # §4.4

STAGE_FRESH = "fresh"
STAGE_STALE = "stale"
STAGE_FADING = "fading"
STAGE_SILENT = "silent"


class HeardPacket(NamedTuple):
    """One verified chirp packet plus its listener receipt stamps.

    ``recv_wall_ms`` is the listener's wall clock at receipt (L_k in
    §4.2); ``recv_mono_ms`` is the listener's monotonic clock at
    receipt (A_k — the only stamp ages are ever computed from).
    """

    packet: dict[str, Any]
    recv_wall_ms: int
    recv_mono_ms: int


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------

def _int_field(packet: dict[str, Any], name: str) -> int | None:
    value = packet.get(name)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _num_field(packet: dict[str, Any], name: str) -> float | None:
    value = packet.get(name)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _pair(packet: dict[str, Any], name: str) -> list | None:
    value = packet.get(name)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return list(value)
    return None


def _least_squares(xs: Sequence[float], ys: Sequence[float]):
    """(slope, intercept, r^2) or None when the fit is meaningless."""
    n = len(xs)
    if n < 2:
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    if sxx <= 0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    ss_tot = sum((y - mean_y) ** 2 for y in ys)
    ss_res = sum((y - (slope * x + intercept)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0
    return slope, intercept, r2


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    sxx = sum((x - mean_x) ** 2 for x in xs)
    syy = sum((y - mean_y) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


# ----------------------------------------------------------------------
# §4.8 — boot events and segmentation. Every other estimator that
# assumes one continuous sender life works on the current segment.
# ----------------------------------------------------------------------

def boot_events(entries: Sequence[HeardPacket]) -> list[int]:
    """Indices into ``entries`` at which a new sender life begins.

    A boot event (§4.8) fires when the implied boot instant
    (ts - up*1000) moves by more than 5 s, when uptime decreases, or
    when seq fails to advance (a reset — seq is sender-monotonic
    within one life, so a non-advancing seq is a new life, never a
    gap). Index 0 is never an event: it is where hearing began.
    """
    events: list[int] = []
    for k in range(1, len(entries)):
        prev, cur = entries[k - 1].packet, entries[k].packet
        seq_prev, seq_cur = _int_field(prev, "seq"), _int_field(cur, "seq")
        if seq_prev is not None and seq_cur is not None and seq_cur <= seq_prev:
            events.append(k)
            continue
        up_prev, up_cur = _int_field(prev, "up"), _int_field(cur, "up")
        if up_prev is not None and up_cur is not None and up_cur < up_prev:
            events.append(k)
            continue
        ts_prev, ts_cur = _int_field(prev, "ts"), _int_field(cur, "ts")
        if None not in (up_prev, up_cur, ts_prev, ts_cur):
            boot_prev = ts_prev - up_prev * 1000
            boot_cur = ts_cur - up_cur * 1000
            if abs(boot_cur - boot_prev) > BOOT_WALL_TOLERANCE_MS:
                events.append(k)
    return events


def current_segment(entries: Sequence[HeardPacket]) -> list[HeardPacket]:
    """The packets since the most recent boot event (all of them
    when no boot was heard)."""
    events = boot_events(entries)
    if not events:
        return list(entries)
    return list(entries[events[-1]:])


# ----------------------------------------------------------------------
# §4.1 — liveness and staleness
# ----------------------------------------------------------------------

def cadence_ms(entries: Sequence[HeardPacket]) -> int:
    """The peer's declared cadence, from its newest packet — a
    listener never assumes it (§3.1). Falls back to the v2 default
    only when the newest packet carries no cad field."""
    if not entries:
        return DEFAULT_CADENCE_MS
    cad = _int_field(entries[-1].packet, "cad")
    return cad if cad and cad > 0 else DEFAULT_CADENCE_MS


def liveness(entries: Sequence[HeardPacket], now_mono_ms: int) -> dict[str, Any]:
    """Age, missed-packet count and stage for one peer (§4.1).

    Age is A_now - A_last on the listener's monotonic clock. No
    other liveness signal exists or is consulted.
    """
    if not entries:
        return {"age_s": None, "missed": None, "stage": None}
    cad_s = cadence_ms(entries) / 1000.0
    age_s = max(0.0, (now_mono_ms - entries[-1].recv_mono_ms) / 1000.0)
    missed = max(0, round(age_s / cad_s) - 1)
    if age_s <= 2.5 * cad_s:
        stage = STAGE_FRESH
    elif age_s <= 12 * cad_s:
        stage = STAGE_STALE
    elif age_s <= 60 * cad_s:
        stage = STAGE_FADING
    else:
        stage = STAGE_SILENT
    return {"age_s": age_s, "missed": missed, "stage": stage}


# ----------------------------------------------------------------------
# §4.2 — packet timing: clock offset, lag, drift, jitter, seq gaps
# ----------------------------------------------------------------------

def _theta_window(entries: Sequence[HeardPacket]) -> list[HeardPacket]:
    """Window W (§4.2): the current segment's last 32 packets,
    trimmed to a 10-minute sender-monotonic span, whichever is
    shorter. Reset on boot event by construction (segment)."""
    window = current_segment(entries)[-THETA_WINDOW_PACKETS:]
    while len(window) > 1:
        mo_first = _int_field(window[0].packet, "mo")
        mo_last = _int_field(window[-1].packet, "mo")
        if mo_first is None or mo_last is None or mo_last - mo_first <= THETA_WINDOW_MS:
            break
        window = window[1:]
    return window


def _raw_diffs(window: Sequence[HeardPacket]) -> list[int]:
    """D_k = L_k - ts_k for each packet in the window (§4.2)."""
    diffs = []
    for heard in window:
        ts = _int_field(heard.packet, "ts")
        if ts is not None:
            diffs.append(heard.recv_wall_ms - ts)
    return diffs


def clock_offset(entries: Sequence[HeardPacket]) -> dict[str, Any]:
    """Minimum-filter clock offset estimate (§4.2).

    theta_hat = min D_k over W: a lower-bound estimator, exact iff
    some packet in W had queueing delay q ~= 0, biased by min(q)
    otherwise. While W holds fewer than 8 packets the estimate is
    None — the estimator's honesty is part of the rendering (§5.4),
    so warm-up renders unknown, not a number.
    """
    window = _theta_window(entries)
    diffs = _raw_diffs(window)
    if len(diffs) < THETA_WARM_PACKETS:
        return {"theta_ms": None, "warm": False, "window_packets": len(diffs)}
    return {"theta_ms": min(diffs), "warm": True, "window_packets": len(diffs)}


def packet_lags(entries: Sequence[HeardPacket]) -> list[float] | None:
    """Per-packet sender lag lag_k = D_k - theta_hat over W (§4.2),
    or None while the offset estimate is not warm."""
    offset = clock_offset(entries)
    if not offset["warm"]:
        return None
    return [d - offset["theta_ms"] for d in _raw_diffs(_theta_window(entries))]


def lag(entries: Sequence[HeardPacket]) -> float | None:
    """Displayed lag: median of the last 8 per-packet lags (§4.2).
    Median, not mean: one GC pause must not move it."""
    lags = packet_lags(entries)
    if not lags:
        return None
    return float(statistics.median(lags[-LAG_MEDIAN_PACKETS:]))


def drift_ppm(entries: Sequence[HeardPacket]) -> float | None:
    """Sender wall-vs-own-monotonic drift over W, in ppm (§4.2):
    the slope of (ts_k - mo_k) against mo_k. Offset-free by
    construction — it measures the sender's clock discipline, not
    its offset."""
    window = _theta_window(entries)
    xs, ys = [], []
    for heard in window:
        ts, mo = _int_field(heard.packet, "ts"), _int_field(heard.packet, "mo")
        if ts is not None and mo is not None:
            xs.append(float(mo))
            ys.append(float(ts - mo))
    if len(xs) < THETA_WARM_PACKETS:
        return None  # W not warm: unknown, not a number (§4.2)
    fit = _least_squares(xs, ys)
    if fit is None:
        return None
    return fit[0] * 1_000_000.0


def jitter(entries: Sequence[HeardPacket]) -> list[int]:
    """Inter-arrival jitter per packet pair (§4.2): listener arrival
    spacing minus sender build spacing, both monotonic, so the
    series is offset-immune. Pairs crossing a boot event are skipped
    — sender monotonic restarts there and the difference would be
    fiction."""
    boots = set(boot_events(entries))
    series: list[int] = []
    for k in range(1, len(entries)):
        if k in boots:
            continue
        mo_prev = _int_field(entries[k - 1].packet, "mo")
        mo_cur = _int_field(entries[k].packet, "mo")
        if mo_prev is None or mo_cur is None:
            continue
        arrived = entries[k].recv_mono_ms - entries[k - 1].recv_mono_ms
        built = mo_cur - mo_prev
        series.append(arrived - built)
    return series


def seq_gaps(entries: Sequence[HeardPacket]) -> dict[str, Any]:
    """Sequence gaps (§4.2): packets built but never heard. A pair
    crossing a boot event is a reset, not a loss, and is skipped."""
    boots = set(boot_events(entries))
    per_step: list[int] = []
    total = 0
    for k in range(1, len(entries)):
        if k in boots:
            continue
        seq_prev = _int_field(entries[k - 1].packet, "seq")
        seq_cur = _int_field(entries[k].packet, "seq")
        if seq_prev is None or seq_cur is None:
            continue
        gap = seq_cur - seq_prev - 1
        if gap > 0:
            per_step.append(gap)
            total += gap
    return {"total": total, "per_step": per_step}


# ----------------------------------------------------------------------
# §4.3 — rates from cumulative counters, sender-monotonic elapsed
# ----------------------------------------------------------------------

def _rate_over(entries: Sequence[HeardPacket],
               values: Sequence[float | None]) -> float | None:
    """rate(C) per §4.3: the smallest index span from the newest
    packet covering >= 3 packets and >= 4 s of sender monotonic.

    A counter decrease anywhere in the chosen window makes that
    window's rate unknown — never negative, never clamped to zero.
    """
    n = len(entries)
    if n < RATE_MIN_PACKETS:
        return None
    mos = [_int_field(heard.packet, "mo") for heard in entries]
    if any(mo is None for mo in mos):
        return None
    for span in range(RATE_MIN_PACKETS - 1, n):
        start = n - 1 - span
        window_values = values[start:]
        if any(v is None for v in window_values):
            continue
        elapsed_ms = mos[-1] - mos[start]
        if elapsed_ms < RATE_MIN_SPAN_MS:
            continue
        if any(window_values[i] < window_values[i - 1]
               for i in range(1, len(window_values))):
            return None
        return (window_values[-1] - window_values[0]) / (elapsed_ms / 1000.0)
    return None


def counter_rate(entries: Sequence[HeardPacket],
                 extract: Callable[[dict[str, Any]], float | None]) -> float | None:
    """§4.3 rate for any cumulative counter pulled out of a packet
    by ``extract`` (None when the packet does not carry it). Works
    on the current segment only — a boot resets every counter."""
    segment = current_segment(entries)
    return _rate_over(segment, [extract(heard.packet) for heard in segment])


def _pair_rate(entries: Sequence[HeardPacket], name: str, index: int) -> float | None:
    def extract(packet: dict[str, Any]) -> float | None:
        pair = _pair(packet, name)
        if pair is None:
            return None
        value = pair[index]
        return float(value) if isinstance(value, (int, float)) else None
    return counter_rate(entries, extract)


def dio_rates(entries: Sequence[HeardPacket]) -> dict[str, float | None]:
    """Cumulative disk read/write bytes -> bytes/s (§4.3)."""
    return {"read_bps": _pair_rate(entries, "dio", 0),
            "write_bps": _pair_rate(entries, "dio", 1)}


def cpu_busy_pct(entries: Sequence[HeardPacket]) -> float | None:
    """CPU busy % derived from the cumulative jiffies pair (§3.2):
    delta busy / delta total over the §4.3 window."""
    segment = current_segment(entries)
    busy = []
    total = []
    for heard in segment:
        pair = _pair(heard.packet, "cj")
        busy.append(float(pair[0]) if pair and isinstance(pair[0], (int, float)) else None)
        total.append(float(pair[1]) if pair and isinstance(pair[1], (int, float)) else None)
    n = len(segment)
    if n < RATE_MIN_PACKETS:
        return None
    mos = [_int_field(heard.packet, "mo") for heard in segment]
    if any(mo is None for mo in mos):
        return None
    for span in range(RATE_MIN_PACKETS - 1, n):
        start = n - 1 - span
        if any(v is None for v in busy[start:]) or any(v is None for v in total[start:]):
            continue
        if mos[-1] - mos[start] < RATE_MIN_SPAN_MS:
            continue
        if any(busy[start + i] < busy[start + i - 1] for i in range(1, span + 1)) \
                or any(total[start + i] < total[start + i - 1] for i in range(1, span + 1)):
            return None
        d_total = total[-1] - total[start]
        if d_total <= 0:
            return None
        return 100.0 * (busy[-1] - busy[start]) / d_total
    return None


def iface_rates(entries: Sequence[HeardPacket]) -> list[dict[str, Any]]:
    """Per-interface rx/tx rates (§4.3), aligned to the newest
    packet's interface entries (identified by role, §3.3). An entry
    whose position is not stable across the window rates as None."""
    segment = current_segment(entries)
    if not segment:
        return []
    latest = segment[-1].packet.get("if")
    if not isinstance(latest, list):
        return []
    results = []
    for index, entry in enumerate(latest):
        if not isinstance(entry, (list, tuple)) or len(entry) != 4:
            continue

        def extract(packet: dict[str, Any], index: int = index, which: int = 1):
            ifaces = packet.get("if")
            if not isinstance(ifaces, list) or index >= len(ifaces):
                return None
            shaped = ifaces[index]
            if not isinstance(shaped, (list, tuple)) or len(shaped) != 4:
                return None
            value = shaped[which]
            return float(value) if isinstance(value, (int, float)) else None

        results.append({
            "role": entry[0],
            "speed_mbps": entry[3],
            "rx_bps": _rate_over(segment, [extract(h.packet, which=1) for h in segment]),
            "tx_bps": _rate_over(segment, [extract(h.packet, which=2) for h in segment]),
        })
    return results


# ----------------------------------------------------------------------
# §4.4 — link speed from both endpoints
# ----------------------------------------------------------------------

def _fabric_entry(packet: dict[str, Any]) -> tuple[int, list] | None:
    """(index, entry) of the first role-1 (fabric) interface."""
    ifaces = packet.get("if")
    if not isinstance(ifaces, list):
        return None
    for index, entry in enumerate(ifaces):
        if isinstance(entry, (list, tuple)) and len(entry) == 4 and entry[0] == 1:
            return index, list(entry)
    return None


def _pair_rates_by_index(entries: Sequence[HeardPacket], index: int,
                         which: int) -> list[float]:
    """Rates over consecutive packet pairs for one counter, in
    stream order — the per-window series §4.4's sustained-agreement
    test reads. Pairs with a reset or non-advancing mo are dropped."""
    segment = current_segment(entries)
    rates: list[float] = []
    for k in range(1, len(segment)):
        prev, cur = segment[k - 1].packet, segment[k].packet
        mo_prev, mo_cur = _int_field(prev, "mo"), _int_field(cur, "mo")
        if mo_prev is None or mo_cur is None or mo_cur <= mo_prev:
            continue
        def value(packet: dict[str, Any]) -> float | None:
            ifaces = packet.get("if")
            if not isinstance(ifaces, list) or index >= len(ifaces):
                return None
            shaped = ifaces[index]
            if not isinstance(shaped, (list, tuple)) or len(shaped) != 4:
                return None
            raw = shaped[which]
            return float(raw) if isinstance(raw, (int, float)) else None
        v_prev, v_cur = value(prev), value(cur)
        if v_prev is None or v_cur is None or v_cur < v_prev:
            continue
        rates.append((v_cur - v_prev) / ((mo_cur - mo_prev) / 1000.0))
    return rates


def _agree(a: float, b: float) -> float:
    return 1.0 - abs(a - b) / max(a, b, 1e-9)


def link_metrics(entries_a: Sequence[HeardPacket],
                 entries_b: Sequence[HeardPacket]) -> dict[str, Any]:
    """Fabric link inference between two peers (§4.4).

    On a point-to-point DAC, A's transmitted bytes are B's received
    bytes, so agreement is a measurement, not an assumption. The
    link is inferred iff agreement > 0.8 sustained over >= 5 windows
    AND both ends claim a speed; the displayed speed is the slower
    endpoint's. No switch table or stored topology is consulted.
    """
    unknown = {"util": None, "agree": None, "inferred": False,
               "link_speed_mbps": None}
    if not entries_a or not entries_b:
        return unknown
    fabric_a = _fabric_entry(entries_a[-1].packet)
    fabric_b = _fabric_entry(entries_b[-1].packet)
    if fabric_a is None or fabric_b is None:
        return unknown
    idx_a, entry_a = fabric_a
    idx_b, entry_b = fabric_b
    seg_a, seg_b = current_segment(entries_a), current_segment(entries_b)

    def overall(entries, index, which):
        return _rate_over(entries, [
            (float(h.packet["if"][index][which])
             if isinstance(h.packet.get("if"), list) and index < len(h.packet["if"])
             and isinstance(h.packet["if"][index], (list, tuple))
             and isinstance(h.packet["if"][index][which], (int, float)) else None)
            for h in entries])

    tx_a, rx_b = overall(seg_a, idx_a, 2), overall(seg_b, idx_b, 1)
    tx_b, rx_a = overall(seg_b, idx_b, 2), overall(seg_a, idx_a, 1)
    if None in (tx_a, rx_b, tx_b, rx_a):
        return unknown
    agree = min(_agree(tx_a, rx_b), _agree(tx_b, rx_a))
    speed = min(entry_a[3], entry_b[3])
    fastest_bps = max(tx_a, rx_b, tx_b, rx_a)
    util = (fastest_bps * 8 / 1_000_000.0) / speed if speed and speed > 0 else None
    # Sustained agreement: per-pair windows, aligned from the end of
    # both streams; the last LINK_SUSTAIN_WINDOWS windows must all
    # agree in both directions.
    pairs_ab = list(zip(_pair_rates_by_index(entries_a, idx_a, 2)[::-1],
                        _pair_rates_by_index(entries_b, idx_b, 1)[::-1]))
    pairs_ba = list(zip(_pair_rates_by_index(entries_b, idx_b, 2)[::-1],
                        _pair_rates_by_index(entries_a, idx_a, 1)[::-1]))
    sustained = False
    if len(pairs_ab) >= LINK_SUSTAIN_WINDOWS and len(pairs_ba) >= LINK_SUSTAIN_WINDOWS:
        sustained = all(
            _agree(x, y) > LINK_AGREE_MIN
            for x, y in pairs_ab[:LINK_SUSTAIN_WINDOWS]
        ) and all(
            _agree(x, y) > LINK_AGREE_MIN
            for x, y in pairs_ba[:LINK_SUSTAIN_WINDOWS]
        )
    inferred = bool(sustained and speed and speed > 0)
    return {"util": util, "agree": agree, "inferred": inferred,
            "link_speed_mbps": speed if inferred else None}


# ----------------------------------------------------------------------
# §4.5 — load vs lag
# ----------------------------------------------------------------------

def load_lag(entries: Sequence[HeardPacket]) -> dict[str, Any]:
    """Pearson correlation of per-cpu load against per-packet lag
    over the last 32 packets (§4.5), plus the lagging!=loaded flag:
    median lag > 250 ms while rho < 0.2 means the node is slow for
    a reason its load cannot explain."""
    lags = packet_lags(entries)
    if not lags:
        return {"rho": None, "lagging_not_loaded": None}
    window = _theta_window(entries)[-len(lags):]
    loads = []
    paired_lags = []
    for heard, lag_k in zip(window, lags):
        ld, nc = _num_field(heard.packet, "ld"), _int_field(heard.packet, "nc")
        if ld is None or not nc:
            continue
        loads.append(ld / nc)
        paired_lags.append(float(lag_k))
    rho = _pearson(loads, paired_lags) if len(loads) >= THETA_WARM_PACKETS else None
    median_lag = float(statistics.median(paired_lags[-LAG_MEDIAN_PACKETS:])) \
        if paired_lags else None
    flag = None
    if rho is not None and median_lag is not None:
        flag = bool(median_lag > LOAD_LAG_HIGH_MS and rho < LOAD_LAG_RHO_LOW)
    return {"rho": rho, "lagging_not_loaded": flag}


# ----------------------------------------------------------------------
# §4.6 — temperature: value + age, with decay; frozen-sensor catch
# ----------------------------------------------------------------------

def _busy_pct_span(entries: Sequence[HeardPacket]) -> float | None:
    first, last = entries[0].packet, entries[-1].packet
    cj_first, cj_last = _pair(first, "cj"), _pair(last, "cj")
    if cj_first is None or cj_last is None:
        return None
    d_total = cj_last[1] - cj_first[1]
    if d_total <= 0:
        return None
    return 100.0 * (cj_last[0] - cj_first[0]) / d_total


def temperature(entries: Sequence[HeardPacket],
                now_mono_ms: int) -> dict[str, Any]:
    """The newest claimed temp with its confidence weight (§4.6).

    w = exp(-age/tau), tau = 30 s. Past 3*tau the value renders
    unknown (None), never as a stale number. The stale-sensor flag
    is claimed-vs-observed disagreement: tmp bit-identical across
    >= 16 packets while cj busy % moves > 5 points.
    """
    result: dict[str, Any] = {"value_c": None, "age_s": None, "weight": None,
                              "band": "unknown", "stale_sensor": None}
    segment = current_segment(entries)
    carrier = None
    for heard in reversed(segment):
        if _num_field(heard.packet, "tmp") is not None:
            carrier = heard
            break
    if carrier is None:
        return result
    age_s = max(0.0, (now_mono_ms - carrier.recv_mono_ms) / 1000.0)
    weight = math.exp(-age_s / TEMP_TAU_S)
    result["age_s"] = age_s
    result["weight"] = weight
    if age_s > TEMP_UNKNOWN_AGE_S:
        result["band"] = "unknown"
    else:
        result["value_c"] = _num_field(carrier.packet, "tmp")
        result["band"] = "full" if weight >= 0.7 else "warming" if weight >= 0.3 else "outline"
    # Frozen-sensor check over the segment's tmp-carrying tail.
    carriers = [h for h in segment if _num_field(h.packet, "tmp") is not None]
    if len(carriers) >= TEMP_STALE_PACKETS:
        values = {_num_field(h.packet, "tmp") for h in carriers}
        if len(values) > 1:
            result["stale_sensor"] = False  # the sensor demonstrably moves
        else:
            half = max(2, len(segment) // 2)
            busy_first = _busy_pct_span(segment[:half])
            busy_last = _busy_pct_span(segment[-half:])
            if busy_first is not None and busy_last is not None:
                result["stale_sensor"] = \
                    abs(busy_last - busy_first) > TEMP_STALE_BUSY_POINTS
    return result


# ----------------------------------------------------------------------
# §4.7 — disk fill projection
# ----------------------------------------------------------------------

def disk_projection(entries: Sequence[HeardPacket]) -> dict[str, Any]:
    """Least-squares fill projection over the last 60 packets
    (§4.7). The ETA exists only when the slope exceeds 1 MB/min
    sustained with R^2 > 0.7; no projection from < 10 packets."""
    result: dict[str, Any] = {"slope_b_per_min": None, "r2": None, "fill_eta_s": None}
    segment = current_segment(entries)[-DISK_WINDOW_PACKETS:]
    xs, ys = [], []
    for heard in segment:
        dsk, mo = _pair(heard.packet, "dsk"), _int_field(heard.packet, "mo")
        if dsk is None or mo is None or not isinstance(dsk[0], (int, float)):
            continue
        xs.append(float(mo))
        ys.append(float(dsk[0]))
    if len(xs) < DISK_MIN_PACKETS:
        return result
    fit = _least_squares(xs, ys)
    if fit is None:
        return result
    slope_per_ms, _, r2 = fit
    result["slope_b_per_min"] = slope_per_ms * 60_000.0
    result["r2"] = r2
    last_dsk = _pair(segment[-1].packet, "dsk")
    if last_dsk is not None and slope_per_ms > 0 \
            and result["slope_b_per_min"] > DISK_MIN_SLOPE_B_PER_MIN \
            and r2 > DISK_MIN_R2:
        remaining = float(last_dsk[1]) - float(last_dsk[0])
        result["fill_eta_s"] = remaining / (slope_per_ms * 1000.0)
    return result


# ----------------------------------------------------------------------
# §4.9 — GPU plausibility (bounded claims)
# ----------------------------------------------------------------------

def gpu_plausibility(entries: Sequence[HeardPacket]) -> list[dict[str, Any]] | None:
    """Per-GPU plausibility of the newest packet's claims (§4.9).
    An implausible field is data, not an error: the claim renders
    struck-through with the value visible. None when the peer
    carries no gpu field at all (absent = unreadable, §3.3)."""
    if not entries:
        return None
    gpus = entries[-1].packet.get("gpu")
    if not isinstance(gpus, list):
        return None
    results = []
    for entry in gpus:
        if not isinstance(entry, (list, tuple)) or len(entry) != 6:
            results.append({"plausible": False, "reasons": ["malformed entry"]})
            continue
        util, mem_used, mem_total, temp, power, cap = entry
        reasons = []
        if util is not None and not (0 <= util <= 100):
            reasons.append("util outside [0,100]")
        if mem_used is not None and mem_total is not None and mem_used > mem_total:
            reasons.append("mem_used > mem_total")
        if power is not None and cap is not None and cap > 0 and power > cap:
            reasons.append("power > cap_w")
        if temp is not None and not (5 <= temp <= 120):
            reasons.append("temp outside [5,120]")
        results.append({"plausible": not reasons, "reasons": reasons})
    return results


# ----------------------------------------------------------------------
# §4.10 — serving counters (present-but-not-serving)
# ----------------------------------------------------------------------

def serving_frozen(entries: Sequence[HeardPacket]) -> bool | None:
    """Frozen-service test (§4.10): requests seen rose over a 60 s
    window while requests served did not move. Requests-seen is
    required — a service with no requests SHOULD have a frozen
    served count. None when svc is absent or the segment does not
    yet span the window (unknown, not a verdict)."""
    segment = current_segment(entries)
    carriers = [h for h in segment if _pair(h.packet, "svc") is not None]
    if len(carriers) < 2:
        return None
    mo_last = _int_field(carriers[-1].packet, "mo")
    if mo_last is None:
        return None
    window = [h for h in carriers
              if (mo := _int_field(h.packet, "mo")) is not None
              and mo_last - mo <= SVC_WINDOW_MS]
    if len(window) < 2:
        return None
    mo_first = _int_field(window[0].packet, "mo")
    if mo_first is None or mo_last - mo_first < SVC_WINDOW_MS - cadence_ms(entries):
        return None
    first_svc = _pair(window[0].packet, "svc")
    last_svc = _pair(window[-1].packet, "svc")
    if first_svc is None or last_svc is None:
        return None
    seen_delta = last_svc[0] - first_svc[0]
    served_delta = last_svc[1] - first_svc[1]
    if seen_delta < 0 or served_delta < 0:
        return None  # counter reset inside the window: unknown
    return bool(seen_delta > 0 and served_delta == 0)


# ----------------------------------------------------------------------
# Aggregate derivation — the read path slice 3/4 will render from
# ----------------------------------------------------------------------

def derive_peer(entries: Sequence[HeardPacket], now_mono_ms: int) -> dict[str, Any]:
    """All §4 metrics for one peer, from its heard packets and the
    listener's current monotonic instant (ms). Every value that is
    not yet derivable is None — unknown, not wrong."""
    entries = list(entries)
    live = liveness(entries, now_mono_ms)
    offset = clock_offset(entries)
    load = load_lag(entries)
    return {
        "packets": len(entries),
        "age_s": live["age_s"],
        "missed": live["missed"],
        "stage": live["stage"],
        "theta_ms": offset["theta_ms"],
        "theta_warm": offset["warm"],
        "lag_ms": lag(entries),
        "drift_ppm": drift_ppm(entries),
        "jitter_ms": jitter(entries),
        "seq_gaps": seq_gaps(entries),
        "boot_events": boot_events(entries),
        "dio_bps": dio_rates(entries),
        "cpu_busy_pct": cpu_busy_pct(entries),
        "ifaces": iface_rates(entries),
        "temp": temperature(entries, now_mono_ms),
        "disk": disk_projection(entries),
        "load_lag_rho": load["rho"],
        "lagging_not_loaded": load["lagging_not_loaded"],
        "gpu": gpu_plausibility(entries),
        "svc_frozen": serving_frozen(entries),
    }


# ----------------------------------------------------------------------
# The packet cache — last K=64 verified packets per peer
# ----------------------------------------------------------------------

class ChirpCache:
    """What this node has heard in chirp v2, per peer.

    READ-PATH BOUNDARY: hearsay for displays only, exactly like
    PeerTable — never a control input (GOSSIP.md, "The boundary").

    ``now_fn`` / ``mono_fn`` are the clock seams in the PeerTable
    test style: tests inject fakes, production gets the real clocks.
    Receipt stamps may also be passed explicitly to record(), which
    is what replay tooling (and most tests) wants.
    """

    def __init__(
        self,
        self_id: str | None = None,
        capacity: int = CACHE_PACKETS,
        now_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.self_id = self_id
        self.capacity = capacity
        self._now_fn = now_fn
        self._mono_fn = mono_fn
        self._lock = threading.RLock()
        self._peers: dict[str, list[HeardPacket]] = {}

    def record(self, packet: dict[str, Any],
               recv_wall_ms: int | None = None,
               recv_mono_ms: int | None = None) -> bool:
        """Fold one ALREADY-VERIFIED chirp packet into the cache.

        Returns True when accepted. Refusals are silent and total:
        wrong type, our own echo, or a packet missing the timing
        fields every derivation stands on (seq/ts/mo) leaves the
        cache untouched.
        """
        if not isinstance(packet, dict):
            return False
        if packet.get("t") != PACKET_TYPE_CHIRP:
            return False  # v1 is gossip's business, not the chirp cache's
        mid = packet.get("id")
        if not isinstance(mid, str) or not mid:
            return False
        if self.self_id is not None and mid == self.self_id:
            return False
        if any(_int_field(packet, name) is None for name in ("seq", "ts", "mo")):
            return False
        heard = HeardPacket(
            packet=dict(packet),
            recv_wall_ms=int(recv_wall_ms) if recv_wall_ms is not None
            else int(self._now_fn() * 1000),
            recv_mono_ms=int(recv_mono_ms) if recv_mono_ms is not None
            else int(self._mono_fn() * 1000),
        )
        with self._lock:
            entries = self._peers.setdefault(mid, [])
            entries.append(heard)
            if len(entries) > self.capacity:
                del entries[:len(entries) - self.capacity]
        return True

    def packets(self, peer_id: str) -> list[HeardPacket]:
        with self._lock:
            return list(self._peers.get(peer_id, []))

    def peers(self) -> list[str]:
        with self._lock:
            return sorted(self._peers)

    def derive(self, peer_id: str, now_mono_ms: int | None = None) -> dict[str, Any]:
        if now_mono_ms is None:
            now_mono_ms = int(self._mono_fn() * 1000)
        return derive_peer(self.packets(peer_id), now_mono_ms)

    def derive_all(self, now_mono_ms: int | None = None) -> dict[str, dict[str, Any]]:
        if now_mono_ms is None:
            now_mono_ms = int(self._mono_fn() * 1000)
        return {peer: self.derive(peer, now_mono_ms) for peer in self.peers()}

    def __len__(self) -> int:
        with self._lock:
            return len(self._peers)
