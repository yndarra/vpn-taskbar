"""
Поиск VPN по таблице маршрутов — любой VPN, любой протокол
----------------------------------------------------------
• VPN — интерфейс, маршруты которого забирают себе хотя бы половину интернета
  (OpenVPN, WireGuard, клиенты через TUN-адаптер — все так делают).
• Адрес интерфейса VPN — чтобы спрашивать страну именно через туннель.
Только чтение через Windows API: права администратора не нужны, процессы не запускаются.
"""

import ctypes
import ctypes.wintypes as wt
import ipaddress
import os
import socket
import struct

# Порог «перехвата»: интерфейс забирает хотя бы половину адресов IPv4 (2^31).
# Так одинаково ловятся:
#   • OpenVPN («redirect-gateway def1»: 0.0.0.0/1 + 128.0.0.0/1 через шлюз);
#   • WireGuard (много маршрутов On-link: 0/5, 8/7, 11/8 …);
#   • клиенты через TUN-адаптер (wintun) — тоже On-link.
HIJACK_MIN_COVERAGE = 2 ** 31
# Маршрут-перехватчик — широкий (маска /16 и шире) и в публичные адреса.
# Узкие маршруты (/32 к сайтам, подсети) и частные сети VPN (10.x.x.x) не считаются.
HIJACK_MAX_PREFIX = 16

# Сервис, у которого спрашиваем страну внешнего IP (без ключа, отвечает по-русски и по-английски)
GEO_HOST = "ip-api.com"

_iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)


class _MIB_IPFORWARDROW(ctypes.Structure):
    """Одна строка таблицы маршрутов IPv4 (все поля — DWORD)."""
    _fields_ = [(name, wt.DWORD) for name in (
        "dest", "mask", "policy", "next_hop", "if_index", "type", "proto", "age",
        "next_hop_as", "metric1", "metric2", "metric3", "metric4", "metric5",
    )]


class _MIB_IPADDRROW(ctypes.Structure):
    """Одна строка таблицы IPv4-адресов: адрес и индекс интерфейса, которому он принадлежит."""
    _fields_ = [
        ("addr", wt.DWORD), ("if_index", wt.DWORD), ("mask", wt.DWORD),
        ("bcast", wt.DWORD), ("reasm_size", wt.DWORD),
        ("unused1", ctypes.c_ushort), ("type", ctypes.c_ushort),
    ]


_iphlp.GetIpForwardTable.restype = wt.DWORD
_iphlp.GetIpForwardTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.ULONG), wt.BOOL]
_iphlp.GetIpAddrTable.restype = wt.DWORD
_iphlp.GetIpAddrTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.ULONG), wt.BOOL]
_ERROR_INSUFFICIENT_BUFFER = 122
_ROUTE_TYPE_DIRECT = 3  # MIB_IPROUTE_TYPE_DIRECT — маршрут On-link, без шлюза


def _ip(value: int) -> str:
    """DWORD из таблицы (байты в сетевом порядке) → строка «a.b.c.d»."""
    return socket.inet_ntoa(struct.pack("<I", value))


def _read_table(func, row_type):
    """Читает таблицу iphlpapi вида «DWORD число строк + строки». Пустой список при ошибке."""
    size = wt.ULONG(0)
    func(None, ctypes.byref(size), False)
    # Таблица может вырасти между вызовами (VPN как раз ставит маршруты) — пара попыток
    for _ in range(3):
        buf = ctypes.create_string_buffer(max(size.value, 4))
        rc = func(buf, ctypes.byref(size), False)
        if rc == 0:
            break
        if rc != _ERROR_INSUFFICIENT_BUFFER:
            return []
    else:
        return []
    count = ctypes.cast(buf, ctypes.POINTER(wt.DWORD))[0]
    rows = ctypes.cast(ctypes.addressof(buf) + 4, ctypes.POINTER(row_type))
    # Копируем строки: буфер освободится, когда функция вернётся
    return [row_type.from_buffer_copy(rows[i]) for i in range(count)]


