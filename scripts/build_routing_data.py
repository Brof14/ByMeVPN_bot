"""Generate ``routing_data.py`` from v2fly geosite/geoip snapshots.

Happ ships a trimmed ``geosite.dat``/``geoip.dat`` that is missing many
sections (``INSTAGRAM``, ``CATEGORY-ADS-ALL``, ...).  Xray aborts the whole
core when a referenced section is absent, so the public subscription inlines
the Russian/private routing data it needs instead of referencing sections.

Usage::

    python scripts/build_routing_data.py [GEOSITE_DAT] [GEOIP_DAT]

Defaults point at the assets installed next to the x-ui panel.  The generated
module is committed so the bot image does not depend on those assets.
"""
from __future__ import annotations

import ipaddress
import sys
from pathlib import Path
from typing import Iterable, List, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GEOSITE = "/usr/local/x-ui/bin/geosite.dat"
DEFAULT_GEOIP = "/usr/local/x-ui/bin/geoip.dat"
OUTPUT = ROOT / "routing_data.py"

# Domain attribute types used by the v2fly dat format.
PLAIN, DOMAIN, FULL = 1, 2, 3
PREFIX = {PLAIN: "keyword:", DOMAIN: "domain:", FULL: "full:"}

RU_SUFFIXES = ("domain:ru", "domain:su", "domain:xn--p1ai")

# Russian brands and app/CDN domains outside .ru/.su/.рф that are not always
# present in the upstream category-ru snapshot.  They must resolve and route
# directly even when their CDN answers with a non-Russian edge address.
SUPPLEMENTAL_RU_DOMAINS = [
    # Marketplaces, banks and payment services that use .com/.bank/.cloud
    # domains or foreign CDNs outside the upstream category-ru snapshot.
    "wildberries.com",
    "sber.com",
    "sberbank.com",
    "domclick.com",
    "yoomoney.com",
    "qiwi.com",
    "wbbasket.net",
    "wbbasket.com",
    "wbcdn.net",
    "wbstatic.net",
    "tinkoff.com",
    "tbank.com",
    "tcsbank.ru",
    "alfabank.com",
    "alfa.bank",
    "vtb.com",
    "vtb24.com",
    "raiffeisen.com",
    "sovcombank.com",
    "gazprombank.com",
    "rosbank.com",
    "psbank.com",
    "mkb.com",
    "homecredit.com",
    "otpbank.com",
    "unicreditbank.com",
    "ozon.com",
    "ozon.kg",
    "megamarket.com",
    "dns-shop.com",
    "mvideo.com",
    "citilink.com",
    "lamoda.com",
    "goldapple.com",
    "letu.com",
    "sbermarket.com",
    "delivery-club.com",
    "samokat.com",
    "vkusvill.com",
    "magnit.com",
    "auchan.com",
    "metro-cc.com",
    "perekrestok.com",
    "dixy.com",
    "pyaterochka.com",
    "podedu.com",
    # Transport, travel and maps
    "aeroflot.com",
    "s7.com",
    "pobeda.aero",
    "rzd.com",
    "utair.com",
    "tutu.com",
    "ostrovok.com",
    "2gis.com",
    "citymobil.com",
    "city-mobil.com",
    # Media, social and cloud
    "kinopoisk.com",
    "ivi.com",
    "ivi.tv",
    "rutube.com",
    "more.tv",
    "okko.tv",
    "premier.one",
    "vk-video.com",
    "vk.app",
    "vk.com",
    "vk.me",
    "vk.cc",
    "vk.link",
    "vk.company",
    "vkpayments.com",
    "vkplay.com",
    "vk-cdn.net",
    "vk-cdn.me",
    "vkuservideo.net",
    "vkuser.net",
    "userapi.com",
    "usersapi.com",
    "mycdn.me",
    "imgsmail.ru",
    "smailik.com",
    "yandex.com",
    "yandex.net",
    "yastatic.net",
    "yandexcloud.net",
    "yandexcloud.com",
    "storage.yandexcloud.net",
    "yandex-team.com",
    "yandex-team.net",
    "ya.com",
    "dzen.ru",
    "tass.com",
    "rt.com",
    "timeweb.cloud",
    # Telecom and ISPs
    "mts.com",
    "beeline.com",
    "megafon.com",
    "tele2.com",
    "yota.com",
    "rostelecom.com",
    "domru.ru",
    "t2.ru",
    # Industry / corporate
    "gazprom.com",
    "lukoil.com",
    "rosneft.com",
    "nornickel.com",
    "severstal.com",
    "nlmk.com",
    "rusal.com",
    "tatneft.com",
]

PRIVATE_IPS = [
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "224.0.0.0/4",
    "255.255.255.255/32",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
]


def _varint(buf: bytes, index: int) -> Tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = buf[index]
        index += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, index


