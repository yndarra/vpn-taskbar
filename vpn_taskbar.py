"""
VPN на панели задач
-------------------
Надпись на свободной части панели задач Windows 11 — на КАЖДОМ мониторе, где есть панель:
значки по центру — надпись слева, значки слева — справа, у трея (или как задано в config.json).
  • VPN работает — значок щита, страна и город внешнего IP (любой VPN, любой протокол);
    при смене VPN (подключение, другой сервер) по надписи пробегает цветная волна;
  • VPN нет — значок глобуса и текущее местоположение; нет сети — «Нет интернета»;
  • установлен и запущен VPN Split Tunnel (отдельное приложение, см. split_link.py) —
    его режим («только Claude, Telegram» …) и сервисы без интернета; надписи нижней
    строки сменяют друг друга по буквам.
На мониторе с полноэкранной игрой/видео надпись прячется, на остальных остаётся.

Нагрузки в фоне нет: процесс спит, пока Windows не сообщит о событии
(изменились маршруты или адреса, окно сплит-туннеля что-то записало или закрылось).
Страну спрашивает у ip-api.com только при новом подключении VPN — через сам туннель.

Щелчок по надписи — меню: IP и провайдер, «Обновить», «Скопировать IP»,
«Открыть панель VPN» (если задана в config.json), «Открыть VPN Split Tunnel», «Закрыть виджет».
Язык надписей — как у Windows (русский или английский), можно задать в config.json.
"""

import ctypes
import ctypes.wintypes as wt
import http.client
import ipaddress
import json
import os
import threading
import time
import traceback
import winreg
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

import socket
import ssl

import split_link
from vpn_detect import (GEO_HOST, read_routes, find_vpn, interface_present, interface_ipv4, pin_to_interface,
                        resolve_without_windows_dns)

# ─── Настройки ─────────────────────────────────────────────────────────────

PROJECT_DIR = Path(__file__).resolve().parent
# Своя папка виджета: журнал ошибок и значки ярлыков
STATE_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "vpn-taskbar"
LOG_PATH = STATE_DIR / "taskbar.log"
LOG_MAX_BYTES = 200_000  # журнал только для ошибок; больше — начинаем заново

# Необязательные настройки — config.json рядом со скриптом (в репозиторий не попадает,
# образец — config.example.json):
#   "language":  "auto" | "ru" | "en"   — язык надписей и названий стран;
#   "show_city": true | false           — показывать город после страны;
#   "position":  "auto" | "left" | "right" — где надпись: auto — значки по центру → слева,
#                                          значки слева → справа, у трея;
#   "panel_url": "http://…"             — пункт меню «Открыть панель VPN»: веб-страница
#                                          настроек твоего VPN-сервиса, если она у него есть.
CONFIG_PATH = PROJECT_DIR / "config.json"


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


CONFIG = load_config()

# Страна по IP: ip-api.com отдаёт названия по-русски или по-английски (lang=…), ключ не нужен.
GEO_FIELDS = "status,message,country,countryCode,city,isp,query"
GEO_TIMEOUT_SEC = 8
# Первая попытка — через 2 с после последнего изменения маршрутов (VPN ставит их пачкой),
# дальше, если не вышло, — чуть реже, но не дольше 2 минут между попытками (раньше последняя
# пауза была 5 минут — столько после включения ПК и висело «Страна не определена»).
# Всего около 4 минут попыток; после последней ждём следующего события сети.
GEO_RETRY_DELAYS = [2, 4, 8, 15, 30, 60, 120]
# Контрольная проверка маршрутов без событий — раз в 30 минут (дёшево: без сети)
SAFETY_RECHECK_SEC = 1800
# Пачка изменений маршрутов — ждём секунду тишины и проверяем один раз
SETTLE_SEC = 1.0

PANEL_URL = CONFIG.get("panel_url") or ""
SHOW_CITY = CONFIG.get("show_city", True)
POSITION = CONFIG.get("position", "auto")

# Цветная волна при смене VPN: сколько длится и как часто перерисовываем (≈60 кадров/с).
# Таймер работает только эти полторы секунды — в остальное время процесс спит.
ANIM_DURATION_SEC = 1.6
ANIM_FRAME_MS = 16
# Цвета волны слева направо: бирюзовый → фиолетовый → розовый → янтарный
ANIM_STOPS = [(0, 229, 255), (124, 77, 255), (255, 64, 129), (255, 196, 0)]
# В одной надписи — не больше стольких названий; длиннее — следующая надпись «и …»
SPLIT_MAX_NAMES = 3

# Смена надписей «по буквам» — как у занятых кнопок в media-study: старый текст стирается
# с конца (буквы уходят вниз и гаснут), новый печатается с начала (буквы вырастают снизу).
# Места невидимые буквы не освобождают — надпись не прыгает по ширине.
TEXT_ERASE_SEC = 0.65    # стирание всей строки (любой длины)
TEXT_TYPE_SEC = 0.75     # печать всей строки
LETTER_MOVE_SEC = 0.24   # одна буква уезжает вниз / поднимается на место
LETTER_FADE_SEC = 0.16   # и гаснет / проявляется
LETTER_DROP = 0.85       # насколько глубоко уходит буква (доля высоты шрифта)
# Нижняя строка: если надписей несколько («Claude без интернета», «Сплит: …»),
# они сменяют друг друга — каждая держится столько секунд
PHRASE_HOLD_SEC = 4.0


def _ui_language() -> str:
    """«ru», если язык интерфейса Windows русский (или так задано в config.json), иначе «en»."""
    lang = CONFIG.get("language", "auto")
    if lang in ("ru", "en"):
        return lang
    try:
        primary = ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF
        return "ru" if primary == 0x19 else "en"  # 0x19 — LANG_RUSSIAN
    except (AttributeError, OSError):
        return "en"


LANG = _ui_language()
STRINGS = {
    "ru": {
        "detecting": "Определяю страну…",
        "locating": "Определяю местоположение…",
        "no_internet": "Нет интернета",
        "service_offline": "{} без интернета",
        "unknown": "Страна не определена",
        "split_applying": "Сплит: применяю…",
        "split_waiting": "Сплит: ждёт VPN",
        "split_direct": "Сплит: всё мимо VPN",
        "split_ru": "Сплит: РФ мимо VPN",
        "split_only": "Сплит: только {}",
        "split_more": "Сплит: и {}",
        "split_rest": "Сплит: остальное мимо VPN",
        "blocked": "Без интернета: {}",
        "blocked_item": "{} — без интернета (страна: {})",
        "refresh": "Обновить страну",
        "copy_ip": "Скопировать IP",
        "panel": "Открыть панель VPN",
        "open_split": "Открыть VPN Split Tunnel",
        "exit": "Закрыть виджет (до следующего входа)",
    },
    "en": {
        "detecting": "Detecting country…",
        "locating": "Detecting location…",
        "no_internet": "No internet",
        "service_offline": "{}: no internet",
        "unknown": "Country unknown",
        "split_applying": "Split: applying…",
        "split_waiting": "Split: waiting for VPN",
        "split_direct": "Split: nothing via VPN",
        "split_ru": "Split: Russian sites direct",
        "split_only": "Split: only {}",
        "split_more": "Split: and {}",
        "split_rest": "Split: everything else direct",
        "blocked": "No internet: {}",
        "blocked_item": "{} — no internet (country: {})",
        "refresh": "Refresh country",
        "copy_ip": "Copy IP",
        "panel": "Open VPN panel",
        "open_split": "Open VPN Split Tunnel",
        "exit": "Close widget (until next sign-in)",
    },
}
T = STRINGS[LANG]
GEO_PATH = f"/json/?lang={LANG}&fields={GEO_FIELDS}"

# Размеры в «логических» пикселях (при 100 % масштаба), умножаются на DPI/96
MARGIN_LEFT = 4      # от левого края панели до подсветки
MARGIN_RIGHT = 6     # от надписи до трея (при положении справа)
# На панелях остальных мониторов трея нет, справа только часы: их ширина ≈ дата + отступы
CLOCK_SAMPLE = "00.00.0000"
CLOCK_PAD = 34
PAD_X = 8            # внутренний отступ подсветки слева и справа
ICON_SIZE = 16       # значок (как у значков в трее)
ICON_GAP = 8         # между значком и текстом
FONT_SIZE = 12       # как у часов Windows 11
LINE_STEP = 16       # расстояние между базовыми линиями двух строк (как у часов)
HOVER_INSET_Y = 4    # подсветка при наведении — чуть ниже и выше краёв панели
HOVER_RADIUS = 4

FONT_TEXT = r"C:\Windows\Fonts\SegUIVar.ttf"      # Segoe UI Variable — шрифт панели Windows 11
FONT_TEXT_FALLBACK = r"C:\Windows\Fonts\segoeui.ttf"
FONT_ICONS = r"C:\Windows\Fonts\SegoeIcons.ttf"   # Segoe Fluent Icons
FONT_ICONS_FALLBACK = r"C:\Windows\Fonts\segmdl2.ttf"
GLYPH_VPN = "\ue705"    # щит с замком — «VPN» в Segoe Fluent Icons
GLYPH_SPLIT = "\uf003"  # линия, расходящаяся на две, — «разветвление»
GLYPH_GLOBE = "\ue774"  # глобус — VPN нет, показываем текущее местоположение
# Усиление контраста текста, как у DirectWrite (гамма ≈ 1,4): полутона на краях букв плотнее
TEXT_GAMMA = 1.4
_TEXT_GAMMA_LUT = [round(255 * (i / 255) ** (1 / TEXT_GAMMA)) for i in range(256)]


