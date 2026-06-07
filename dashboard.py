#!/usr/bin/env python3
"""
WHOOP Live Dashboard — терминальный дашборд с биометрикой в реальном времени.

pip install bleak rich
python dashboard.py
"""

import asyncio
import math
import struct
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Deque

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData

from rich import box
from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

# ── BLE UUIDs ─────────────────────────────────────────────────────────────────
HR_SERVICE_UUID     = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT_UUID = "00002a37-0000-1000-8000-00805f9b34fb"
WHOOP_CMD_UUID  = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"
WHOOP_RESP_UUID = "61080002-8d6d-82b8-614a-1c8cb0f8dcc6"
WHOOP_DATA_UUID = "61080004-8d6d-82b8-614a-1c8cb0f8dcc6"
WHOOP_DATA_ALT  = "61080005-8d6d-82b8-614a-1c8cb0f8dcc6"

# ── CRC-32 WHOOP ──────────────────────────────────────────────────────────────
_CRC_POLY = 0x04C11DB7
_CRC_INIT = 0xFFFFFFFF
_CRC_XOR  = 0xF43F44AC

def _build_crc_table():
    t = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ _CRC_POLY if c & 0x80000000 else c << 1) & 0xFFFFFFFF
        t.append(c)
    return t

_CRC_TABLE = _build_crc_table()

def _reflect(v: int, w: int) -> int:
    r = 0
    for i in range(w):
        if v & (1 << i):
            r |= 1 << (w - 1 - i)
    return r

def _crc32_whoop(data: bytes) -> int:
    crc = _CRC_INIT
    for b in data:
        idx = ((crc >> 24) ^ _reflect(b, 8)) & 0xFF
        crc = ((crc << 8) ^ _CRC_TABLE[idx]) & 0xFFFFFFFF
    return _reflect(crc, 32) ^ _CRC_XOR

def _cmd(code: int, payload: bytes = b"") -> bytes:
    f = bytes([0xAA, code]) + len(payload).to_bytes(2, "little") + payload
    return f + _crc32_whoop(f).to_bytes(4, "little")

# ── State ─────────────────────────────────────────────────────────────────────

@dataclass
class State:
    hr:         Optional[float] = None
    rr_ms:      Optional[int]   = None
    spo2:       Optional[int]   = None
    skin_temp:  Optional[float] = None
    accel_x:    int = 0
    accel_y:    int = 0
    accel_z:    int = 0
    ppg_quality: Optional[int] = None

    hr_history:       Deque[float] = field(default_factory=lambda: deque(maxlen=60))
    rr_history:       Deque[int]   = field(default_factory=lambda: deque(maxlen=60))
    temp_history:     Deque[float] = field(default_factory=lambda: deque(maxlen=60))
    accel_mag_hist:   Deque[float] = field(default_factory=lambda: deque(maxlen=20))

    connected:   bool = False
    device_name: str  = "—"

# ── Вычисление метрик ─────────────────────────────────────────────────────────

def rmssd(rr_history: Deque[int]) -> Optional[float]:
    rrs = list(rr_history)
    if len(rrs) < 4:
        return None
    diffs = [rrs[i + 1] - rrs[i] for i in range(len(rrs) - 1)]
    return math.sqrt(sum(d * d for d in diffs) / len(diffs))

def stress_from_rmssd(val: Optional[float]):
    """(уровень 1-5, подпись, цвет rich)"""
    if val is None:
        return 0, "накапливаю данные...", "dim"
    if val >= 70: return 1, "Очень спокоен",   "bright_green"
    if val >= 45: return 2, "Спокоен",          "green"
    if val >= 25: return 3, "Умеренно",          "yellow"
    if val >= 15: return 4, "Напряжён",          "red"
    return           5, "Сильный стресс",        "bright_red"

def activity(state: State):
    """(подпись, эмодзи) по дисперсии магнитуды акселерометра"""
    if len(state.accel_mag_hist) < 5:
        return "Определяю...", "⏳"
    mags = list(state.accel_mag_hist)
    mean = sum(mags) / len(mags)
    var  = sum((m - mean) ** 2 for m in mags) / len(mags)
    if var < 2_000:    return "Сидишь / лежишь",         "🧘"
    if var < 20_000:   return "Ходишь",                   "🚶"
    return                    "Активно двигаешься",        "🏃"