def read_routes() -> list[dict]:
    """Все активные маршруты IPv4: dest, mask, prefix, gateway, if_index, metric."""
    routes = []
    for row in _read_table(_iphlp.GetIpForwardTable, _MIB_IPFORWARDROW):
        routes.append({
            "dest": _ip(row.dest),
            "mask": _ip(row.mask),
            "prefix": bin(row.mask).count("1"),
            "gateway": "0.0.0.0" if row.type == _ROUTE_TYPE_DIRECT else _ip(row.next_hop),
            "if_index": row.if_index,
            "metric": row.metric1,
        })
    return routes


def interface_ipv4(if_index: int) -> str | None:
    """IPv4-адрес интерфейса (например, 10.x.x.x у WireGuard-адаптера VPN) или None."""
    for row in _read_table(_iphlp.GetIpAddrTable, _MIB_IPADDRROW):
        if row.if_index == if_index and row.addr:
            return _ip(row.addr)
    return None


def _is_hijack(route: dict) -> bool:
    """Широкий маршрут в публичные адреса (кроме маршрута по умолчанию /0)."""
    if not 1 <= route["prefix"] <= HIJACK_MAX_PREFIX:
        return False
    try:
        net = ipaddress.ip_network(f"{route['dest']}/{route['prefix']}", strict=False)
    except ValueError:
        return False
    # Частные сети (10/8, 192.168/16 …) и multicast 224.0.0.0/4 (он есть у каждого адаптера) — не перехват
    return not (net.is_private or net.is_multicast)


def find_vpn(routes: list[dict]) -> tuple[int, list[dict]] | None:
    """Интерфейс, перехватывающий больше всего интернета (если хотя бы половину).

    Возвращает (индекс интерфейса, его маршруты-перехватчики) или None.
    """
    coverage: dict[int, int] = {}
    for r in routes:
        if _is_hijack(r):
            coverage[r["if_index"]] = coverage.get(r["if_index"], 0) + 2 ** (32 - r["prefix"])
    if not coverage:
        return None
    index = max(coverage, key=coverage.get)
    if coverage[index] < HIJACK_MIN_COVERAGE:
        return None
    return index, [r for r in routes if r["if_index"] == index and _is_hijack(r)]


def interface_present(routes: list[dict], if_index: int) -> bool:
    """Жив ли интерфейс: у отключённого адаптера Windows убирает все его маршруты."""
    return any(r["if_index"] == if_index for r in routes)


# Сокет «только через этот интерфейс» (IP_UNICAST_IF): Windows отправит пакеты именно через
# него, даже если по таблице маршрутов лучше другой. Значение — индекс интерфейса
# в сетевом порядке байтов. Вместе с привязкой к адресу интерфейса — двойная гарантия,
# что страну спросим через VPN, а не через провайдера.
IP_UNICAST_IF = 31


def pin_to_interface(sock: socket.socket, if_index: int):
    try:
        sock.setsockopt(socket.IPPROTO_IP, IP_UNICAST_IF, struct.pack(">I", if_index))
    except OSError:
        pass  # старая Windows — останется привязка к адресу


# ─── Свой DNS-запрос мимо DNS-клиента Windows ──────────────────────────────
#
# Сразу после подключения VPN DNS-клиент Windows иногда минутами отвечает «имя не найдено»
# (getaddrinfo failed, ошибка 11004), хотя сам туннель уже работает: видимо, запомнил
# неудачу, пока сеть поднималась. Тогда спрашиваем DNS сами — простым UDP-запросом.
# Кэш и настройки DNS-клиента Windows так не мешают.

# Публичные DNS — через туннель VPN. Напрямую у некоторых провайдеров их не пускают
# (запросы к 1.1.1.1 и 8.8.8.8 просто теряются), поэтому напрямую сначала спрашиваем роутер.
PUBLIC_DNS = ("1.1.1.1", "8.8.8.8")
DNS_TIMEOUT_SEC = 3.0