def log(msg: str):
    """Запись в журнал (только ошибки и важные события; файл не растёт бесконечно)."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            LOG_PATH.unlink()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


# ─── Windows API ───────────────────────────────────────────────────────────

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
iphlpapi = ctypes.WinDLL("iphlpapi", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
HOST_TITLE = "VPN Taskbar Host"
WM_SETTINGCHANGE = 0x001A
WM_MOUSEACTIVATE = 0x0021
WM_DISPLAYCHANGE = 0x007E
WM_NCHITTEST = 0x0084
WM_MOUSEMOVE = 0x0200
WM_LBUTTONUP = 0x0202
WM_RBUTTONUP = 0x0205
WM_MOUSELEAVE = 0x02A3
WM_DPICHANGED = 0x02E0
WM_NULL = 0x0000
WM_APP = 0x8000
WM_APP_UPDATE = WM_APP + 1   # поток наблюдения: «состояние изменилось, перерисуй»
WM_APP_BAR = WM_APP + 2      # уведомления «панели приложения» (полноэкранные игры/видео)

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020
GWL_EXSTYLE = -20
DWMWA_CLOAKED = 14  # окно «спрятано» системой (другой рабочий стол, свёрнутое UWP)
HWND_TOPMOST = -1
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW, SWP_NOOWNERZORDER = 0x1, 0x2, 0x10, 0x40, 0x200
MA_NOACTIVATE = 3
HTCLIENT = 1
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOWNORMAL = 1
ULW_ALPHA = 2
AC_SRC_ALPHA = 1
TME_LEAVE = 0x00000002
IDC_ARROW = 32512
ERROR_ALREADY_EXISTS = 183

TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
TPM_RETURNCMD = 0x0100
TPM_NONOTIFY = 0x0080
MF_STRING = 0x0000
MF_GRAYED = 0x0001
MF_SEPARATOR = 0x0800

ABM_NEW = 0x0
ABM_REMOVE = 0x1
ABN_FULLSCREENAPP = 0x2

WAIT_OBJECT_0 = 0x0
WAIT_ABANDONED_0 = 0x80
WAIT_TIMEOUT = 0x102
INFINITE = 0xFFFFFFFF
FILE_NOTIFY_CHANGE_FILE_NAME = 0x01
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x10
INVALID_HANDLE = wt.HANDLE(-1).value
AF_INET = 2

WM_TIMER = 0x0113
TIMER_ANIM = 1      # кадры анимаций (цветная волна, смена надписей по буквам)
TIMER_RESYNC = 2    # повторный поиск панелей задач после подключения/отключения монитора
TIMER_PHRASE = 3    # пора показать следующую надпись нижней строки
TIMER_RESYNC_LATE = 4  # ещё один поиск панелей — позже (после сна мониторов проводник не торопится)
WM_POWERBROADCAST = 0x0218
PBT_APMRESUMESUSPEND = 0x0007    # компьютер проснулся (сон, гибернация)
PBT_APMRESUMEAUTOMATIC = 0x0012
EVENT_OBJECT_DESTROY = 0x8001     # окно уничтожено
EVENT_OBJECT_SHOW = 0x8002        # окно показано (новая панель задач на мониторе)
EVENT_SYSTEM_FOREGROUND = 0x0003   # сменилось активное окно
EVENT_SYSTEM_MOVESIZEEND = 0x000B  # окно перетащили/растянули
EVENT_OBJECT_LOCATIONCHANGE = 0x800B  # окно сдвинулось или сменило размер (здесь — трей)
OBJID_WINDOW = 0
WINEVENT_OUTOFCONTEXT = 0x0000     # события приходят в наш поток сообщений, в чужие процессы не лезем
WINEVENT_SKIPOWNPROCESS = 0x0002
MONITOR_DEFAULTTONEAREST = 2
# Классы панелей задач: главная и на остальных мониторах
TASKBAR_CLASSES = ("Shell_TrayWnd", "Shell_SecondaryTrayWnd")
# Окна оболочки, которые не считаем «полноэкранным приложением»
SHELL_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd")


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


WINEVENTPROC = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
ENUMWINDOWSPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("dwFlags", wt.DWORD), ("hwndTrack", wt.HWND),
                ("dwHoverTime", wt.DWORD)]


class APPBARDATA(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uCallbackMessage", wt.UINT),
                ("uEdge", wt.UINT), ("rc", wt.RECT), ("lParam", wt.LPARAM)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", wt.POINT), ("lPrivate", wt.DWORD)]


def _sig(func, restype, *argtypes):
    """Типы аргументов и результата: без них ctypes обрежет 64-битные handle до 32 бит."""
    func.restype = restype
    func.argtypes = list(argtypes)


_sig(user32.DefWindowProcW, LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(user32.RegisterClassExW, wt.ATOM, ctypes.POINTER(WNDCLASSEXW))
_sig(user32.CreateWindowExW, wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p)
_sig(user32.DestroyWindow, wt.BOOL, wt.HWND)
_sig(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
_sig(user32.IsWindow, wt.BOOL, wt.HWND)
_sig(user32.GetMessageW, wt.BOOL, ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT)
_sig(user32.TranslateMessage, wt.BOOL, ctypes.POINTER(MSG))
_sig(user32.DispatchMessageW, LRESULT, ctypes.POINTER(MSG))
_sig(user32.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_sig(user32.PostQuitMessage, None, ctypes.c_int)
_sig(user32.FindWindowW, wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
_sig(user32.FindWindowExW, wt.HWND, wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
_sig(user32.IsWindowVisible, wt.BOOL, wt.HWND)
_sig(user32.GetWindowThreadProcessId, wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_sig(user32.GetWindowRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_sig(user32.GetDpiForWindow, wt.UINT, wt.HWND)
_sig(user32.RegisterWindowMessageW, wt.UINT, wt.LPCWSTR)
_sig(user32.GetDC, wt.HDC, wt.HWND)
_sig(user32.ReleaseDC, ctypes.c_int, wt.HWND, wt.HDC)
_sig(user32.UpdateLayeredWindow, wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
     wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD)
_sig(user32.TrackMouseEvent, wt.BOOL, ctypes.POINTER(TRACKMOUSEEVENT))
_sig(user32.LoadCursorW, wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p)
_sig(user32.CreatePopupMenu, wt.HMENU)
_sig(user32.AppendMenuW, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR)
_sig(user32.TrackPopupMenu, wt.BOOL, wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p)
_sig(user32.DestroyMenu, wt.BOOL, wt.HMENU)
_sig(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
_sig(user32.GetCursorPos, wt.BOOL, ctypes.POINTER(wt.POINT))
_sig(user32.OpenClipboard, wt.BOOL, wt.HWND)
_sig(user32.EmptyClipboard, wt.BOOL)
_sig(user32.SetClipboardData, wt.HANDLE, wt.UINT, wt.HANDLE)
_sig(user32.CloseClipboard, wt.BOOL)
_sig(user32.SetTimer, ctypes.c_size_t, wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p)
_sig(user32.KillTimer, wt.BOOL, wt.HWND, ctypes.c_size_t)
_sig(user32.SetWinEventHook, wt.HANDLE, wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD, wt.DWORD, wt.DWORD)
_sig(user32.UnhookWinEvent, wt.BOOL, wt.HANDLE)
_sig(user32.EnumWindows, wt.BOOL, ENUMWINDOWSPROC, wt.LPARAM)
_sig(user32.GetClassNameW, ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_sig(user32.GetForegroundWindow, wt.HWND)
_sig(user32.MonitorFromWindow, wt.HANDLE, wt.HWND, wt.DWORD)
_sig(user32.GetMonitorInfoW, wt.BOOL, wt.HANDLE, ctypes.POINTER(MONITORINFO))
_sig(gdi32.CreateCompatibleDC, wt.HDC, wt.HDC)
_sig(gdi32.CreateDIBSection, wt.HBITMAP, wt.HDC, ctypes.POINTER(BITMAPINFOHEADER), wt.UINT,
     ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD)
_sig(gdi32.SelectObject, wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_sig(gdi32.DeleteObject, wt.BOOL, wt.HGDIOBJ)
_sig(gdi32.DeleteDC, wt.BOOL, wt.HDC)
_sig(kernel32.GetModuleHandleW, wt.HMODULE, wt.LPCWSTR)
_sig(kernel32.CreateMutexW, wt.HANDLE, ctypes.c_void_p, wt.BOOL, wt.LPCWSTR)
_sig(kernel32.ReleaseMutex, wt.BOOL, wt.HANDLE)
_sig(kernel32.CreateEventW, wt.HANDLE, ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
_sig(kernel32.SetEvent, wt.BOOL, wt.HANDLE)
_sig(kernel32.CloseHandle, wt.BOOL, wt.HANDLE)
_sig(kernel32.WaitForMultipleObjects, wt.DWORD, wt.DWORD, ctypes.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD)
_sig(kernel32.FindFirstChangeNotificationW, wt.HANDLE, wt.LPCWSTR, wt.BOOL, wt.DWORD)
_sig(kernel32.FindNextChangeNotification, wt.BOOL, wt.HANDLE)
_sig(kernel32.GlobalAlloc, wt.HGLOBAL, wt.UINT, ctypes.c_size_t)
_sig(kernel32.GlobalLock, ctypes.c_void_p, wt.HGLOBAL)
_sig(kernel32.GlobalUnlock, wt.BOOL, wt.HGLOBAL)
_sig(kernel32.GlobalFree, wt.HGLOBAL, wt.HGLOBAL)
_sig(shell32.SHAppBarMessage, ctypes.c_size_t, wt.DWORD, ctypes.POINTER(APPBARDATA))
_sig(shell32.ShellExecuteW, wt.HINSTANCE, wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_int)

# Уведомления об изменении маршрутов и IP-адресов: Windows вызывает колбэк из своего потока
_NOTIFY_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
_sig(iphlpapi.NotifyRouteChange2, wt.DWORD, ctypes.c_ushort, _NOTIFY_CALLBACK, ctypes.c_void_p,
     ctypes.c_ubyte, ctypes.POINTER(wt.HANDLE))
_sig(iphlpapi.NotifyUnicastIpAddressChange, wt.DWORD, ctypes.c_ushort, _NOTIFY_CALLBACK, ctypes.c_void_p,
     ctypes.c_ubyte, ctypes.POINTER(wt.HANDLE))
_sig(iphlpapi.CancelMibChangeNotify2, wt.DWORD, wt.HANDLE)


def set_dpi_awareness():
    """Чёткость на любом масштабе: координаты и шрифты — в настоящих пикселях монитора."""
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except (AttributeError, OSError):
        pass


def allow_dark_menus():
    """Тёмное контекстное меню, когда в Windows тёмная тема (недокументированные функции
    uxtheme: SetPreferredAppMode = №135, FlushMenuThemes = №136; есть в Windows 10 1903+)."""
    try:
        uxtheme = ctypes.WinDLL("uxtheme")
        set_mode = uxtheme[135]
        set_mode.argtypes = [ctypes.c_int]
        set_mode.restype = ctypes.c_int
        set_mode(1)  # AllowDark: меню следует теме приложений
        flush = uxtheme[136]
        flush.argtypes = []
        flush()
    except (AttributeError, OSError):
        pass


def taskbar_is_light() -> bool:
    """Светлая ли панель задач (в Windows 11 она следует «режиму Windows», не приложений)."""
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        return bool(winreg.QueryValueEx(key, "SystemUsesLightTheme")[0])
    except OSError:
        return False


# ─── Страна по IP ──────────────────────────────────────────────────────────

# Запасной сервис страны — ipwho.is (HTTPS, названия на нужном языке, ключ не нужен).
# ip-api.com отвечает не из всех сетей: у пользователя из России напрямую, без VPN, запрос
# к нему уходит в таймаут — и без запасного сервиса виджет не мог показать местоположение.
GEO_FALLBACK_HOST = "ipwho.is"


class _PinnedConnection(http.client.HTTPConnection):
    """HTTP(S)-соединение строго через один интерфейс: сокет привязан к его адресу
    и закреплён за ним (IP_UNICAST_IF) — пакеты не уйдут через другой адаптер."""

    def __init__(self, host: str, if_index: int, source_ip: str, timeout: float, tls: bool = False):
        super().__init__(host, 443 if tls else 80, timeout=timeout)
        self._if_index = if_index
        self._source_ip = source_ip
        # HTTPS — тот же HTTP поверх TLS: оборачиваем свой закреплённый сокет сами
        self._tls = ssl.create_default_context() if tls else None

    def connect(self):
        try:
            address = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
        except socket.gaierror:
            # DNS Windows не отвечает (бывает первые минуты после подключения VPN) —
            # спрашиваем публичный DNS сами (см. resolve_without_windows_dns)
            address = (resolve_without_windows_dns(self.host, self._if_index, self._source_ip), self.port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            pin_to_interface(sock, self._if_index)
            sock.bind((self._source_ip, 0))
            sock.connect(address)
            if self._tls:
                sock = self._tls.wrap_socket(sock, server_hostname=self.host)
        except OSError:  # ssl.SSLError — тоже OSError
            sock.close()
            raise
        self.sock = sock


def _get_json(conn: http.client.HTTPConnection, path: str) -> dict:
    try:
        conn.request("GET", path, headers={"User-Agent": "vpn-taskbar/1.0", "Connection": "close"})
        resp = conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _windows_country_name(code: str) -> str | None:
    """Короткое название страны из самой Windows («Россия», а не «Российская Федерация», как
    пишет ipwho.is) — только если язык Windows совпадает с языком виджета, иначе None."""
    if not code:
        return None
    try:
        k32 = ctypes.windll.kernel32
        if {"ru": 0x19, "en": 0x09}.get(LANG) != k32.GetUserDefaultUILanguage() & 0x3FF:
            return None
        buf = ctypes.create_unicode_buffer(128)
        if k32.GetGeoInfoEx(code, 8, buf, 128) > 0:  # 8 — GEO_FRIENDLYNAME (Windows 10+)
            return buf.value or None
    except (AttributeError, OSError):
        pass
    return None


def _geo_ip_api(if_index: int, source_ip: str) -> dict:
    data = _get_json(_PinnedConnection(GEO_HOST, if_index, source_ip, GEO_TIMEOUT_SEC), GEO_PATH)
    if data.get("status") != "success":
        raise RuntimeError(data.get("message") or "ошибка")
    return data


def _geo_ipwho(if_index: int, source_ip: str) -> dict:
    """ipwho.is — ответ приводим к виду ip-api.com (country, countryCode, city, isp, query)."""
    data = _get_json(_PinnedConnection(GEO_FALLBACK_HOST, if_index, source_ip, GEO_TIMEOUT_SEC, tls=True),
                     f"/?lang={LANG}")
    if not data.get("success"):
        raise RuntimeError(data.get("message") or "ошибка")
    code = (data.get("country_code") or "").upper()
    return {
        "status": "success",
        "country": _windows_country_name(code) or data.get("country") or code,
        "countryCode": code,
        "city": data.get("city") or "",
        "isp": (data.get("connection") or {}).get("isp") or "",
        "query": data.get("ip") or "",
    }


GEO_SOURCES = [(GEO_HOST, _geo_ip_api), (GEO_FALLBACK_HOST, _geo_ipwho)]
# Какой сервис ответил в прошлый раз через этот интерфейс — его спрашиваем первым
# (чтобы без VPN не ждать каждый раз таймаут ip-api.com)
_last_good_source: dict[int, str] = {}


def fetch_geo(if_index: int, source_ip: str) -> dict:
    """Спросить страну нашего внешнего IP строго через интерфейс if_index: с VPN — через туннель,
    без VPN — через основное подключение. Сначала ip-api.com, не ответил — ipwho.is.

    Если через VPN запрос не проходит, мы покажем «не определена», а не страну провайдера
    (страну без VPN показывать нельзя).
    """
    preferred = _last_good_source.get(if_index)
    order = sorted(GEO_SOURCES, key=lambda source: source[0] != preferred)
    errors = []
    for name, source in order:
        try:
            data = source(if_index, source_ip)
            _last_good_source[if_index] = name
            return data
        except Exception as e:  # сеть, таймаут, неожиданный ответ — пробуем следующий сервис
            errors.append(f"{name}: {e}")
    raise RuntimeError("; ".join(errors))


def _is_public(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


# ─── Наблюдение за VPN и сплит-туннелем (фоновый поток) ────────────────────

class Watcher(threading.Thread):
    """Спит в WaitForMultipleObjects и просыпается только по событиям Windows:
      • изменилась таблица маршрутов или IP-адреса (VPN подключился/отключился/сменил сервер);
      • окно сплит-туннеля записало файл состояния (сменился режим);
      • окно сплит-туннеля закрылось («мьютекс жизни» брошен);
      • попросили обновить (меню) или выйти.
    Результат кладёт в app.view и будит окно сообщением WM_APP_UPDATE.
    """

    def __init__(self, app: "TaskbarWidget"):
        super().__init__(daemon=True)
        self.app = app
        self.stop_event = kernel32.CreateEventW(None, False, False, None)
        self.net_event = kernel32.CreateEventW(None, False, False, None)
        self.refresh_requested = False
        # Подписки: колбэки только «дёргают» событие, вся работа — в этом потоке
        self._callback = _NOTIFY_CALLBACK(self._on_net_change)  # ссылку держим — иначе сборщик мусора
        self._route_handle = wt.HANDLE()
        self._addr_handle = wt.HANDLE()
        iphlpapi.NotifyRouteChange2(AF_INET, self._callback, None, 0, ctypes.byref(self._route_handle))
        iphlpapi.NotifyUnicastIpAddressChange(AF_INET, self._callback, None, 0, ctypes.byref(self._addr_handle))
        # Слежение за папкой состояния сплит-туннеля — только если он установлен (папка есть).
        # Поставят позже — подхватим при следующей проверке (_watch_split_dir в _snapshot).
        self.dir_handle = None
        self._watch_split_dir()
        self.alive_mutex = None      # «мьютекс жизни» окна сплит-туннеля, если оно запущено
        self.mutex_unusable = False  # мьютекс есть, но открыть не дают — тогда верим только файлу
        # Окно сплит-туннеля умерло, а файл остался с «running: true» (упало, не успев записать).
        # Здесь — метка времени этой устаревшей записи: пока окно не запишет файл заново, оно мертво.
        self.dead_stamp = None
        self.state_stamp = None      # метка времени (updated) последнего прочитанного файла
        # Что знаем о VPN
        self.last_vpn_if = None      # индекс интерфейса VPN с прошлой проверки
        self.last_hijack = frozenset()
        self.geo_signature = None    # подключение, для которого страна уже определена (или определяется)
        self.geo = None              # ответ ip-api.com
        self.geo_error = False
        self.retry_index = None      # номер следующей попытки из GEO_RETRY_DELAYS (None — не нужно)
        # Когда попытка (time.monotonic()). Время — абсолютное: раньше пауза отсчитывалась заново
        # после каждого события сети/папки сплита, и при частых событиях (сразу после подключения
        # VPN) попытка откладывалась снова и снова
        self.retry_at = 0.0
        # Расхождение «страна VPN по окну сплита (оно её перепроверяет само) ≠ наша», на которое
        # мы уже ответили новым запросом: (страна сплита, наш внешний IP). Страну меняют и на
        # сервере VPN, без переподключения — тогда на ПК не меняется ничего, кроме записи сплита.
        self.split_mismatch_tried = None

    def _on_net_change(self, _context, _row, _kind):
        kernel32.SetEvent(self.net_event)

    def request_refresh(self):
        self.refresh_requested = True
        kernel32.SetEvent(self.net_event)

    def stop(self):
        kernel32.SetEvent(self.stop_event)

    def _watch_split_dir(self):
        if self.dir_handle or not split_link.SPLIT_DIR.is_dir():
            return
        handle = kernel32.FindFirstChangeNotificationW(
            str(split_link.SPLIT_DIR), False, FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_LAST_WRITE)
        if handle != INVALID_HANDLE:
            self.dir_handle = handle

    # Окно сплит-туннеля

    def _split_alive(self, state: dict) -> bool:
        """Запущено ли окно сплит-туннеля: файл говорит «работаю» и его мьютекс жизни держится."""
        self.state_stamp = state.get("updated")
        if not state.get("running"):
            self._close_mutex()
            self.mutex_unusable = False
            self.dead_stamp = None
            return False
        if self.dead_stamp is not None:
            if self.state_stamp == self.dead_stamp:
                return False  # файл всё тот же, от умершего окна
            self.dead_stamp = None  # окно запустилось снова и пишет свежее состояние
        if self.alive_mutex is None and not self.mutex_unusable:
            handle, error = split_link.open_alive_mutex()
            if handle:
                self.alive_mutex = handle
                log("Окно сплит-туннеля запущено — слежу за его мьютексом")
            elif error != split_link.ERROR_FILE_NOT_FOUND:
                # Мьютекс есть, но открыть не дают — следить за ним не можем, верим файлу
                self.mutex_unusable = True
                log(f"Мьютекс сплит-туннеля не открыть (ошибка {error}) — верю файлу состояния")
        if self.alive_mutex is None:
            # Мьютекса нет — окно упало, не успев записать «не работаю» (мьютекс оно создаёт
            # раньше, чем пишет файл, так что у живого окна он есть всегда)
            return self.mutex_unusable
        return True

    def _split_died(self):
        """Мьютекс жизни нам достался — значит, окно им больше не владеет (закрылось или упало)."""
        self._close_mutex()
        self.dead_stamp = self.state_stamp

    def _close_mutex(self):
        if self.alive_mutex:
            kernel32.CloseHandle(self.alive_mutex)
        self.alive_mutex = None

    # Один проход проверки

    def _snapshot(self):
        self._watch_split_dir()
        routes = read_routes()
        state = split_link.read_state()
        split_alive = self._split_alive(state)

        vpn_if = None
        found = find_vpn(routes)
        if found:
            vpn_if = found[0]
            self.last_hijack = frozenset((r["dest"], r["prefix"]) for r in found[1])
        else:
            # Перехвата нет — так бывает и при работающем VPN: сплит-туннель в выборочном
            # режиме снимает его. Тогда VPN жив, пока жив его интерфейс (индекс помним сами
            # или берём из файла сплит-туннеля).
            candidates = [self.last_vpn_if]
            if split_alive:
                candidates.append(state.get("vpn_if_index"))
            for index in candidates:
                if index is not None and interface_present(routes, index):
                    vpn_if = index
                    break
        if vpn_if is None:
            self.last_hijack = frozenset()
        self.last_vpn_if = vpn_if
        vpn_ip = interface_ipv4(vpn_if) if vpn_if is not None else None

        # Отпечаток подключения: интерфейс, его адрес, набор перехватчиков (у WireGuard он
        # зависит от адреса сервера) и маршруты /32 к серверу VPN мимо туннеля (у OpenVPN).
        # Поменялся — значит, новое подключение или другой сервер: страну спрашиваем заново.
        signature = None
        if vpn_if is not None:
            endpoints = frozenset(r["dest"] for r in routes
                                  if r["prefix"] == 32 and r["if_index"] != vpn_if and _is_public(r["dest"]))
            signature = (vpn_if, vpn_ip, self.last_hijack, endpoints)
        else:
            # VPN нет — показываем текущее местоположение: страну спрашиваем через основное
            # подключение (маршрут по умолчанию с наименьшей метрикой). Сменилась сеть
            # (Wi-Fi ↔ кабель, другой роутер) — спросим заново.
            defaults = [r for r in routes if r["prefix"] == 0]
            if defaults:
                best = min(defaults, key=lambda r: r["metric"])
                local_ip = interface_ipv4(best["if_index"])
                if local_ip:
                    signature = ("direct", best["if_index"], best["gateway"], local_ip)
                    vpn_if, vpn_ip = best["if_index"], local_ip
        return signature, (vpn_if, vpn_ip), split_alive, state

    def _publish(self, signature, split_alive, state):
        """Собрать то, что показывать, и разбудить окно."""
        # vpn — подключён ли VPN; local — VPN нет, но есть сеть: показываем текущее местоположение
        local = signature is not None and signature[0] == "direct"
        view = {"vpn": signature is not None and not local, "local": local, "online": signature is not None,
                "geo": self.geo, "geo_error": self.geo_error, "split": None}
        if split_alive:
            view["split"] = {
                "applying": bool(state.get("applying")),
                "vpn": bool(state.get("vpn")),
                "mode": state.get("mode", ""),
                "ru_direct": bool(state.get("ru_direct")),
                "rest_direct": bool(state.get("rest_direct")),
                "via": list(state.get("via_vpn") or []),
                # Сервисы, у которых сплит отнял интернет: страна выхода не из разрешённых
                "blocked": [b for b in (state.get("blocked") or []) if isinstance(b, dict)],
            }
        self.app.set_view(view)

    def run(self):
        try:
            self._run()
        except Exception:
            log("Поток наблюдения упал:\n" + traceback.format_exc())

    def _run(self):
        while True:
            signature, vpn, split_alive, state = self._snapshot()

            # Сплит-туннель видит другую страну VPN, чем показываем мы (её поменяли на сервере
            # VPN, без переподключения; или мы спросили в первые секунды подключения, пока
            # сервер VPN ещё выпускал со своего адреса) — спросить страну заново, как по
            # «Обновить». Один раз на пару «страна сплита + наш внешний IP»: базы стран у
            # сервисов бывают разные, и без этого расхождение «AT у одного, UA у другого»
            # гоняло бы запросы по кругу. Сравниваем, только когда наша страна уже известна
            # (2026-12-05: раньше страна сплита запоминалась до нашего ответа, и виджет часами
            # показывал «Словению», которую получил в момент подключения).
            split_cc = (state.get("vpn_country") or None) if split_alive else None
            if split_cc and self.geo and signature is not None and signature[0] != "direct":
                geo_cc = (self.geo.get("countryCode") or "").upper()
                key = (split_cc, self.geo.get("query"))
                if geo_cc != split_cc and key != self.split_mismatch_tried:
                    self.split_mismatch_tried = key
                    self.refresh_requested = True

            if signature != self.geo_signature or self.refresh_requested:
                # Новое подключение (или VPN пропал, или попросили обновить)
                if signature != self.geo_signature:
                    self.geo = None
                self.geo_signature = signature
                self.geo_error = False
                self.retry_index = 0 if signature is not None else None
                if self.refresh_requested and signature is not None:
                    self.retry_index = -1  # обновление по просьбе — сразу, без паузы
                self.retry_at = time.monotonic() + (0 if self.retry_index == -1 else GEO_RETRY_DELAYS[0])
                self.refresh_requested = False
            self._publish(signature, split_alive, state)

            # Ждём событий; если страну ещё надо спросить — не дольше паузы до попытки
            if self.retry_index is None:
                timeout = SAFETY_RECHECK_SEC
            else:
                timeout = max(0.0, self.retry_at - time.monotonic())
            handles = [self.stop_event, self.net_event]
            if self.dir_handle:
                handles.append(self.dir_handle)
            mutex_slot = None
            if self.alive_mutex:
                mutex_slot = len(handles)
                handles.append(self.alive_mutex)
            array = (wt.HANDLE * len(handles))(*handles)
            result = kernel32.WaitForMultipleObjects(len(handles), array, False, int(timeout * 1000))

            if result == WAIT_OBJECT_0:
                return  # выход
            if self.retry_index is not None and time.monotonic() >= self.retry_at - 0.05:
                # Время попытки пришло (по таймауту или вместе с другим событием) — спрашиваем
                self._try_geo(vpn, signature)
                if result == WAIT_TIMEOUT:
                    continue
            if result == WAIT_TIMEOUT:
                continue
            if mutex_slot is not None and result in (WAIT_OBJECT_0 + mutex_slot, WAIT_ABANDONED_0 + mutex_slot):
                # Мы «получили» мьютекс — окно сплит-туннеля им больше не владеет. Брошенный
                # мьютекс достаётся только одному ожидающему, остальные получают обычный сигнал,
                # поэтому оба случая значат одно: окно закрылось или упало. Сразу отпускаем.
                kernel32.ReleaseMutex(self.alive_mutex)
                self._split_died()
                log("Окно сплит-туннеля закрылось")
                continue
            if self.dir_handle and result == WAIT_OBJECT_0 + 2:
                # Слежение за папкой срабатывает один раз — «взводим» его снова
                kernel32.FindNextChangeNotification(self.dir_handle)
                continue  # файл записан целиком (атомарная подмена) — ждать не нужно
            # Изменились маршруты/адреса: обычно это пачка — ждём тишины
            time.sleep(SETTLE_SEC)

    def _try_geo(self, vpn, signature):
        """Одна попытка узнать страну; при неудаче — следующая попытка позже."""
        vpn_if, vpn_ip = vpn
        if signature is None or vpn_ip is None:
            self.retry_index = None
            return
        try:
            self.geo = fetch_geo(vpn_if, vpn_ip)
            self.geo_error = False
            self.retry_index = None
        except Exception as e:
            self.geo_error = self.geo is None
            if self.retry_index <= 0:
                # Причину первой неудачи пишем в журнал — потом видно, почему страна запоздала
                log(f"Страну с первого раза определить не удалось: {e} — пробую ещё")
            next_index = max(self.retry_index, 0) + 1
            if next_index >= len(GEO_RETRY_DELAYS):
                self.retry_index = None  # хватит; следующая попытка — при следующем событии сети
                log(f"Страну определить не удалось: {e}")
            else:
                self.retry_index = next_index
                self.retry_at = time.monotonic() + GEO_RETRY_DELAYS[next_index]


# ─── Рисование надписи ─────────────────────────────────────────────────────

# Значок рисуем в 4 раза крупнее и уменьшаем: у шрифта при 16 px хинтинг сдвигает
# замочек щита на полпикселя влево, а уменьшенный крупный значок точно симметричен.
ICON_SUPERSAMPLE = 4


def _gradient(t: float) -> tuple[int, int, int]:
    """Цвет волны в точке t ∈ [0, 1] — плавно между ANIM_STOPS."""
    t = min(max(t, 0.0), 1.0) * (len(ANIM_STOPS) - 1)
    i = min(int(t), len(ANIM_STOPS) - 2)
    f = t - i
    a, b = ANIM_STOPS[i], ANIM_STOPS[i + 1]
    return tuple(round(x + (y - x) * f) for x, y in zip(a, b))


def _ease_out(p: float) -> float:
    """Плавная остановка (как cubic-bezier(0.2, 0.9, 0.3, 1) в media-study): быстро, потом мягко."""
    p = min(max(p, 0.0), 1.0)
    return 1 - (1 - p) ** 3


class AnimatedLine:
    """Одна строка надписи, которая меняет текст «по буквам».

    Новый текст не появляется сразу: старый стирается с конца (буквы по очереди уходят
    вниз и гаснут), потом новый печатается с начала (буквы по очереди вырастают снизу).
    Время стирания и печати не зависит от длины текста. Пришёл ещё один текст, пока идёт
    анимация, — он дождётся конца и сменит предыдущий так же.

    Общая подпись не мигает: если старый и новый текст начинаются одинаково до двоеточия
    («Сплит: только Claude» → «Сплит: РФ мимо VPN»), «Сплит: » стоит на месте, а стирается
    и печатается только то, что после неё. Подписи разные — меняется вся строка.
    """

    def __init__(self):
        self.text = ""          # текст, который сейчас на месте (целиком или в анимации)
        self.target = ""        # текст, который должен стать
        self.phase = None       # None — покой, "erase" — стираем text, "type" — печатаем text
        self.start = 0.0
        self.keep = 0           # сколько первых букв (общая подпись «Сплит: ») не анимируются
        self.on_type = None     # что сделать, когда новый текст начнёт печататься (цветная волна)

    def set(self, text: str, now: float, on_type=None) -> bool:
        """Попросить сменить текст. True — что-то начнёт двигаться (нужны кадры)."""
        if on_type is not None:
            self.on_type = on_type
        if text == self.target:
            return False
        self.target = text
        if self.phase is None:
            self._begin(now)
        return True

    def jump(self, text: str):
        """Сразу, без анимации (первый показ)."""
        self.text = self.target = text
        self.phase = None

    @staticmethod
    def _shared_label(old: str, new: str) -> int:
        """Длина общей подписи до двоеточия включительно («Сплит: »), 0 — подписи разные."""
        i = old.find(": ")
        if i < 0:
            return 0
        label = old[:i + 2]
        return len(label) if new.startswith(label) else 0

    def _begin(self, now: float):
        self.start = now
        self.keep = self._shared_label(self.text, self.target)
        if len(self.text) > self.keep:
            self.phase = "erase"  # стираем то, что после общей подписи (или всё)
        elif self.target != self.text:
            # Осталась только общая подпись (или ничего) — печатаем новый текст после неё
            self.phase = "type"
            self.text = self.target
            self._fire()
        else:
            self.phase = None

    def _fire(self):
        if self.on_type:
            callback, self.on_type = self.on_type, None
            callback()

    def tick(self, now: float) -> bool:
        """Перейти к следующей фазе, если текущая закончилась. True — анимация идёт."""
        t = now - self.start
        if self.phase == "erase" and t >= TEXT_ERASE_SEC + LETTER_MOVE_SEC:
            self.text = self.text[:self.keep]  # общая подпись остаётся на месте
            self._begin(now)
        elif self.phase == "type" and t >= TEXT_TYPE_SEC + LETTER_MOVE_SEC:
            self.phase = None
            if self.target != self.text:
                self._begin(now)  # пока печатали, текст снова сменили
        return self.phase is not None

    def frame(self, now: float) -> tuple[str, tuple]:
        """(текст для ширины, буквы) — буква: (символ, насколько опущена 0…1, видимость 0…1).

        Ширина — по длинному из старого и нового текста: невидимые буквы место держат,
        и надпись не дёргается по ширине посреди смены."""
        width_text = max(self.text, self.target, key=len)
        n = len(self.text)
        if self.phase is None or n == 0:
            return width_text, tuple((ch, 0.0, 1.0) for ch in self.text)
        t = now - self.start
        letters = []
        keep = min(self.keep, n)
        moving = max(n - keep, 1)  # сколько букв анимируется (без общей подписи)
        for i, ch in enumerate(self.text):
            if i < keep:
                letters.append((ch, 0.0, 1.0))  # общая подпись «Сплит: » стоит на месте
                continue
            if self.phase == "erase":
                # Стирание с конца: последняя буква уходит первой
                t0 = (n - 1 - i) / moving * TEXT_ERASE_SEC
                k = t - t0
                drop = _ease_out(k / LETTER_MOVE_SEC) if k > 0 else 0.0
                alpha = 1 - min(max(k / LETTER_FADE_SEC, 0.0), 1.0)
            else:
                # Печать с начала (после общей подписи): первая буква вырастает первой
                t0 = (i - keep) / moving * TEXT_TYPE_SEC
                k = t - t0
                drop = 1 - _ease_out(k / LETTER_MOVE_SEC) if k > 0 else 1.0
                alpha = min(max(k / LETTER_FADE_SEC, 0.0), 1.0)
            letters.append((ch, round(drop, 3), round(alpha, 3)))
        return width_text, tuple(letters)


class Painter:
    """Рисует надпись в картинку с прозрачностью (Pillow) — для UpdateLayeredWindow."""

    def __init__(self):
        self._fonts = {}
        self._icons = {}

    def fonts(self, scale: float):
        key = round(scale * 100)
        if key not in self._fonts:
            try:
                text = ImageFont.truetype(FONT_TEXT, round(FONT_SIZE * scale))
                text.set_variation_by_name("Regular")
            except (OSError, ValueError):
                text = ImageFont.truetype(FONT_TEXT_FALLBACK, round(FONT_SIZE * scale))
            self._fonts[key] = text
        return self._fonts[key]

    def icon_mask(self, glyph: str, size: int) -> Image.Image:
        """Маска значка size×size (оттенки серого), нарисованная крупно и уменьшенная."""
        key = (glyph, size)
        if key not in self._icons:
            big = size * ICON_SUPERSAMPLE
            try:
                font = ImageFont.truetype(FONT_ICONS, big)
            except OSError:
                font = ImageFont.truetype(FONT_ICONS_FALLBACK, big)
            box = font.getbbox(glyph, anchor="ls")  # клетка значка: (0, -big, big, 0)
            canvas = Image.new("L", (big, big), 0)
            ImageDraw.Draw(canvas).text((-box[0], -box[1]), glyph, font=font, fill=255, anchor="ls")
            # BOX — честное усреднение каждого квадрата 4×4: геометрия сохраняется точно
            self._icons[key] = canvas.resize((size, size), Image.BOX)
        return self._icons[key]

    def paint(self, lines: list[tuple[str, tuple]], icon: str, height: int, scale: float,
              light: bool, hover: bool, sweep: float | None = None) -> Image.Image:
        """lines — одна или две строки, каждая — (текст для ширины, буквы); буква —
        (символ, насколько опущена 0…1, видимость 0…1), см. AnimatedLine.frame.
        Высота — как у панели задач, ширина — по тексту.
        sweep — положение цветной волны от 0 до 1 (None — волны нет)."""
        text_font = self.fonts(scale)
        s = lambda v: round(v * scale)  # noqa: E731 — логические пиксели → настоящие
        ink = (0, 0, 0) if light else (255, 255, 255)
        alpha_main = 228 if light else 255
        alpha_second = 160 if light else 185  # вторая строка чуть тусклее

        text_w = max(round(text_font.getlength(width_text)) for width_text, _ in lines)
        icon_w = s(ICON_SIZE)
        width = s(PAD_X) + icon_w + s(ICON_GAP) + text_w + s(PAD_X)
        img = Image.new("RGBA", (width, height), (0, 0, 0, 1))  # альфа 1 — чтобы ловить мышь по всей площади
        if hover:
            # Подсветка как у кнопок панели задач Windows 11
            fill = (0, 0, 0, 12) if light else (255, 255, 255, 18)
            ImageDraw.Draw(img).rounded_rectangle(
                (0, s(HOVER_INSET_Y), width - 1, height - 1 - s(HOVER_INSET_Y)),
                radius=s(HOVER_RADIUS), fill=fill)

        # Текст и значок — сначала только маска прозрачности: потом усилим ей контраст
        # и раскрасим (цветом панели или цветной волной)
        mask = Image.new("L", (width, height), 0)
        draw = ImageDraw.Draw(mask)

        # По вертикали центрируем по высоте цифр (как часы): от верха цифры первой строки
        # до базовой линии последней — равные отступы сверху и снизу, только целые пиксели
        cap = -text_font.getbbox("0", anchor="ls")[1]
        step = s(LINE_STEP) if len(lines) > 1 else 0
        top = (height - (cap + step)) // 2
        x_text = s(PAD_X) + icon_w + s(ICON_GAP)
        ascent, descent = text_font.getmetrics()
        drop_px = LETTER_DROP * text_font.size
        for i, (_, letters) in enumerate(lines):
            alpha = alpha_main if i == 0 else alpha_second
            baseline = top + cap + i * step
            if all(d == 0.0 and a == 1.0 for _, d, a in letters):
                # Покой — строка целиком (так точнее кернинг)
                draw.text((x_text, baseline), "".join(ch for ch, _, _ in letters),
                          font=text_font, fill=alpha, anchor="ls")
                continue
            # Анимация: каждая буква на своём месте, опущена и прозрачна по-своему. Рисуем
            # в «окошко» высотой со строку — опускающиеся буквы уходят под его край и
            # пропадают (как overflow: hidden в media-study)
            box_top = baseline - ascent
            line_img = Image.new("L", (width, ascent + descent), 0)
            line_draw = ImageDraw.Draw(line_img)
            text = "".join(ch for ch, _, _ in letters)
            for j, (ch, drop, vis) in enumerate(letters):
                if vis <= 0 or ch == " ":
                    continue
                x = x_text + text_font.getlength(text[:j])
                y = ascent + drop * drop_px
                line_draw.text((x, y), ch, font=text_font, fill=round(alpha * vis), anchor="ls")
            # Строки могут чуть перекрываться — складываем по «светлее из двух»
            region = (0, box_top, width, box_top + ascent + descent)
            mask.paste(ImageChops.lighter(mask.crop(region), line_img), region[:2])

        # Значок — по центру панели (целые пиксели, равные отступы сверху и снизу)
        icon_img = self.icon_mask(icon, icon_w)
        if alpha_main < 255:
            icon_img = icon_img.point(lambda v: v * alpha_main // 255)
        mask.paste(icon_img, (s(PAD_X), (height - icon_w) // 2))

        # Windows (DirectWrite) рисует текст с гамма-коррекцией — штрихи плотнее. Простое
        # сглаживание Pillow рядом с часами выглядит тоньше, поэтому поднимаем полутона альфы.
        mask = mask.point(_TEXT_GAMMA_LUT)

        color = Image.new("RGB", (width, height), ink)
        if sweep is not None:
            # Цветная волна: буквы переливаются радугой со свечением, потом снова становятся белыми
            rainbow, strength = self._rainbow(width, height, sweep)
            glow = rainbow.convert("RGBA")
            glow.putalpha(mask.filter(ImageFilter.GaussianBlur(3 * scale))
                          .point(lambda v: round(v * 0.75 * strength)))
            img.alpha_composite(glow)
            color = Image.blend(color, rainbow, strength)
        layer = color.convert("RGBA")
        layer.putalpha(mask)
        img.alpha_composite(layer)
        return img

    @staticmethod
    def _rainbow(width: int, height: int, t: float) -> tuple[Image.Image, float]:
        """Кадр волны: радуга, бегущая слева направо, и её сила (0…1) в момент t ∈ [0, 1].
        Сила: быстро вспыхивает, держится, к концу плавно гаснет — буквы снова цвета панели."""
        if t < 0.12:
            strength = t / 0.12
        elif t < 0.55:
            strength = 1.0
        else:
            k = (t - 0.55) / 0.45
            strength = 1 - k * k * (3 - 2 * k)
        shift = t * 1.6  # насколько радуга успела «уехать» вправо
        strip = Image.new("RGB", (width, 1))
        for x in range(width):
            # Цвета идут по кругу (последний переходит в первый), поэтому полоса бесшовная
            u = (x / max(width, 1) * 0.9 - shift) % 1.0
            u = u * 2 if u < 0.5 else (1 - u) * 2  # туда и обратно по ANIM_STOPS
            strip.putpixel((x, 0), _gradient(u))
        return strip.resize((width, height), Image.NEAREST), strength


# ─── Окна на панелях задач ─────────────────────────────────────────────────

MENU_REFRESH, MENU_COPY_IP, MENU_PANEL, MENU_SPLIT, MENU_EXIT = 10, 11, 12, 13, 99


class Bar:
    """Надпись на одной панели задач (у каждого монитора своя)."""

    def __init__(self, tray: int, overlay: int):
        self.tray = tray          # панель задач (Shell_TrayWnd или Shell_SecondaryTrayWnd)
        self.overlay = overlay    # наше окно-надпись над ней
        self.last_frame = None    # что нарисовано сейчас — чтобы не перерисовывать то же самое
        self.hover = False
        self.tracking_mouse = False


def _class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, buf, 64)
    return buf.value


_sig(user32.GetWindowLongW, ctypes.c_long, wt.HWND, ctypes.c_int)
_sig(user32.IsIconic, wt.BOOL, wt.HWND)
_sig(user32.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
_sig(user32.GetWindow, wt.HWND, wt.HWND, wt.UINT)
GW_HWNDPREV = 3  # окно выше в z-порядке


def _above(overlay, tray) -> bool:
    """Надпись выше своей панели задач в z-порядке? Идём от панели вверх (выше неё — только
    немногие окна «поверх всех», так что шагов мало)."""
    h = user32.GetWindow(tray, GW_HWNDPREV)
    for _ in range(500):
        if not h:
            return False
        if h == overlay:
            return True
        h = user32.GetWindow(h, GW_HWNDPREV)
    return False


def _show_on_top(overlay):
    """Показать надпись поверх её панели задач, не трогая фокус и саму панель.

    Просто ShowWindow мало: пока надпись спрятана (полноэкранное окно на этом мониторе),
    панель задач поднимается наверх, а спрятанное «владеемое» окно Windows с собой не
    поднимает — показанная потом надпись оставалась ПОД панелью и не была видна
    (2026-12-08: виджет был только на 2 мониторах из 3)."""
    user32.SetWindowPos(overlay, HWND_TOPMOST, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_NOOWNERZORDER)
_sig(dwmapi.DwmGetWindowAttribute, ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)


def _cloaked(hwnd) -> bool:
    """Окно «спрятано» системой: на другом виртуальном рабочем столе, скрытое окно UWP."""
    value = wt.DWORD()
    return dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), 4) == 0 and value.value != 0


def find_taskbars() -> list[int]:
    """Все панели задач: главная и на остальных мониторах."""
    found = []

    def callback(hwnd, _lparam):
        if _class_name(hwnd) in TASKBAR_CLASSES:
            found.append(hwnd)
        return True

    user32.EnumWindows(ENUMWINDOWSPROC(callback), 0)
    return found


class TaskbarWidget:
    """Окна:
      • host — невидимое: принимает сообщения от потока наблюдения, «TaskbarCreated»
        (перезапуск проводника), смену темы/масштаба/мониторов, таймеры и меню;
      • по надписи (Bar.overlay) на каждую панель задач — полупрозрачное окно поверх неё.
        Его «владелец» — сама панель, а владеемое окно Windows всегда держит над владельцем:
        щелчок по панели не спрячет надпись под неё. Когда панель уходит под полноэкранную
        игру, Windows уводит вниз и надпись — на других мониторах она остаётся видна.
    """

    def __init__(self):
        self.hinstance = kernel32.GetModuleHandleW(None)
        # Окна ещё не созданы, а сообщения (WM_NCCREATE и др.) приходят уже во время CreateWindowExW
        self.host = None
        self.bars: dict[int, Bar] = {}   # окно-надпись → его панель и состояние
        self.painter = Painter()
        self.view_lock = threading.Lock()
        self.view = {"vpn": False, "local": False, "online": False, "geo": None, "geo_error": False, "split": None}
        self.fullscreen_monitors = set()  # мониторы, где панель задач закрыта окном во весь экран
        self.anim_start = None           # время начала цветной волны (None — не идёт)
        self.geo_key = None              # (страна, город, IP) — сменился → играем волну
        # Две строки надписи, каждая меняет текст «по буквам» (см. AnimatedLine)
        self.lines = [AnimatedLine(), AnimatedLine()]
        self.phrases: list[str] = []     # надписи нижней строки (сменяют друг друга)
        self.phrase_index = 0
        self.phrase_timer = False        # таймер следующей надписи уже заведён
        self.icon = GLYPH_GLOBE
        self.started = False             # первое состояние показываем сразу, без анимации
        self._wndproc = WNDPROC(self._wnd_proc)  # ссылку держим, иначе сборщик мусора удалит
        self._winevent = WINEVENTPROC(self._on_win_event)
        self._winevent_tray = WINEVENTPROC(self._on_tray_moved)
        self._winevent_shell = WINEVENTPROC(self._on_shell_window)
        self.tray_hook = None
        self.shell_hook = None
        self.msg_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        cls = WNDCLASSEXW()
        cls.cbSize = ctypes.sizeof(WNDCLASSEXW)
        cls.lpfnWndProc = self._wndproc
        cls.hInstance = self.hinstance
        # Обычная стрелка, как над кнопками панели задач
        cls.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
        cls.lpszClassName = "VpnTaskbarWidget"
        user32.RegisterClassExW(ctypes.byref(cls))

        # Невидимое окно-«хозяин» (обычное верхнее окно — иначе не получит «TaskbarCreated»)
        # Заголовок HOST_TITLE ищет установщик, чтобы закрыть старую версию (WM_CLOSE) перед запуском новой
        self.host = user32.CreateWindowExW(WS_EX_TOOLWINDOW, "VpnTaskbarWidget", HOST_TITLE,
                                           WS_POPUP, 0, 0, 0, 0, None, None, self.hinstance, None)
        self._register_appbar()
        # Полноэкранные окна ищем по событиям «сменилось активное окно» и «окно перетащили»:
        # они редкие, а поток всё остальное время спит
        self.hooks = [
            user32.SetWinEventHook(event, event, None, self._winevent, 0, 0,
                                   WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
            for event in (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MOVESIZEEND)
        ]
        self._hook_tray_moves()
        self.sync_bars()
        # Виджет стартует Планировщиком сразу при входе в Windows — панели задач на других
        # мониторах проводник может создать чуть позже: поищем их ещё раз через 2 с и 10 с
        self._resync_soon()
        self.watcher = Watcher(self)
        self.watcher.start()

    # Надписи на панелях задач

    def sync_bars(self):
        """Завести надпись на каждой панели задач и убрать надписи пропавших панелей
        (монитор отключили, проводник перезапустился)."""
        trays = find_taskbars()
        for overlay, bar in list(self.bars.items()):
            if bar.tray not in trays or not user32.IsWindow(overlay):
                if user32.IsWindow(overlay):
                    user32.DestroyWindow(overlay)
                self.bars.pop(overlay, None)
        known = {bar.tray for bar in self.bars.values()}
        for tray in trays:
            if tray in known:
                continue
            overlay = user32.CreateWindowExW(
                WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
                "VpnTaskbarWidget", "VPN Taskbar", WS_POPUP,
                0, 0, 1, 1, tray, None, self.hinstance, None)
            if overlay:
                self.bars[overlay] = Bar(tray, overlay)
        self.check_fullscreen()
        self.render_all()

    def set_view(self, view: dict):
        """Вызывается из потока наблюдения: запомнить и попросить окно перерисоваться."""
        with self.view_lock:
            self.view = view
        user32.PostMessageW(self.host, WM_APP_UPDATE, 0, 0)

    def _on_view_changed(self):
        """Главный поток: новое состояние → новые тексты строк (сменятся «по буквам»).

        Верхняя строка — где мы в интернете: страна VPN или, если VPN нет, текущее
        местоположение (и все стадии между: «Определяю страну…» и т. п.).
        Нижняя — надписи сплит-туннеля; если их несколько, они сменяют друг друга.
        Подключились к новому серверу VPN — новая страна печатается с цветной волной.
        """
        with self.view_lock:
            view = dict(self.view)
        now = time.monotonic()
        top, icon = self._top_text(view)
        self.icon = icon
        geo = view["geo"] if view["vpn"] else None
        key = (geo.get("country"), geo.get("city"), geo.get("query")) if geo else None
        wave = None
        if key is not None and key != self.geo_key:
            wave = self._start_wave  # волна — когда новая страна начнёт печататься
        self.geo_key = key
        first = not self.started
        self.started = True
        if first:
            self.lines[0].jump(top)  # первый показ — сразу, без анимации
        else:
            self.lines[0].set(top, now, on_type=wave)
        self._set_phrases(self._phrases(view), now, instant=first)
        self._start_anim()
        self.render_all()

    def _top_text(self, view: dict) -> tuple[str, str]:
        """Верхняя строка и значок: щит — через VPN, глобус — напрямую (текущее местоположение)."""
        geo = view["geo"]
        if not view["online"]:
            return T["no_internet"], GLYPH_GLOBE
        if geo:
            place = geo.get("country") or geo.get("countryCode") or T["unknown"]
            city = geo.get("city")
            if SHOW_CITY and city and city != place:
                place = f"{place}, {city}"
        elif view["geo_error"]:
            place = T["unknown"]
        else:
            place = T["detecting"] if view["vpn"] else T["locating"]
        return place, (GLYPH_VPN if view["vpn"] else GLYPH_GLOBE)

    def _phrases(self, view: dict) -> list[str]:
        """Надписи нижней строки (по очереди, если их несколько)."""
        split = view["split"]
        if not split:
            return []
        if split["applying"]:
            return [T["split_applying"]]  # пока применяется — только это
        phrases = [T["service_offline"].format(b.get("name", "?")) for b in split.get("blocked", [])]
        if split["vpn"] and view["vpn"]:
            if split["mode"] == "direct":
                phrases.append(T["split_direct"])
            elif split["mode"] == "selective" and split.get("rest_direct"):
                # Выключено только «Остальное» — все сервисы через VPN, остальное напрямую
                phrases.append(T["split_rest"])
            elif split["mode"] == "selective":
                # Через VPN только часть сервисов — перечисляем все, без «+N»: длинный список
                # делится на куски, и они сменяют друг друга, как остальные надписи
                names = split["via"]
                for i in range(0, len(names), SPLIT_MAX_NAMES):
                    chunk = ", ".join(names[i:i + SPLIT_MAX_NAMES])
                    phrases.append(T["split_only"].format(chunk) if i == 0 else T["split_more"].format(chunk))
            # Российские сайты идут мимо VPN — напоминаем, только если VPN выходит не в России
            # (иначе разницы нет). Пока страна не известна — не показываем.
            geo = view["geo"] or {}
            if split.get("ru_direct") and geo.get("countryCode") and geo.get("countryCode") != "RU":
                phrases.append(T["split_ru"])
        return phrases

    def _set_phrases(self, phrases: list[str], now: float, instant: bool = False):
        """Новый набор надписей нижней строки. Текущая надпись остаётся, если она ещё в наборе."""
        if phrases != self.phrases:
            current = self.lines[1].target
            self.phrase_index = phrases.index(current) if current in phrases else 0
            self.phrases = phrases
            text = phrases[self.phrase_index] if phrases else ""
            if instant:
                self.lines[1].jump(text)
            else:
                self.lines[1].set(text, now)
        self._schedule_phrase()

    def _schedule_phrase(self):
        """Надписей несколько и строка в покое — через PHRASE_HOLD_SEC показать следующую."""
        # Таймер ставим один раз: перерисовка (наведение мыши и т. п.) не должна его сбрасывать
        if len(self.phrases) >= 2 and self.lines[1].phase is None:
            if not self.phrase_timer:
                user32.SetTimer(self.host, TIMER_PHRASE, int(PHRASE_HOLD_SEC * 1000), None)
                self.phrase_timer = True
        elif self.phrase_timer:
            user32.KillTimer(self.host, TIMER_PHRASE)
            self.phrase_timer = False

    def _next_phrase(self):
        user32.KillTimer(self.host, TIMER_PHRASE)
        self.phrase_timer = False
        if len(self.phrases) < 2:
            return
        self.phrase_index = (self.phrase_index + 1) % len(self.phrases)
        self.lines[1].set(self.phrases[self.phrase_index], time.monotonic())
        self._start_anim()
        self.render_all()

    def _start_wave(self):
        self.anim_start = time.monotonic()
        self._start_anim()

    def _start_anim(self):
        """Кадры (≈60 в секунду) — только пока что-то движется; потом таймер сам остановится."""
        if self.anim_start is not None or any(line.phase for line in self.lines):
            user32.SetTimer(self.host, TIMER_ANIM, ANIM_FRAME_MS, None)

    def _sweep_progress(self) -> float | None:
        """Где сейчас цветная волна (0…1) или None, если она закончилась."""
        if self.anim_start is None:
            return None
        t = (time.monotonic() - self.anim_start) / ANIM_DURATION_SEC
        if t >= 1:
            self.anim_start = None
            return None
        return round(t, 3)

    def render_all(self):
        now = time.monotonic()
        moving = False
        for line in self.lines:
            moving = line.tick(now) or moving
        sweep = self._sweep_progress()
        if not moving and sweep is None:
            # Всё доехало — кадры больше не нужны; нижней строке пора ждать следующую надпись
            user32.KillTimer(self.host, TIMER_ANIM)
            self._schedule_phrase()
        lines = [self.lines[0].frame(now)]
        if self.lines[1].text or self.lines[1].target:
            lines.append(self.lines[1].frame(now))
        light = taskbar_is_light()
        for bar in list(self.bars.values()):
            self.render(bar, lines, self.icon, sweep, light)

    @staticmethod
    def align_right() -> bool:
        """Надпись справа? auto: значки панели слева (TaskbarAl = 0) — тогда слева занято,
        и надпись встаёт справа, у трея; значки по центру (так по умолчанию) — слева."""
        if POSITION in ("left", "right"):
            return POSITION == "right"
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced")
            return winreg.QueryValueEx(key, "TaskbarAl")[0] == 0
        except OSError:
            return False  # значения нет — значки по центру

    def _anchor(self, bar: Bar, rect: wt.RECT, scale: float) -> tuple[str, int]:
        """Куда прижать надпись: ("left", левый край) или ("right", правый край)."""
        if not self.align_right():
            return "left", rect.left + round(MARGIN_LEFT * scale)
        tray = user32.FindWindowExW(bar.tray, None, "TrayNotifyWnd", None)
        tray_rect = wt.RECT()
        has_tray = bool(tray) and user32.IsWindowVisible(tray) and user32.GetWindowRect(tray, ctypes.byref(tray_rect))
        if has_tray and tray_rect.right > tray_rect.left:
            edge = tray_rect.left  # главная панель: трей со значками и часами
        else:
            # Панели остальных мониторов: справа только часы
            clock = self.painter.fonts(scale).getlength(CLOCK_SAMPLE) + CLOCK_PAD * scale
            edge = rect.right - round(clock)
        return "right", edge - round(MARGIN_RIGHT * scale)

    def render(self, bar: Bar, lines: list, icon: str, sweep, light: bool):
        """Нарисовать надпись на одной панели (или спрятать, если показывать нечего)."""
        if not user32.IsWindow(bar.overlay) or not user32.IsWindow(bar.tray):
            return
        monitor = user32.MonitorFromWindow(bar.tray, MONITOR_DEFAULTTONEAREST)
        if not lines or monitor in self.fullscreen_monitors:
            if bar.last_frame is not None:
                user32.ShowWindow(bar.overlay, SW_HIDE)
                bar.last_frame = None
            return
        rect = wt.RECT()
        user32.GetWindowRect(bar.tray, ctypes.byref(rect))
        dpi = user32.GetDpiForWindow(bar.tray) or 96
        scale = dpi / 96
        height = rect.bottom - rect.top
        side, edge = self._anchor(bar, rect, scale)
        frame = (tuple(lines), icon, side, edge, rect.top, height, dpi, light, bar.hover, sweep)
        if frame == bar.last_frame:
            # Ничего не поменялось — не перерисовываем. Но если Windows спрятала надпись
            # (панель пересоздавалась, монитор засыпал) — показать снова
            if not user32.IsWindowVisible(bar.overlay):
                _show_on_top(bar.overlay)
            return
        img = self.painter.paint(lines, icon, height, scale, light, bar.hover, sweep)
        x = edge if side == "left" else edge - img.width
        self._blit(bar.overlay, img, x, rect.top)
        if bar.last_frame is None:
            _show_on_top(bar.overlay)
        bar.last_frame = frame

    @staticmethod
    def _blit(overlay, img: Image.Image, x: int, y: int):
        """Картинка с прозрачностью → окно (UpdateLayeredWindow, альфа заранее умножена)."""
        w, h = img.size
        data = img.tobytes("raw", "BGRa")  # BGRa — порядок байт Windows с умноженной альфой
        screen = user32.GetDC(None)
        memdc = gdi32.CreateCompatibleDC(screen)
        bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        hbm = gdi32.CreateDIBSection(screen, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        try:
            ctypes.memmove(bits, data, len(data))
            old = gdi32.SelectObject(memdc, hbm)
            blend = BLENDFUNCTION(0, 0, 255, AC_SRC_ALPHA)
            user32.UpdateLayeredWindow(overlay, screen, ctypes.byref(wt.POINT(x, y)),
                                       ctypes.byref(wt.SIZE(w, h)), memdc, ctypes.byref(wt.POINT(0, 0)),
                                       0, ctypes.byref(blend), ULW_ALPHA)
            gdi32.SelectObject(memdc, old)
        finally:
            gdi32.DeleteObject(hbm)
            gdi32.DeleteDC(memdc)
            user32.ReleaseDC(None, screen)

    # Полноэкранные приложения (игры, видео): надпись прячем только на их мониторе

    def check_fullscreen(self) -> bool:
        """Найти мониторы, где панель задач закрыта окном во весь экран (игра, видео, F11).

        Смотрим не только активное окно (как раньше): видео в браузере остаётся на весь экран,
        когда ты работаешь на другом мониторе, — панель задач под ним так и спрятана, а надпись
        вылезала поверх видео (2026-12-05). Поэтому идём по окнам сверху вниз (z-порядок) до
        панели задач каждого монитора: если выше неё есть видимое окно во весь монитор, там
        полноэкранное окно. Прозрачные «накладки» поверх экрана, окна-инструменты, свёрнутые
        и спрятанные системой окна не считаем. True — набор мониторов изменился."""
        pending = {}  # монитор → его панель задач (пока не дошли до неё в z-порядке)
        bounds = {}   # монитор → его прямоугольник
        for bar in self.bars.values():
            if not user32.IsWindow(bar.tray):
                continue
            mon = user32.MonitorFromWindow(bar.tray, MONITOR_DEFAULTTONEAREST)
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if mon and user32.GetMonitorInfoW(mon, ctypes.byref(info)):
                pending[mon] = bar.tray
                bounds[mon] = info.rcMonitor
        ours = set(self.bars) | {self.host}
        found = set()

        def visit(hwnd, _lparam):
            if not pending:
                return False  # все панели пройдены — дальше смотреть незачем
            if hwnd in ours:
                return True
            for mon, tray in list(pending.items()):
                if hwnd == tray:
                    del pending[mon]  # дошли до панели — выше неё окна во весь экран нет
            if not pending or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or _cloaked(hwnd):
                return True
            if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & (WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE):
                return True
            if _class_name(hwnd) in SHELL_CLASSES:
                return True
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            for mon in list(pending):
                m = bounds[mon]
                if rect.left <= m.left and rect.top <= m.top and rect.right >= m.right and rect.bottom >= m.bottom:
                    found.add(mon)
                    del pending[mon]
            return True

        user32.EnumWindows(ENUMWINDOWSPROC(visit), 0)

        # Заодно: показанная надпись не должна оказаться под своей панелью (панель поднимается
        # наверх после полноэкранного окна, сна мониторов) — тогда её не видно. Поднимаем.
        for bar in self.bars.values():
            if (bar.last_frame is not None and user32.IsWindow(bar.tray) and user32.IsWindowVisible(bar.overlay)
                    and not _above(bar.overlay, bar.tray)):
                _show_on_top(bar.overlay)
                log("Надпись оказалась под панелью задач — подняли наверх")

        if found == self.fullscreen_monitors:
            return False
        log(f"Полноэкранное окно — надпись спрятана на мониторах: {len(found)}" if found
            else "Полноэкранных окон больше нет — надпись видна везде")
        self.fullscreen_monitors = found
        return True

    def _on_win_event(self, _hook, _event, _hwnd, _id_object, _id_child, _thread, _time):
        try:
            if self.check_fullscreen():
                self.render_all()
        except Exception:
            log("Ошибка при проверке полноэкранного окна:\n" + traceback.format_exc())

    def _hook_tray_moves(self):
        """Трей главной панели меняет ширину (появился или пропал значок) — надпись справа
        должна сдвинуться вместе с ним. Слушаем «окно сдвинулось» только из потока панели
        задач проводника: окна папок и всё остальное этих событий не присылают.

        Ещё слушаем, как проводник показывает и уничтожает окна: когда монитор засыпает
        или переподключается, проводник пересоздаёт панель задач на нём, и надпись надо
        завести заново — иначе на этом мониторе она пропадает до перезапуска виджета."""
        for hook in (self.tray_hook, self.shell_hook):
            if hook:
                user32.UnhookWinEvent(hook)
        self.tray_hook = self.shell_hook = None
        taskbar = user32.FindWindowW("Shell_TrayWnd", None)
        if not taskbar:
            return
        pid = wt.DWORD()
        thread = user32.GetWindowThreadProcessId(taskbar, ctypes.byref(pid))
        self.tray_hook = user32.SetWinEventHook(
            EVENT_OBJECT_LOCATIONCHANGE, EVENT_OBJECT_LOCATIONCHANGE, None, self._winevent_tray,
            pid.value, thread, WINEVENT_OUTOFCONTEXT)
        self.shell_hook = user32.SetWinEventHook(
            EVENT_OBJECT_DESTROY, EVENT_OBJECT_SHOW, None, self._winevent_shell,
            pid.value, 0, WINEVENT_OUTOFCONTEXT)

    def _on_shell_window(self, _hook, event, hwnd, id_object, _id_child, _thread, _time):
        """Проводник показал новую панель задач или уничтожил одну из наших — пересобрать надписи
        (через полсекунды: панели появляются пачкой)."""
        try:
            if id_object != OBJID_WINDOW or not hwnd:
                return
            ours = any(bar.tray == hwnd for bar in self.bars.values())
            if (event == EVENT_OBJECT_DESTROY and ours) or (
                    event == EVENT_OBJECT_SHOW and not ours and _class_name(hwnd) in TASKBAR_CLASSES):
                user32.SetTimer(self.host, TIMER_RESYNC, 500, None)
        except Exception:
            log("Ошибка при слежении за панелями задач:\n" + traceback.format_exc())

    def _resync_soon(self):
        """Поискать панели задач через 2 с и ещё раз через 10 с (проводник их не торопится создавать)."""
        user32.SetTimer(self.host, TIMER_RESYNC, 2000, None)
        user32.SetTimer(self.host, TIMER_RESYNC_LATE, 10000, None)

    def _on_tray_moved(self, _hook, _event, hwnd, id_object, _id_child, _thread, _time):
        try:
            if id_object == OBJID_WINDOW and hwnd and _class_name(hwnd) == "TrayNotifyWnd" and self.align_right():
                self.render_all()
        except Exception:
            log("Ошибка при сдвиге трея:\n" + traceback.format_exc())

    def _register_appbar(self):
        # «Панель приложения» без места на экране: так Windows присылает ABN_FULLSCREENAPP,
        # когда полноэкранное окно открывается или закрывается (дополнительный сигнал проверить)
        data = APPBARDATA(ctypes.sizeof(APPBARDATA), self.host, WM_APP_BAR)
        shell32.SHAppBarMessage(ABM_NEW, ctypes.byref(data))

    def _unregister_appbar(self):
        data = APPBARDATA(ctypes.sizeof(APPBARDATA), self.host, WM_APP_BAR)
        shell32.SHAppBarMessage(ABM_REMOVE, ctypes.byref(data))

    # Меню

    def show_menu(self):
        with self.view_lock:
            view = dict(self.view)
        geo = view["geo"] or {}
        menu = user32.CreatePopupMenu()
        if view["online"]:
            # IP и «Обновить» — и через VPN, и напрямую (тогда это IP провайдера)
            if geo:
                user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 1, f"IP: {geo.get('query', '?')}")
                details = ", ".join(v for v in (geo.get("city"), geo.get("isp")) if v)
                if details:
                    user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 2, details)
                user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_REFRESH, T["refresh"])
            user32.AppendMenuW(menu, MF_STRING | (0 if geo else MF_GRAYED), MENU_COPY_IP, T["copy_ip"])
            if PANEL_URL:
                user32.AppendMenuW(menu, MF_STRING, MENU_PANEL, T["panel"])
        split = view["split"] or {}
        if split.get("blocked"):
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            for i, item in enumerate(split["blocked"]):
                text = T["blocked_item"].format(item.get("name", "?"), item.get("country") or "?")
                user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, 100 + i, text)
        # Пункт есть, если сплит установлен: окно могло быть запущено скрытым (вместе с Windows)
        split_launcher = split_link.launcher()
        if split_launcher or view["split"]:
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, MENU_SPLIT, T["open_split"])
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, MENU_EXIT, T["exit"])

        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        # Меню закрывается щелчком мимо, только если наше окно — активное (известная особенность Windows)
        user32.SetForegroundWindow(self.host)
        cmd = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_NONOTIFY,
                                    pt.x, pt.y, 0, self.host, None)
        user32.PostMessageW(self.host, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)

        if cmd == MENU_REFRESH:
            self.watcher.request_refresh()
        elif cmd == MENU_COPY_IP and geo.get("query"):
            self._copy(geo["query"])
        elif cmd == MENU_PANEL and PANEL_URL:
            shell32.ShellExecuteW(None, "open", PANEL_URL, None, None, SW_SHOWNORMAL)
        elif cmd == MENU_SPLIT:
            # Окно уже работает (скрытое или свёрнутое) — просто разворачиваем его, без UAC
            if split_link.signal_show():
                return
            # Иначе запускаем его лаунчер: окно само попросит права администратора (UAC)
            if split_launcher:
                shell32.ShellExecuteW(None, "open", str(split_launcher), None,
                                      str(split_launcher.parent), SW_SHOWNORMAL)
        elif cmd == MENU_EXIT:
            self.quit()

    def _copy(self, text: str):
        """Текст → буфер обмена (CF_UNICODETEXT)."""
        data = (text + "\0").encode("utf-16-le")
        if not user32.OpenClipboard(self.host):
            return
        try:
            user32.EmptyClipboard()
            handle = kernel32.GlobalAlloc(0x0002, len(data))  # GMEM_MOVEABLE
            ptr = kernel32.GlobalLock(handle)
            ctypes.memmove(ptr, data, len(data))
            kernel32.GlobalUnlock(handle)
            if not user32.SetClipboardData(13, handle):  # CF_UNICODETEXT
                kernel32.GlobalFree(handle)
        finally:
            user32.CloseClipboard()

    # Сообщения Windows

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        try:
            result = self._handle(hwnd, msg, wparam, lparam)
            if result is not None:
                return result
        except Exception:
            log("Ошибка в обработке сообщения:\n" + traceback.format_exc())
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _handle(self, hwnd, msg, wparam, lparam):
        if hwnd == self.host:
            if msg == WM_CLOSE:
                self.quit()  # установщик/удаление просят закрыться
                return 0
            if msg == WM_APP_UPDATE:
                self._on_view_changed()
                return 0
            if msg == WM_TIMER:
                if wparam == TIMER_ANIM:
                    self.render_all()  # очередной кадр (последний сам остановит таймер)
                elif wparam == TIMER_PHRASE:
                    # Заодно (раз в несколько секунд, пока надписей несколько) — не вышло ли окно
                    # из полноэкранного режима без событий, на которые мы подписаны
                    self.check_fullscreen()
                    self._next_phrase()
                elif wparam in (TIMER_RESYNC, TIMER_RESYNC_LATE):
                    user32.KillTimer(self.host, wparam)
                    self.sync_bars()
                return 0
            if msg == WM_POWERBROADCAST and wparam in (PBT_APMRESUMESUSPEND, PBT_APMRESUMEAUTOMATIC):
                # Проснулись после сна или гибернации: мониторы и панели задач поднимаются
                # не сразу — ищем панели через пару секунд и ещё раз попозже
                self._resync_soon()
                return None
            if msg == self.msg_taskbar_created:
                # Проводник перезапустился: старые надписи погибли вместе с его панелями
                self._unregister_appbar()
                self._register_appbar()
                self._hook_tray_moves()
                self.sync_bars()
                return 0
            if msg == WM_APP_BAR:
                if wparam == ABN_FULLSCREENAPP:
                    self.check_fullscreen()
                    self.render_all()
                return 0
            if msg == WM_DISPLAYCHANGE:
                # Подключили/отключили монитор: панели на новых мониторах проводник создаёт
                # не сразу — ищем их сейчас и ещё раз через пару секунд
                self.sync_bars()
                self._resync_soon()
                return None
            if msg == WM_SETTINGCHANGE:
                # Тема, масштаб, размер панели — перерисуем, если что-то поменялось
                self.render_all()
                return None
            return None

        bar = self.bars.get(hwnd)
        if bar is None:
            return None
        if msg == WM_MOUSEACTIVATE:
            return MA_NOACTIVATE  # щелчок по надписи не уводит фокус из текущего окна
        if msg == WM_NCHITTEST:
            return HTCLIENT
        if msg == WM_MOUSEMOVE:
            if not bar.tracking_mouse:
                tme = TRACKMOUSEEVENT(ctypes.sizeof(TRACKMOUSEEVENT), TME_LEAVE, hwnd, 0)
                user32.TrackMouseEvent(ctypes.byref(tme))
                bar.tracking_mouse = True
            if not bar.hover:
                bar.hover = True
                self.render_all()
            return 0
        if msg == WM_MOUSELEAVE:
            bar.tracking_mouse = False
            bar.hover = False
            self.render_all()
            return 0
        if msg in (WM_LBUTTONUP, WM_RBUTTONUP):
            self.show_menu()
            return 0
        if msg == WM_DPICHANGED:
            bar.last_frame = None
            self.render_all()
            return 0
        if msg == WM_DESTROY:
            # Окно уничтожено вместе со своей панелью задач (проводник перезапускается,
            # монитор отключили)
            self.bars.pop(hwnd, None)
            return 0
        return None

    def run(self):
        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def quit(self):
        self.watcher.stop()
        self._unregister_appbar()
        for hook in self.hooks + [self.tray_hook, self.shell_hook]:
            if hook:
                user32.UnhookWinEvent(hook)
        for overlay in list(self.bars):
            user32.DestroyWindow(overlay)
        user32.PostQuitMessage(0)


def main():
    # Только один экземпляр: второй запуск (например, двойной щелчок по .bat) просто выходит
    single = kernel32.CreateMutexW(None, False, "Local\\VpnTaskbarWidget.Single")  # noqa: F841 — держим до выхода
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        return
    set_dpi_awareness()
    allow_dark_menus()
    try:
        TaskbarWidget().run()
    except Exception:
        log("Виджет упал:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