def wrist_pos(state: State) -> str:
    x, y, z = state.accel_x, state.accel_y, state.accel_z
    mag = math.sqrt(x ** 2 + y ** 2 + z ** 2) or 1
    ax, ay, az = abs(x) / mag, abs(y) / mag, abs(z) / mag
    if   az > 0.7: return "горизонтально" if z < 0 else "перевёрнута"
    elif ay > 0.7: return "вертикально ↑" if y > 0 else "вертикально ↓"
    elif ax > 0.7: return "повёрнута боком"
    return "в движении"

def temp_trend(state: State) -> str:
    h = list(state.temp_history)
    if len(h) < 10: return ""
    d = sum(h[-5:]) / 5 - sum(h[:5]) / 5
    if d >  0.15: return " ↗"
    if d < -0.15: return " ↘"
    return " →"

# ── Искра-график (sparkline) ──────────────────────────────────────────────────
_SPARK = " ▁▂▃▄▅▆▇█"

def sparkline(vals, width: int = 52) -> str:
    if not vals:
        return " " * width
    v = list(vals)
    lo, hi = min(v), max(v)
    rng = hi - lo or 1
    chars = [_SPARK[int((x - lo) / rng * (len(_SPARK) - 1))] for x in v[-width:]]
    return ("" .join([" "] * (width - len(chars))) + "".join(chars))

# ── Цветовая логика ───────────────────────────────────────────────────────────

def hr_color(bpm: Optional[float]) -> str:
    if bpm is None:  return "dim"
    if bpm < 55:     return "cyan"
    if bpm < 100:    return "bright_green"
    if bpm < 140:    return "yellow"
    return "bright_red"

def spo2_color(v: Optional[int]) -> str:
    if v is None:  return "dim"
    if v >= 95:    return "bright_green"
    if v >= 90:    return "yellow"
    return "bright_red"

# ── UI: построение экрана ─────────────────────────────────────────────────────

def panel_vitals(s: State) -> Table:
    """Три плитки: Пульс | SpO2 | Температура"""
    row = Table.grid(padding=(0, 1), expand=True)
    row.add_column(ratio=3)
    row.add_column(ratio=2)
    row.add_column(ratio=2)

    # — Пульс —
    hr_val = f"{s.hr:.0f}" if s.hr else "—"
    hc     = hr_color(s.hr)
    rr_str = f"RR: {s.rr_ms} ms" if s.rr_ms else "RR: —"
    hr_t   = Text()
    hr_t.append(f"\n  {hr_val} ", style=f"bold {hc}")
    hr_t.append("BPM\n",          style=hc)
    hr_t.append(f"  {rr_str}\n",  style="dim")
    row.add_row(
        Panel(hr_t, title="❤  Пульс",   border_style=hc,           box=box.ROUNDED),
        Panel(_spo2_text(s),  title="🫁 SpO2",  border_style=spo2_color(s.spo2), box=box.ROUNDED),
        Panel(_temp_text(s),  title="🌡 Кожа",  border_style="magenta",          box=box.ROUNDED),
    )
    return row

def _spo2_text(s: State) -> Text:
    val = f"{s.spo2}%" if s.spo2 else "—"
    c   = spo2_color(s.spo2)
    # 10 кружков
    filled = s.spo2 // 10 if s.spo2 else 0
    dots   = "●" * filled + "○" * (10 - filled)
    t = Text()
    t.append(f"\n  {val}\n", style=f"bold {c}")
    t.append(f"  {dots}\n",  style=c)
    return t

def _temp_text(s: State) -> Text:
    val   = f"{s.skin_temp:.1f}°C" if s.skin_temp else "—"
    trend = temp_trend(s)
    t = Text()
    t.append(f"\n  {val}{trend}\n", style="bold magenta")
    if s.skin_temp:
        t.append(f"  кожа\n", style="dim")
    return t

