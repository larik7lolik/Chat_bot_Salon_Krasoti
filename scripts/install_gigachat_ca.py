"""Добавляет российский доверенный CA из цепочки GigaChat OAuth в отдельный bundle.

Не отключает проверку TLS: стандартный набор certifi дополняется сертификатами
из цепочки ngw.devices.sberbank.ru. Субъекты добавленных сертификатов выводятся
в лог, чтобы можно было убедиться, что это Russian Trusted Root/Sub CA.
"""
from __future__ import annotations

import socket
import ssl
import tempfile
from pathlib import Path

import certifi

ROOT = Path(__file__).resolve().parent.parent
CERT_DIR = ROOT / "certs"
BUNDLE_PATH = CERT_DIR / "gigachat_ca_bundle.pem"
HOST = "ngw.devices.sberbank.ru"
PORT = 9443


def pem_subject(der: bytes) -> str:
    pem = ssl.DER_cert_to_PEM_cert(der)
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="ascii") as handle:
        handle.write(pem)
        path = Path(handle.name)
    try:
        info = ssl._ssl._test_decode_cert(str(path))
        return ", ".join(f"{key}={value}" for rdn in info.get("subject", ()) for key, value in rdn)
    finally:
        path.unlink(missing_ok=True)


def fetch_chain() -> list[bytes]:
    context = ssl._create_unverified_context()
    with socket.create_connection((HOST, PORT), timeout=15) as raw:
        with context.wrap_socket(raw, server_hostname=HOST) as secure:
            chain = secure.get_unverified_chain()
    if not chain:
        raise RuntimeError("Сервер не вернул цепочку сертификатов")
    return [bytes(item) for item in chain]


def main() -> None:
    CERT_DIR.mkdir(parents=True, exist_ok=True)
    chain = fetch_chain()
    ca_certs: list[bytes] = []
    print("Полученная цепочка:")
    for index, der in enumerate(chain):
        subject = pem_subject(der)
        print(f"  [{index}] {subject[:160]}")
        if "Russian Trusted" in subject:
            ca_certs.append(der)

    if not ca_certs:
        raise RuntimeError("В цепочке не найден Russian Trusted CA — bundle не создан")

    base = Path(certifi.where()).read_text(encoding="ascii")
    extras = "".join(ssl.DER_cert_to_PEM_cert(der) for der in ca_certs)
    BUNDLE_PATH.write_text(base.rstrip() + "\n\n" + extras, encoding="ascii")
    try:
        BUNDLE_PATH.chmod(0o644)
    except OSError:
        pass
    print(f"OK: создан bundle {BUNDLE_PATH.relative_to(ROOT)} с {len(ca_certs)} CA-сертификатами.")


if __name__ == "__main__":
    main()
