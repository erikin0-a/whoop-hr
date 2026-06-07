#!/usr/bin/env python3
"""
WHOOP Heart Rate Monitor
Подключается к браслету WHOOP по Bluetooth и транслирует пульс в реальном времени.

Установка:
    pip install bleak

Запуск:
    python whoop_hr.py

Важно: закройте приложение WHOOP на телефоне перед запуском!
"""

import asyncio
import struct
import sys
from datetime import datetime
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData


# ── Стандартный BLE Heart Rate Service ──────────────────────────────────────
HR_SERVICE_UUID      = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT_UUID  = "00002a37-0000-1000-8000-00805f9b34fb"

# ── Кастомный WHOOP протокол (4.0 / 5.0) ────────────────────────────────────
WHOOP_CMD_UUID   = "61080001-8d6d-82b8-614a-1c8cb0f8dcc6"  # write
WHOOP_RESP_UUID  = "61080002-8d6d-82b8-614a-1c8cb0f8dcc6"  # notify (ответы)
WHOOP_DATA_UUID  = "61080004-8d6d-82b8-614a-1c8cb0f8dcc6"  # notify (данные)
WHOOP_DATA_ALT   = "61080005-8d6d-82b8-614a-1c8cb0f8dcc6"  # notify (альтернатив)

# ── CRC-32 WHOOP ─────────────────────────────────────────────────────────────
_CRC_POLY    = 0x04C11DB7
_CRC_INIT    = 0xFFFFFFFF
_CRC_XOR_OUT = 0xF43F44AC


def _build_crc_table():
    table = []
    for i in range(256):
        crc = i << 24
        for _ in range(8):
            crc = ((crc << 1) ^ _CRC_POLY if crc & 0x80000000 else crc << 1) & 0xFFFFFFFF
        table.append(crc)
    return table


_CRC_TABLE = _build_crc_table()


def _reflect(value: int, width: int) -> int:
    result = 0
    for i in range(width):
        if value & (1 << i):
            result |= 1 << (width - 1 - i)
    return result


def _crc32_whoop(data: bytes) -> int:
    crc = _CRC_INIT
    for byte in data:
        index = ((crc >> 24) ^ _reflect(byte, 8)) & 0xFF
        crc = ((crc << 8) ^ _CRC_TABLE[index]) & 0xFFFFFFFF
    return _reflect(crc, 32) ^ _CRC_XOR_OUT


def _build_cmd(cmd: int, payload: bytes = b"") -> bytes:
    frame = bytes([0xAA, cmd]) + len(payload).to_bytes(2, "little") + payload
    return frame + _crc32_whoop(frame).to_bytes(4, "little")


# ── Парсеры пакетов ───────────────────────────────────────────────────────────

def parse_standard_hr(data: bytearray) -> Optional[int]:
    """Стандартный BLE Heart Rate Measurement (0x2A37)."""
    if len(data) < 2:
        return None
    hr_format = data[0] & 0x01
    return data[1] if hr_format == 0 else struct.unpack_from("<H", data, 1)[0]


def parse_whoop_hr(data: bytes) -> Optional[float]:
    """96-байтовый realtime-пакет кастомного WHOOP протокола.

    Структура: [0]=sequence, [1:3]=HR*100 uint16 LE, [3:5]=RR ms, ...
    """
    if len(data) != 96:
        return None
    hr_raw = struct.unpack_from("<H", data, 1)[0]
    return hr_raw / 100.0 if 2000 <= hr_raw <= 25000 else None


# ── Отображение ───────────────────────────────────────────────────────────────

def _hr_bar(bpm: float) -> str:
    filled = max(1, min(40, int(bpm / 5)))
    empty  = 40 - filled
    return "█" * filled + "░" * empty


def show_hr(bpm: float):
    now = datetime.now().strftime("%H:%M:%S")
    bar = _hr_bar(bpm)
    line = f"\r\033[K  [{now}]  ❤  {bpm:5.1f} BPM  [{bar}]"
    print(line, end="", flush=True)


# ── Сканирование ──────────────────────────────────────────────────────────────

