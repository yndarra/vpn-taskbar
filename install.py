"""
Установка VPN Taskbar
---------------------
  install.bat    — виджет на панели задач: автозагрузка, меню «Пуск», запуск
  uninstall.bat  — убрать ярлыки и закрыть виджет
Окно VPN Split Tunnel — отдельное приложение со своей установкой; виджет его ярлыки не трогает.

Что делает установка:
  • ставит Pillow, если его нет (pip install --user);
  • рисует значки из системного шрифта Segoe Fluent Icons в %LOCALAPPDATA%\\vpn-taskbar\\icons;
  • задание Планировщика «VPN Taskbar» — запуск при входе в Windows. Ярлык в папке
    «Автозагрузка» Windows запускает с задержкой (бывало 2–3 минуты после входа), задание —
    сразу. Права администратора не нужны. Старый ярлык из «Автозагрузки» убирается;
  • ярлык «VPN Taskbar» в меню «Пуск» (чтобы вернуть закрытый виджет);
  • закрывает уже запущенный виджет (если был) и запускает новый.
Задание и ярлык указывают на тот Python, которым запущена установка, и на эту папку —
если папку переместишь, запусти установку ещё раз.
"""

import argparse
import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
START_MENU = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
STARTUP = START_MENU / "Startup"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "vpn-taskbar"
ICON_DIR = DATA_DIR / "icons"

WIDGET_NAME = "VPN Taskbar"
WIDGET_SCRIPT = PROJECT / "vpn_taskbar.py"
# Окно-хозяин виджета (класс и заголовок из vpn_taskbar.py) — ему шлём WM_CLOSE
WIDGET_CLASS, WIDGET_TITLE = "VpnTaskbarWidget", "VPN Taskbar Host"
WM_CLOSE = 0x0010

# Значки: глиф Segoe Fluent Icons и цвет (видно и на светлом, и на тёмном фоне)
ICONS = {
    "vpn": ("\ue705", (76, 194, 255)),    # щит с замком
    "split": ("\uf003", (253, 203, 110)),  # разветвление
}
ICON_FONTS = [r"C:\Windows\Fonts\SegoeIcons.ttf", r"C:\Windows\Fonts\segmdl2.ttf"]


def pythonw() -> Path:
    """pythonw.exe рядом с текущим Python — запуск без чёрного окна консоли."""
    exe = Path(sys.executable)
    windowed = exe.with_name("pythonw.exe")
    return windowed if windowed.exists() else exe


def ensure_pillow() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        pass
    print("Нужна библиотека Pillow — ставлю (pip install --user Pillow)…")
    rc = subprocess.call([sys.executable, "-m", "pip", "install", "--user", "-r", str(PROJECT / "requirements.txt")])
    return rc == 0