def _dns_query(host: str) -> tuple[int, bytes]:
    """Пакет DNS-запроса «A-запись для host» и его номер."""
    query_id = int.from_bytes(os.urandom(2), "big")
    # Заголовок: номер, флаги (0x0100 — «нужна рекурсия»), 1 вопрос, 0 ответов/прочего
    packet = struct.pack(">HHHHHH", query_id, 0x0100, 1, 0, 0, 0)
    for label in host.rstrip(".").split("."):
        raw = label.encode("idna")
        packet += bytes([len(raw)]) + raw
    packet += b"\x00" + struct.pack(">HH", 1, 1)  # тип A, класс IN
    return query_id, packet


def _skip_name(data: bytes, pos: int) -> int:
    """Пропустить имя в ответе DNS (метки или ссылку-сжатие 0xC0..) и вернуть позицию за ним."""
    while True:
        length = data[pos]
        if length == 0:
            return pos + 1
        if length & 0xC0 == 0xC0:
            return pos + 2
        pos += 1 + length


def _first_a_record(data: bytes, query_id: int) -> str | None:
    """Первый IPv4-адрес из ответа DNS или None (чужой ответ, ошибка, нет A-записей)."""
    try:
        answer_id, flags, questions, answers, _, _ = struct.unpack(">HHHHHH", data[:12])
        if answer_id != query_id or flags & 0x000F:  # 0x000F — код ошибки сервера
            return None
        pos = 12
        for _ in range(questions):
            pos = _skip_name(data, pos) + 4  # + тип и класс
        for _ in range(answers):
            pos = _skip_name(data, pos)
            rtype, rclass, _ttl, length = struct.unpack(">HHIH", data[pos:pos + 10])
            pos += 10
            if rtype == 1 and rclass == 1 and length == 4:
                return socket.inet_ntoa(data[pos:pos + 4])
            pos += length  # CNAME и прочее — пропускаем
    except (IndexError, struct.error):
        pass
    return None


def _router_dns() -> list[str]:
    """Роутеры (шлюзы маршрутов по умолчанию в частных сетях) — домашний роутер почти всегда
    ещё и DNS-сервер."""
    found = []
    for r in read_routes():
        if r["prefix"] != 0 or r["gateway"] in ("0.0.0.0", *found):
            continue
        try:
            if ipaddress.ip_address(r["gateway"]).is_private:
                found.append(r["gateway"])
        except ValueError:
            pass
    return found


def resolve_without_windows_dns(host: str, if_index: int, source_ip: str | None) -> str:
    """IPv4-адрес host своим DNS-запросом, мимо DNS-клиента Windows.

    Порядок: публичные DNS строго через интерфейс if_index (как и сам запрос страны) → роутер →
    публичные DNS обычным путём. Через интерфейс может не выйти: VPN в выборочном режиме ведёт
    через туннель только адреса сервисов (ошибка 10051 «сеть недоступна» — сразу, без ожидания).
    Это не страшно: адрес ip-api.com можно узнать откуда угодно, через туннель должен идти
    только сам запрос страны. Не ответил никто — OSError."""
    query_id, packet = _dns_query(host)
    errors = []
    attempts = ([(server, True) for server in PUBLIC_DNS]
                + [(server, False) for server in _router_dns()]
                + [(server, False) for server in PUBLIC_DNS])
    for server, pinned in attempts:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(DNS_TIMEOUT_SEC)
            if pinned:
                pin_to_interface(sock, if_index)
                if source_ip:
                    sock.bind((source_ip, 0))
            sock.sendto(packet, (server, 53))
            while True:  # чужие и опоздавшие ответы пропускаем до таймаута
                data, sender = sock.recvfrom(2048)
                if sender[0] == server:
                    address = _first_a_record(data, query_id)
                    if address:
                        return address
                    errors.append(f"{server}: нет адреса")
                    break
        except OSError as e:
            route = "через интерфейс" if pinned else "напрямую"
            errors.append(f"{server} {route}: {e.strerror or e}")
        finally:
            sock.close()
    raise OSError(f"DNS для {host} не ответил ({'; '.join(errors)})")