def panel_stress(s: State) -> Panel:
    val = rmssd(s.rr_history)
    lvl, label, color = stress_from_rmssd(val)
    rmssd_str = f"{val:.1f} ms" if val else "—"

    bar_filled = "█" * lvl + "░" * (5 - lvl)

    t = Text()
    t.append(f"  RMSSD: {rmssd_str}   ", style="dim")
    t.append(f"[{bar_filled}]",          style=color)
    t.append(f"  Уровень {lvl}/5 — ")
    t.append(label + "\n",               style=f"bold {color}")
    t.append("  ↑ высокий RMSSD = меньше стресса\n", style="dim")
    return Panel(t, title="🧠 Стресс / HRV (RMSSD)", border_style=color, box=box.ROUNDED)

def panel_activity(s: State) -> Panel:
    act, emoji = activity(s)
    wp = wrist_pos(s)
    ppg = ""
    if s.ppg_quality is not None:
        q = s.ppg_quality
        ql = "Отличный" if q > 30000 else "Хороший" if q > 10000 else "Слабый"
        ppg = f"  PPG сигнал: {ql}\n"

    t = Text()
    t.append(f"  {emoji}  {act}\n",                          style="bold")
    t.append(f"  Запястье: {wp}\n",                           style="cyan")
    t.append(f"  Acc  X={s.accel_x:+5d}  Y={s.accel_y:+5d}  Z={s.accel_z:+5d}\n", style="dim")
    if ppg:
        t.append(ppg, style="dim")
    return Panel(t, title="🏃 Активность", border_style="blue", box=box.ROUNDED)

def panel_chart(s: State) -> Panel:
    spark = sparkline(s.hr_history)
    if s.hr_history:
        h   = list(s.hr_history)
        lo, hi, avg = min(h), max(h), sum(h) / len(h)
        stats = f"  мин: {lo:.0f}   среднее: {avg:.0f}   макс: {hi:.0f}"
    else:
        stats = "  Ожидаю данные..."
    t = Text()
    t.append(f"  {spark}\n", style="green")
    t.append(stats + "\n",   style="dim")
    return Panel(t, title="📈 Пульс — последние 60 сек", border_style="green", box=box.ROUNDED)

def build_ui(s: State) -> Table:
    now    = datetime.now().strftime("%H:%M:%S")
    status = "[green]● подключён[/green]" if s.connected else "[red]● нет соединения[/red]"

    root = Table.grid(padding=0, expand=True)
    root.add_column()

    header = Text(justify="center")
    header.append(f"  🩺 WHOOP LIVE DASHBOARD  ·  {s.device_name}  ·  {status}  ·  {now}  ",
                  style="bold white on dark_blue")
    root.add_row(header)
    root.add_row(panel_vitals(s))
    root.add_row(panel_stress(s))
    root.add_row(panel_activity(s))
    root.add_row(panel_chart(s))
    return root

# ── Разбор пакетов ────────────────────────────────────────────────────────────

def handle_std_hr(data: bytearray, s: State):
    if len(data) < 2:
        return
    flags     = data[0]
    hr_format = flags & 0x01
    hr        = data[1] if hr_format == 0 else struct.unpack_from("<H", data, 1)[0]
    s.hr      = float(hr)
    s.hr_history.append(s.hr)

    # RR intervals (bit 4 set, unit: 1/1024 sec)
    has_rr       = (flags >> 4) & 1
    energy_bytes = 2 if (flags >> 3) & 1 else 0
    offset       = (2 if hr_format == 0 else 3) + energy_bytes
    if has_rr and len(data) >= offset + 2:
        rr_raw    = struct.unpack_from("<H", data, offset)[0]
        rr_ms     = int(rr_raw * 1000 / 1024)
        if 200 <= rr_ms <= 2000:
            s.rr_ms = rr_ms
            s.rr_history.append(rr_ms)