def make_icons() -> dict[str, Path]:
    """Нарисовать .ico из системного шрифта значков (сам шрифт мы не распространяем)."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return {}
    font_path = next((f for f in ICON_FONTS if Path(f).exists()), None)
    if not font_path:
        return {}
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    result = {}
    for name, (glyph, color) in ICONS.items():
        size = 1024  # крупно, потом уменьшаем — края гладкие
        font = ImageFont.truetype(font_path, size)
        box = font.getbbox(glyph, anchor="ls")
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).text((-box[0], -box[1]), glyph, font=font, fill=255, anchor="ls")
        icon = Image.new("RGBA", (size, size), color + (0,))
        icon.putalpha(mask)
        path = ICON_DIR / f"{name}.ico"
        icon.resize((256, 256), Image.LANCZOS).save(
            path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
        result[name] = path
    return result


def make_shortcut(path: Path, script: Path, icon: Path | None, description: str):
    """Ярлык .lnk через WScript.Shell (PowerShell). Параметры — через переменные окружения,
    чтобы пробелы и кавычки в путях ничего не ломали."""
    command = (
        "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($env:LNK_PATH);"
        "$s.TargetPath = $env:LNK_TARGET; $s.Arguments = $env:LNK_ARGS;"
        "$s.WorkingDirectory = $env:LNK_DIR; $s.Description = $env:LNK_DESC;"
        "if ($env:LNK_ICON) { $s.IconLocation = $env:LNK_ICON + ',0' }; $s.Save()"
    )
    env = dict(os.environ, LNK_PATH=str(path), LNK_TARGET=str(pythonw()),
               LNK_ARGS=f'-X utf8 "{script}"', LNK_DIR=str(PROJECT),
               LNK_DESC=description, LNK_ICON=str(icon) if icon else "")
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                   check=True, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    print(f"  ярлык: {path}")


TASK_NAME = WIDGET_NAME  # имя задания в Планировщике


def register_logon_task() -> bool:
    """Задание «при входе в Windows» только для текущего пользователя, без повышенных прав.
    Без ограничения времени работы (по умолчанию Планировщик остановил бы виджет через 3 дня)
    и с обычным приоритетом (по умолчанию у заданий он пониженный). Параметры — через
    переменные окружения, чтобы пробелы и кавычки в путях ничего не ломали."""
    command = (
        "$ErrorActionPreference = 'Stop';"
        "$user = \"$env:USERDOMAIN\\$env:USERNAME\";"
        "$a = New-ScheduledTaskAction -Execute $env:TASK_EXE -Argument $env:TASK_ARGS"
        " -WorkingDirectory $env:TASK_DIR;"
        "$t = New-ScheduledTaskTrigger -AtLogOn -User $user;"
        "$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited;"
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries"
        " -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -Priority 5;"
        "Register-ScheduledTask -TaskName $env:TASK_NAME -Action $a -Trigger $t -Principal $p"
        " -Settings $s -Description $env:TASK_DESC -Force | Out-Null"
    )
    env = dict(os.environ, TASK_NAME=TASK_NAME, TASK_EXE=str(pythonw()),
               TASK_ARGS=f'-X utf8 "{WIDGET_SCRIPT}"', TASK_DIR=str(PROJECT),
               TASK_DESC="Страна VPN и режим сплит-туннеля на панели задач (запуск при входе в Windows)")
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
                            env=env, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode != 0:
        print("  не удалось создать задание Планировщика:",
              result.stderr.decode("oem", "replace").strip().splitlines()[-1:])
        return False
    print(f"  задание Планировщика: «{TASK_NAME}» (при входе в Windows)")
    return True


def remove_logon_task() -> bool:
    """Удалить задание автозапуска. True — оно было."""
    result = subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"],
                            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return result.returncode == 0


def close_widget(wait_sec: float = 5.0) -> bool:
    """Закрыть запущенный виджет (если есть). True — был запущен."""
    user32 = ctypes.windll.user32
    hwnd = user32.FindWindowW(WIDGET_CLASS, WIDGET_TITLE)
    if not hwnd:
        return False
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    deadline = time.time() + wait_sec
    while time.time() < deadline and user32.FindWindowW(WIDGET_CLASS, WIDGET_TITLE):
        time.sleep(0.1)
    time.sleep(0.3)  # процесс отпускает свой «единственный экземпляр»
    return True


def start_widget():
    subprocess.Popen([str(pythonw()), "-X", "utf8", str(WIDGET_SCRIPT)], cwd=str(PROJECT),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
                     close_fds=True)


def install():
    print(f"Установка VPN Taskbar из {PROJECT}\nPython: {pythonw()}\n")
    if not ensure_pillow():
        print("Не получилось поставить Pillow — поставь вручную: py -m pip install Pillow")
        return 1
    icons = make_icons()
    startup_link = STARTUP / f"{WIDGET_NAME}.lnk"
    if register_logon_task():
        # Задание заменяет ярлык в «Автозагрузке» (иначе виджет запускался бы дважды —
        # второй сам закроется, но зачем)
        if startup_link.exists():
            startup_link.unlink()
            print(f"  убран старый ярлык автозагрузки: {startup_link}")
    else:
        # Планировщик недоступен — по-старому, через папку «Автозагрузка» (с задержкой Windows)
        make_shortcut(startup_link, WIDGET_SCRIPT, icons.get("vpn"),
                      "Страна VPN и режим сплит-туннеля на панели задач")
    make_shortcut(START_MENU / f"{WIDGET_NAME}.lnk", WIDGET_SCRIPT, icons.get("vpn"),
                  "Страна VPN и режим сплит-туннеля на панели задач")
    if close_widget():
        print("\nСтарый виджет закрыт.")
    start_widget()
    print("\nГотово: виджет запущен и будет стартовать при входе в Windows.")
    print(f"Закрыл виджет из его меню — вернуть: меню «Пуск» → «{WIDGET_NAME}».")
    return 0


def uninstall():
    if remove_logon_task():
        print(f"  удалено задание Планировщика «{TASK_NAME}»")
    for path in (STARTUP / f"{WIDGET_NAME}.lnk", START_MENU / f"{WIDGET_NAME}.lnk"):
        if path.exists():
            path.unlink()
            print(f"  удалён: {path}")
    if close_widget():
        print("Виджет закрыт.")
    print(f"\nГотово. Настройки и журнал остались в {DATA_DIR} — их можно удалить вручную.")
    return 0


def main():
    parser = argparse.ArgumentParser(description="Установка VPN Taskbar")
    parser.add_argument("--uninstall", action="store_true", help="убрать автозапуск, ярлык и закрыть виджет")
    args = parser.parse_args()
    return uninstall() if args.uninstall else install()


if __name__ == "__main__":
    sys.exit(main())
