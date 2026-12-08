"""
Gemeinsames HTTP-Setup für alle aiohttp-Sessions des Bots.

mc.yl.gs liefert eine Let's-Encrypt-Kette über Root YE/ISRG Root X2. Mit dem
Windows-Zertifikatsspeicher scheitert Python daran ("certificate has
expired"); mit dem certifi-Bundle klappt die Prüfung überall. Deshalb laufen
alle Sessions über einen certifi-SSL-Kontext.
"""
import ssl

import aiohttp
import certifi

_SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())


def new_session(timeout: aiohttp.ClientTimeout | None = None) -> aiohttp.ClientSession:
    """aiohttp-Session mit certifi-Zertifikaten (und optionalem Timeout)."""
    return aiohttp.ClientSession(
        timeout=timeout,
        connector=aiohttp.TCPConnector(ssl=_SSL_CONTEXT),
    )
