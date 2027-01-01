"""Isolated stdlib worker for wall-clock-bounded native release downloads."""

from __future__ import annotations

import os
import ssl
import sys
import time
import urllib.parse
import urllib.request
from typing import Any, BinaryIO, cast

_CHUNK_BYTES = 1024 * 1024


def _trusted_ssl_context() -> ssl.SSLContext:
    try:
        import truststore

        context = cast(ssl.SSLContext, truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        return context
    except ImportError:
        pass
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = True
        context.verify_mode = ssl.CERT_REQUIRED
        if sys.platform == "win32" and hasattr(ssl, "enum_certificates"):
            certificates = [
                ssl.DER_cert_to_PEM_cert(certificate)
                for certificate, encoding, trust in ssl.enum_certificates("ROOT")
                if encoding == "x509_asn"
                and (trust is True or (isinstance(trust, set) and "1.3.6.1.5.5.7.3.1" in trust))
            ]
            if not certificates:
                raise RuntimeError("trusted Windows root certificate store is empty") from None
            context.load_verify_locations(cadata="".join(certificates))
            return context
        paths = ssl.get_default_verify_paths()
        cafile = (
            paths.openssl_cafile
            if paths.openssl_cafile and os.path.isfile(paths.openssl_cafile)
            else None
        )
        capath = (
            paths.openssl_capath
            if paths.openssl_capath and os.path.isdir(paths.openssl_capath)
            else None
        )
        if cafile is None and capath is None:
            raise RuntimeError("compiled system CA roots are unavailable") from None
        context.load_verify_locations(cafile=cafile, capath=capath)
        return context


def _remaining(deadline: float, timeout: float, label: str) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{label} download exceeded its deadline")
    return min(timeout, remaining)


def _open_with_trusted_tls(url: str, *, deadline: float, request_timeout: float, label: str) -> Any:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "github.com":
        raise ValueError("native release downloads require an HTTPS github.com URL")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_trusted_ssl_context()),
    )
    return opener.open(url, timeout=_remaining(deadline, request_timeout, label))


def _response_is_closed(response: Any) -> bool:
    isclosed = getattr(response, "isclosed", None)
    return callable(isclosed) and isclosed() is True


def _set_read_timeout(response: Any, timeout: float) -> None:
    for candidate in (
        response,
        getattr(response, "fp", None),
        getattr(getattr(response, "fp", None), "raw", None),
        getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None),
    ):
        settimeout = getattr(candidate, "settimeout", None)
        if settimeout is not None:
            settimeout(max(0.001, timeout))
            return
    raise RuntimeError("download response does not expose an adjustable read timeout")


def _download(
    url: str,
    output: BinaryIO,
    *,
    max_bytes: int,
    deadline_seconds: float,
    request_timeout: float,
    label: str,
) -> None:
    deadline = time.monotonic() + deadline_seconds
    total = 0
    with _open_with_trusted_tls(
        url,
        deadline=deadline,
        request_timeout=request_timeout,
        label=label,
    ) as response:
        while True:
            remaining = _remaining(deadline, request_timeout, label)
            if _response_is_closed(response):
                return
            _set_read_timeout(response, remaining)
            # The parent restarts a download whose file stops growing, so write what has arrived.
            chunk = response.read1(min(_CHUNK_BYTES, max_bytes - total + 1))
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{label} download exceeded its deadline")
            if not chunk:
                return
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"{label} download exceeded {max_bytes} bytes")
            output.write(chunk)
            output.flush()


def main(argv: list[str]) -> int:
    if len(argv) != 6:
        return 2
    url, max_bytes, deadline_seconds, request_timeout, label = argv[1:]
    try:
        _download(
            url,
            sys.stdout.buffer,
            max_bytes=int(max_bytes),
            deadline_seconds=float(deadline_seconds),
            request_timeout=float(request_timeout),
            label=label,
        )
    except Exception as exc:
        print(f"{label} download failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
