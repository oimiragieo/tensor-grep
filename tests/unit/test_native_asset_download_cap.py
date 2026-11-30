"""Audit #5: native-asset downloads (native front door + detached refresh/upgrade) must be
byte-capped so an oversized/malicious CDN response can't exhaust disk before checksum verification.
_download_native_frontdoor_asset enforces the cap by counting ACTUAL bytes read from the streamed
urlopen response as they arrive (frontdoor-download-held-fd task: urlretrieve's reporthook-based
enforcement was replaced by a held-fd urlopen + chunked-read loop to close a TOCTOU gap; the cap
semantics -- count real bytes read, not attacker-controlled Content-Length -- are unchanged)."""

import pytest

from tensor_grep.cli import main as tg_main
from tensor_grep.cli import native_download_stream, native_frontdoor
from tests.unit.test_native_download_collision import (
    _patch_worker_bytes,
    _patch_worker_download,
)


class _FakeResponse:
    """Minimal stand-in for the context-managed object urlopen() returns: .read(n) yields
    successive chunks from a fixed list, then empty bytes (EOF), same as a real socket response."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.read_timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.read_timeouts.append(value)

    def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc_info: object) -> bool:
        return False


def test_oversized_download_raises_via_streamed_byte_count(tmp_path, monkeypatch):
    _patch_worker_download(monkeypatch)
    monkeypatch.setattr(tg_main, "_MAX_NATIVE_ASSET_DOWNLOAD_BYTES", 100)

    # Simulate the CDN streaming past the cap: 200 bytes in one chunk, well over the 100-byte cap.
    def _fake_urlopen(url, timeout=None):
        return _FakeResponse([b"x" * 200])

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    dest = tmp_path / "a.bin"
    with pytest.raises(RuntimeError, match="exceeded"):
        tg_main._download_native_frontdoor_asset("https://example/asset.bin", dest)
    # Fail-closed: no partial/oversized artifact left behind at a valid-looking install path.
    assert not dest.exists()


def test_within_cap_download_succeeds(tmp_path, monkeypatch):
    _patch_worker_download(monkeypatch)
    monkeypatch.setattr(tg_main, "_MAX_NATIVE_ASSET_DOWNLOAD_BYTES", 1000)
    dest = tmp_path / "b.bin"

    def _fake_urlopen(url, timeout=None):
        return _FakeResponse([b"x" * 42])  # well under the cap

    monkeypatch.setattr("urllib.request.urlopen", _fake_urlopen)
    tg_main._download_native_frontdoor_asset("https://example/asset.bin", dest)
    assert dest.read_bytes() == b"x" * 42


def test_checksum_response_is_capped_by_actual_bytes(monkeypatch):
    _patch_worker_bytes(monkeypatch)
    monkeypatch.setattr(native_frontdoor, "_NATIVE_CHECKSUMS_MAX_BYTES", 8)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _url, timeout=None: _FakeResponse([b"x" * 9]),
    )

    assert tg_main._fetch_native_frontdoor_checksums("9.9.9") is None


def test_response_deadline_sets_each_blocking_read_to_the_remaining_budget(monkeypatch):
    monkeypatch.setattr(native_download_stream.time, "monotonic", lambda: 0.0)
    response = _FakeResponse([b"within-byte-cap"])

    def block_until_socket_timeout(_size: int = -1) -> bytes:
        assert response.read_timeouts[-1] == pytest.approx(1.0)
        raise TimeoutError("socket read reached the remaining total deadline")

    monkeypatch.setattr(response, "read", block_until_socket_timeout)
    with pytest.raises(TimeoutError, match="remaining total deadline"):
        list(
            native_download_stream.bounded_response_chunks(
                response,
                max_bytes=1024,
                deadline=1.0,
                label="test asset",
                read_timeout=30.0,
            )
        )
    assert response.read_timeouts == [pytest.approx(1.0)]