async def find_whoop(timeout: float = 15.0) -> Optional[BLEDevice]:
    print(f"  Сканирую WHOOP устройства ({timeout:.0f} сек)...")

    found: Optional[BLEDevice] = None

    def _cb(device: BLEDevice, adv: AdvertisementData):
        nonlocal found
        name = (adv.local_name or device.name or "").upper()
        if "WHOOP" in name and found is None:
            found = device
            label = adv.local_name or device.name
            print(f"\n  Найдено: {label}  ({device.address})")

    scanner = BleakScanner(detection_callback=_cb)
    await scanner.start()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if found:
            break
        await asyncio.sleep(0.2)

    await scanner.stop()
    return found


# ── Стандартный BLE HR ────────────────────────────────────────────────────────

async def try_standard_hr(client: BleakClient) -> bool:
    for service in client.services:
        if HR_SERVICE_UUID in service.uuid.lower():
            print("  Стандартный BLE Heart Rate Service найден.")

            def _hr(_, data: bytearray):
                hr = parse_standard_hr(data)
                if hr:
                    show_hr(float(hr))

            await client.start_notify(HR_MEASUREMENT_UUID, _hr)
            return True
    return False


# ── Кастомный WHOOP протокол ──────────────────────────────────────────────────

async def start_whoop_stream(client: BleakClient):
    print("  Кастомный WHOOP протокол.")

    resp_event = asyncio.Event()

    def _resp(_, __):
        resp_event.set()

    def _data(_, data: bytearray):
        hr = parse_whoop_hr(bytes(data))
        if hr:
            show_hr(hr)

    await client.start_notify(WHOOP_RESP_UUID, _resp)
    await client.start_notify(WHOOP_DATA_UUID, _data)

    try:
        await client.start_notify(WHOOP_DATA_ALT, _data)
    except Exception:
        pass  # характеристика может отсутствовать

    # Handshake (0x05)
    resp_event.clear()
    await client.write_gatt_char(WHOOP_CMD_UUID, _build_cmd(0x05), response=True)
    try:
        await asyncio.wait_for(resp_event.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        print("\n  Предупреждение: нет ответа на handshake, продолжаю...")

    # Запуск realtime стриминга (0x03)
    resp_event.clear()
    await client.write_gatt_char(WHOOP_CMD_UUID, _build_cmd(0x03), response=True)
    try:
        await asyncio.wait_for(resp_event.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        print("\n  Предупреждение: нет подтверждения стриминга, жду данные...")


async def debug_services(client: BleakClient):
    """Печатает все сервисы и характеристики — полезно при отладке."""
    print("\n  Сервисы и характеристики устройства:")
    for service in client.services:
        print(f"\n  Service: {service.uuid}")
        for char in service.characteristics:
            print(f"    Char: {char.uuid}  [{', '.join(char.properties)}]")


# ── Главная логика ────────────────────────────────────────────────────────────

async def main():
    print()
    print("  ┌─────────────────────────────────┐")
    print("  │   WHOOP Heart Rate Monitor      │")
    print("  └─────────────────────────────────┘")
    print()
    print("  ⚠  Закройте приложение WHOOP на телефоне!")
    print()

    device = await find_whoop()
    if not device:
        print("\n  Устройство WHOOP не найдено. Проверьте:")
        print("    • Браслет надет и активен")
        print("    • Приложение WHOOP закрыто на телефоне")
        print("    • Bluetooth включён на этом компьютере")
        sys.exit(1)

    print(f"\n  Подключаюсь к {device.name}...")

    try:
        async with BleakClient(device, timeout=20.0) as client:
            print(f"  Подключён! Для остановки нажмите Ctrl+C.\n")

            # 1. Пробуем стандартный BLE HR (проще, не нужна авторизация)
            if not await try_standard_hr(client):
                # 2. Кастомный WHOOP протокол
                try:
                    await start_whoop_stream(client)
                except Exception as e:
                    print(f"\n  Не удалось запустить стриминг: {e}")
                    await debug_services(client)
                    return

            print("  Ожидаю данные пульса...\n")

            while client.is_connected:
                await asyncio.sleep(1.0)

    except Exception as e:
        print(f"\n  Ошибка подключения: {e}")
        sys.exit(1)

    print("\n\n  Отключён.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\n  Остановлено.")
