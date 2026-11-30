"""
Связь с окном VPN Split Tunnel (если оно установлено)
-----------------------------------------------------
Виджет работает сам по себе с любым VPN. Но если на компьютере есть VPN Split Tunnel
(отдельное приложение: какие сервисы через VPN, а какие напрямую), виджет берёт у него:
  • режим («только Claude, Telegram», «РФ мимо VPN» …) — строкой под страной;
  • индекс интерфейса VPN: в выборочном режиме сплит снимает маршруты «весь интернет через VPN»,
    и по таблице маршрутов VPN уже не найти — а сплит его знает точно;
  • сервисы, которым окно отключило интернет из-за страны выхода («Claude без интернета»).

Как они общаются (без сети и без опросов):
  • %LOCALAPPDATA%\\vpn-split-tunnel\\state.json — состояние; окно пишет его атомарно,
    виджет просыпается по изменению папки;
  • app.json там же — как запустить окно (путь к его лаунчеру), даже когда оно закрыто;
  • «мьютекс жизни» Local\\VpnSplitTunnel.Alive — окно держит его, пока живо; когда
    процесс окна завершается (даже аварийно), ожидающий виджет сразу просыпается;
  • событие Local\\VpnSplitTunnel.Show — «покажи окно» (оно может работать скрытым).

Этот формат может писать и любая другая программа сплит-туннеля. Поля state.json
(все необязательные, кроме running):
  "running": true, "updated": метка времени, "applying": настройки применяются,
  "vpn": VPN подключён, "mode": "all" | "selective" | "direct",
  "via_vpn": ["Claude", "Telegram"] — что идёт через VPN в выборочном режиме,
  "rest_direct": выключено только «остальное», "ru_direct": российские сайты мимо VPN,
  "vpn_if_index": индекс интерфейса VPN, "blocked": [{"name": "Claude"}] — сервисы без интернета.
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
from pathlib import Path

SPLIT_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "vpn-split-tunnel"
STATE_PATH = SPLIT_DIR / "state.json"
APP_PATH = SPLIT_DIR / "app.json"
ALIVE_MUTEX_NAME = "Local\\VpnSplitTunnel.Alive"
SHOW_EVENT_NAME = "Local\\VpnSplitTunnel.Show"

ERROR_FILE_NOT_FOUND = 2
SYNCHRONIZE = 0x00100000
EVENT_MODIFY_STATE = 0x0002

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.OpenMutexW.restype = wt.HANDLE
_k32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_k32.OpenEventW.restype = wt.HANDLE
_k32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_k32.SetEvent.argtypes = [wt.HANDLE]
_k32.CloseHandle.argtypes = [wt.HANDLE]


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read_state() -> dict:
    """Состояние окна сплита ({} — файла нет или он битый)."""
    return _read_json(STATE_PATH)


def launcher() -> Path | None:
    """Чем запускать окно сплита (его run-split.vbs) — или None, если оно не установлено."""
    path = _read_json(APP_PATH).get("launch")
    if path and Path(path).exists():
        return Path(path)
    return None


def open_alive_mutex():
    """Открыть «мьютекс жизни» окна только для ожидания.

    Возвращает (handle, код ошибки): (handle, 0) — окно запущено; (None, ERROR_FILE_NOT_FOUND) —
    окна нет (или оно упало); другой код (например, 5 — нет доступа) — мьютекс есть, но не открыть.
    """
    handle = _k32.OpenMutexW(SYNCHRONIZE, False, ALIVE_MUTEX_NAME)
    return (handle or None), (0 if handle else ctypes.get_last_error())


def signal_show() -> bool:
    """Попросить запущенное окно сплита показаться. False — окно не запущено."""
    handle = _k32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
    if not handle:
        return False
    _k32.SetEvent(handle)
    _k32.CloseHandle(handle)
    return True