def _fields(buf: bytes) -> Iterable[Tuple[int, int, object]]:
    index = 0
    while index < len(buf):
        key, index = _varint(buf, index)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, index = _varint(buf, index)
        elif wire == 2:
            length, index = _varint(buf, index)
            value = buf[index:index + length]
            index += length
        elif wire == 5:
            value = buf[index:index + 4]
            index += 4
        elif wire == 1:
            value = buf[index:index + 8]
            index += 8
        else:  # pragma: no cover - malformed asset
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield field, wire, value


def _geosite_categories(path: str) -> dict:
    """Return ``{CATEGORY: ["domain:...", ...]}`` from a geosite.dat."""
    result = {}
    for field, wire, entry in _fields(Path(path).read_bytes()):
        if field != 1 or wire != 2:
            continue
        code = None
        domains: List[str] = []
        for f2, w2, v2 in _fields(entry):
            if f2 == 1 and w2 == 2:
                code = v2.decode()
            elif f2 == 2 and w2 == 2:
                kind, value = DOMAIN, None
                for f3, w3, v3 in _fields(v2):
                    if f3 == 1 and w3 == 0:
                        kind = v3
                    elif f3 == 2 and w3 == 2:
                        value = v3.decode()
                if value:
                    domains.append(PREFIX.get(kind, "domain:") + value)
        if code:
            result[code] = domains
    return result


def _ru_prefixes(path: str) -> Tuple[List[str], List[str]]:
    """Return aggregated ``(ipv4, ipv6)`` Russian networks from geoip.dat.

    Both families are kept: apps that resolve names with their own resolver can
    receive AAAA records, and raw IPv6 connections to Russian services must go
    ``direct`` too instead of leaking through the foreign proxy exit.
    """
    networks: List[ipaddress._BaseNetwork] = []
    for field, wire, entry in _fields(Path(path).read_bytes()):
        if field != 1 or wire != 2:
            continue
        code = None
        cidrs = []
        for f2, w2, v2 in _fields(entry):
            if f2 == 1 and w2 == 2:
                code = v2.decode()
            elif f2 == 2 and w2 == 2:
                address = None
                prefix = 0
                for f3, w3, v3 in _fields(v2):
                    if f3 == 1 and w3 == 2:
                        address = v3
                    elif f3 == 2 and w3 == 0:
                        prefix = v3
                if address is not None and len(address) in (4, 16):
                    cidrs.append(ipaddress.ip_network((address, prefix), strict=False))
        if code == "RU":
            networks = cidrs
    # Keep every aggregated Russian network.  Dropping larger prefixes used to
    # miss most small/medium Russian networks (including major banks,
    # marketplaces and CDNs), so their raw-IP connections went through proxy.
    v4 = [net for net in networks if net.version == 4]
    v6 = [net for net in networks if net.version == 6]
    return (
        [str(net) for net in ipaddress.collapse_addresses(v4)],
        [str(net) for net in ipaddress.collapse_addresses(v6)],
    )


def _dedupe(values: Sequence[str]) -> List[str]:
    seen = set()
    ordered = []
    for value in values:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


def _covered_by_ru_suffix(value: str) -> bool:
    domain = value.split(":", 1)[1]
    return domain in ("ru", "su", "xn--p1ai") or domain.endswith(
        (".ru", ".su", ".xn--p1ai")
    )


def _render_list(name: str, values: Sequence[str]) -> str:
    body = "\n".join(f'    "{value}",' for value in values)
    return f"{name} = [\n{body}\n]\n"


def build(geosite_path: str, geoip_path: str) -> str:
    categories = _geosite_categories(geosite_path)
    ru_domains = [
        value
        for value in _dedupe(
            categories.get("CATEGORY-RU", [])
            + ["domain:" + domain for domain in SUPPLEMENTAL_RU_DOMAINS]
        )
        if not _covered_by_ru_suffix(value)
    ]
    private_domains = _dedupe(categories.get("PRIVATE", []))
    ru_ips, ru_ips_v6 = _ru_prefixes(geoip_path)
    parts = [
        '"""Inline routing data for clients with trimmed geosite/geoip assets.\n\n'
        "Generated by ``scripts/build_routing_data.py`` from the v2fly\n"
        "``geosite.dat``/``geoip.dat`` snapshots.  Do not edit by hand; rerun the\n"
        "script after refreshing the assets.\n"
        '"""\n',
        _render_list("RU_DOMAIN_SUFFIXES", RU_SUFFIXES),
        _render_list("PRIVATE_DOMAINS", private_domains),
        _render_list("RU_DOMAINS", ru_domains),
        _render_list("PRIVATE_IPS", PRIVATE_IPS),
        _render_list("RU_IPS", ru_ips),
        _render_list("RU_IPS_V6", ru_ips_v6),
    ]
    return "\n".join(parts)


def main(argv: Sequence[str]) -> int:
    geosite = argv[1] if len(argv) > 1 else DEFAULT_GEOSITE
    geoip = argv[2] if len(argv) > 2 else DEFAULT_GEOIP
    OUTPUT.write_text(build(geosite, geoip), encoding="utf-8")
    print(f"wrote {OUTPUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