def handle_whoop_packet(data: bytes, s: State):
    if len(data) != 96:
        return

    hr_raw = struct.unpack_from("<H", data, 1)[0]
    if 2000 <= hr_raw <= 25000:
        s.hr = hr_raw / 100.0
        s.hr_history.append(s.hr)

    rr_raw = struct.unpack_from("<H", data, 3)[0]
    if 200 <= rr_raw <= 2000:
        s.rr_ms = rr_raw
        s.rr_history.append(rr_raw)

    spo2_raw = data[5]
    if 50 <= spo2_raw <= 100:
        s.spo2 = spo2_raw

    temp_raw = data[6]
    if temp_raw > 0:
        t = temp_raw - 25.0
        if 20.0 <= t <= 45.0:
            s.skin_temp = t
            s.temp_history.append(t)

    s.accel_x    = struct.unpack_from("<h", data, 7)[0]
    s.accel_y    = struct.unpack_from("<h", data, 9)[0]
    s.accel_z    = struct.unpack_from("<h", data, 11)[0]
    s.ppg_quality = struct.unpack_from("<H", data, 18)[0]

    mag = math.sqrt(s.accel_x ** 2 + s.accel_y ** 2 + s.accel_z ** 2)
    s.accel_mag_hist.append(mag)

# ── BLE: сканирование и подключение ───────────────────────────────────────────

async def find_whoop(timeout: float = 15.0) -> Optional[BLEDevice]:
    found: Optional[BLEDevice] = None

    def _cb(device: BLEDevice, adv: AdvertisementData):
        nonlocal found
        name = (adv.local_name or device.name or "").upper()
        if "WHOOP" in name and found is None:
            found = device

    scanner = BleakScanner(detection_callback=_cb)
    await scanner.start()
    loop = asyncio.get_running_loop()
    end  = loop.time() + timeout
    while loop.time() < end:
        if found:
            break
        await asyncio.sleep(0.2)
    await scanner.stop()
    return found

async def ble_loop(s: State):
    """Фоновая задача: ищет WHOOP, подключается, стримит данные."""
    while True:
        device = await find_whoop()
        if not device:
            await asyncio.sleep(5)
            continue

        s.device_name = device.name or str(device.address)
        resp_evt = asyncio.Event()

        def _resp(_, __):         resp_evt.set()
        def _std(_, d: bytearray):  handle_std_hr(d, s)
        def _data(_, d: bytearray): handle_whoop_packet(bytes(d), s)

        try:
            async with BleakClient(device, timeout=20.0) as client:
                s.connected = True

                if any(HR_SERVICE_UUID in sv.uuid.lower() for sv in client.services):
                    await client.start_notify(HR_MEASUREMENT_UUID, _std)

                await client.start_notify(WHOOP_RESP_UUID, _resp)
                await client.start_notify(WHOOP_DATA_UUID, _data)
                try:
                    await client.start_notify(WHOOP_DATA_ALT, _data)
                except Exception:
                    pass

                # handshake + start realtime
                await client.write_gatt_char(WHOOP_CMD_UUID, _cmd(0x05), response=True)
                try: await asyncio.wait_for(resp_evt.wait(), 5.0)
                except asyncio.TimeoutError: pass

                resp_evt.clear()
                await client.write_gatt_char(WHOOP_CMD_UUID, _cmd(0x03), response=True)
                try: await asyncio.wait_for(resp_evt.wait(), 5.0)
                except asyncio.TimeoutError: pass

                while client.is_connected:
                    await asyncio.sleep(1.0)

        except Exception:
            pass
        finally:
            s.connected = False

        await asyncio.sleep(3)  # пауза перед переподключением

# ── Main ──────────────────────────────────────────────────────────────────────

async def main():
    console = Console()
    s = State()

    console.print("\n  🩺 [bold]WHOOP Live Dashboard[/bold]\n")
    console.print("  ⚠  Закрой приложение WHOOP на телефоне!\n", style="yellow")

    asyncio.create_task(ble_loop(s))

    with Live(build_ui(s), console=console, refresh_per_second=2, screen=True) as live:
        try:
            while True:
                live.update(build_ui(s))
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            pass

    console.print("\n  Остановлено.\n")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n  Остановлено.")
