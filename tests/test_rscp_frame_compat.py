"""Tests for the RSCP frame reassembly patch."""

from __future__ import annotations

from collections.abc import Generator
from itertools import count
import socket
import struct

from e3dc._e3dc_rscp_local import E3DC_RSCP_local
from e3dc._RSCPEncryptDecrypt import RSCPEncryptDecrypt
from e3dc._rscpLib import endianSwapUint16, rscpEncode, rscpFrame
from e3dc._rscpTags import RscpTag, RscpType
import pytest

from custom_components.e3dc_rscp.rscp_frame_compat import _receive_full_frame

KEY = b"test-key"
TAG = RscpTag.RSCP_AUTHENTICATION_USER
FRAME_LENGTHS = [57, 150, 201, 443, 726]
# Frame header (18), CRC (4) and the header of the single CString value (7).
OVERHEAD = 29


def _build_frame(length: int, zeros: int) -> tuple[str, bytes]:
    """Return text and frame, the frame ending in exactly ``zeros`` null bytes."""
    for number in count():
        text = f"{number:x}".rjust(length - OVERHEAD, "x")
        frame = rscpFrame(rscpEncode((TAG, RscpType.CString, text)))
        if len(frame) - len(frame.rstrip(b"\x00")) == zeros:
            assert len(frame) == length
            return text, frame
    raise AssertionError("unreachable")


class _Link:
    """Client under test, connected to a simulated device."""

    def __init__(self, client_socket: socket.socket, device: socket.socket) -> None:
        self.client = E3DC_RSCP_local("user", "password", "127.0.0.1", "unused")
        self.client.socket.close()
        self.client.socket = client_socket
        self.client.encdec = RSCPEncryptDecrypt(KEY)
        self.device = device
        self.device_encdec = RSCPEncryptDecrypt(KEY)

    def encrypt(self, frame: bytes) -> bytes:
        """Encrypt a frame as the device does."""
        return self.device_encdec.encrypt(frame)


@pytest.fixture(name="link")
def link_fixture(socket_enabled: None) -> Generator[_Link]:
    """Provide a connected socket pair with a short receive timeout."""
    client_socket, device = socket.socketpair()
    client_socket.settimeout(0.2)
    with client_socket, device:
        yield _Link(client_socket, device)


class _ChunkSocket:
    """Socket returning predefined chunks, so that splits are deterministic."""

    def __init__(self, data: bytes, cuts: list[int]) -> None:
        bounds = [0, *cuts, len(data)]
        self.chunks = [
            data[a:b] for a, b in zip(bounds, bounds[1:], strict=False) if a < b
        ]

    def recv(self, _size: int) -> bytes:
        """Return the next chunk, or time out like an idle connection."""
        if not self.chunks:
            raise TimeoutError
        return self.chunks.pop(0)


@pytest.mark.parametrize("length", FRAME_LENGTHS)
@pytest.mark.parametrize("zeros", [0, 1])
def test_single_read(link: _Link, length: int, zeros: int) -> None:
    """A complete frame is decoded without waiting for more data."""
    text, frame = _build_frame(length, zeros)
    link.device.sendall(link.encrypt(frame))

    assert _receive_full_frame(link.client)[2] == text


def test_multiple_trailing_zeros(link: _Link) -> None:
    """More than one stripped null byte is restored."""
    text, frame = _build_frame(57, 2)
    link.device.sendall(link.encrypt(frame))

    assert _receive_full_frame(link.client)[2] == text


@pytest.mark.parametrize("length", [64, 65, 66])
@pytest.mark.parametrize("zeros", [0, 1])
def test_block_boundaries(link: _Link, length: int, zeros: int) -> None:
    """Frames filling the last block, or barely reaching into it, are decoded."""
    text, frame = _build_frame(length, zeros)
    link.device.sendall(link.encrypt(frame))

    assert _receive_full_frame(link.client)[2] == text


@pytest.mark.parametrize("zeros", [0, 1])
@pytest.mark.parametrize("cuts", [[10], [32], [100], [192], [223], [7, 50, 129, 200]])
def test_split_frame(link: _Link, zeros: int, cuts: list[int]) -> None:
    """Split frames are reassembled and leave a usable decrypt state."""
    for _ in range(2):
        text, frame = _build_frame(201, zeros)
        chunks = _ChunkSocket(link.encrypt(frame), cuts)
        link.client.socket = chunks  # type: ignore[assignment]

        assert _receive_full_frame(link.client)[2] == text
        assert not chunks.chunks


def test_split_after_null_bytes(link: _Link) -> None:
    """Null bytes at the end of a partial read do not end the frame early."""
    data = b"\x00" * 100 + b"end"
    frame = rscpFrame(rscpEncode((TAG, RscpType.ByteArray, data)))
    link.client.socket = _ChunkSocket(link.encrypt(frame), [64, 96])  # type: ignore[assignment]

    assert _receive_full_frame(link.client)[2] == data


def test_consecutive_responses(link: _Link) -> None:
    """The cipher state stays in sync across several responses."""
    for length, zeros in [(57, 1), (150, 0), (201, 1), (443, 1), (64, 0), (726, 1)]:
        text, frame = _build_frame(length, zeros)
        link.device.sendall(link.encrypt(frame))

        assert _receive_full_frame(link.client)[2] == text


def test_header_shortened_by_null_bytes(
    link: _Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block stripped to less than a header is still recognised as complete."""
    # No CRC and an all-zero payload: only 17 bytes survive the padding removal.
    frame = struct.pack(
        "<HHIIIH7s",
        endianSwapUint16(0xE3DC),
        endianSwapUint16(0x01),
        1,
        0,
        0,
        7,
        bytes(7),
    )
    decoded: list[bytes] = []

    def _decode(data: bytes) -> tuple[None, int]:
        decoded.append(data)
        return None, len(data)

    monkeypatch.setattr(
        "custom_components.e3dc_rscp.rscp_frame_compat.rscpDecode", _decode
    )
    link.device.sendall(link.encrypt(frame))

    _receive_full_frame(link.client)

    assert decoded[0][: len(frame)] == frame
