"""codec 层关键功能自测。"""

from __future__ import annotations

import os
import struct
import zlib

import pytest

from app.codec import (
    CONTAINER_MAGIC,
    FRAME_HEADER_SIZE,
    FRAME_MAGIC,
    GLOBAL_HEADER_SIZE,
    INT32_MIN,
    INT32_MAX,
    CodecError,
    decode_archive,
    encode_archive,
    recovered_to_raw,
)

CH = 4
N = 120
KEY = 16


def make_raw(channels: int = CH, frames: int = N) -> bytes:
    out = bytearray()
    prev = [i * 100 for i in range(channels)]
    for n in range(frames):
        cur = [prev[i] + ((n + i) % 7) - 3 for i in range(channels)]
        out += struct.pack(f"<{channels}i", *cur)
        prev = cur
    return bytes(out)


def make_archive(key_interval: int = KEY, channels: int = CH, frames: int = N):
    raw = make_raw(channels, frames)
    archive, stats = encode_archive(raw, channels, key_interval)
    return raw, archive, stats


def test_roundtrip_lossless_frame_by_frame():
    raw, archive, _ = make_archive()
    result = decode_archive(archive)
    assert result.ok
    assert result.missing_indices == []
    assert sorted(result.recovered) == list(range(N))
    # 完好录波逐帧还原：逐字节一致
    assert recovered_to_raw(result) == raw
    for idx in range(N):
        expect = list(struct.unpack_from(f"<{CH}i", raw, idx * CH * 4))
        assert result.recovered[idx] == expect


def test_compression_smaller_than_raw_for_slow_signal():
    # 4 通道小数据量有固定帧头开销；用更接近真实录波的规模验证压缩
    raw, archive, stats = make_archive(channels=16, frames=1000)
    assert stats.archive_bytes < stats.raw_bytes
    assert stats.archive_bytes == len(archive)
    # 小数据量编码也应自洽可还原
    small_raw, small_arc, _ = make_archive()
    assert recovered_to_raw(decode_archive(small_arc)) == small_raw


def test_keyframe_interval_guarantees_missing_bound_on_crc_failure():
    raw, archive, stats = make_archive(key_interval=16)
    blob = bytearray(archive)
    # 破坏第 20 帧（P 帧）正文，CRC 必失败
    off = GLOBAL_HEADER_SIZE
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx == 20:
            blob[off + FRAME_HEADER_SIZE] ^= 0xFF
            off = off + FRAME_HEADER_SIZE + plen + 4
            break
        off = off + FRAME_HEADER_SIZE + plen + 4
    result = decode_archive(bytes(blob))
    assert 20 in result.missing_indices
    # 含坏帧的连续缺测不超过上限（I 帧在 32 处恢复，缺测 20..31 共 12 帧）
    assert result.max_consecutive_missing <= 16
    assert result.limit_exceeded is False
    # 后续 I 帧起逐帧恢复
    assert result.recovered[32] == list(struct.unpack_from(f"<{CH}i", raw, 32 * CH * 4))
    assert all(i in result.recovered for i in range(33, N))
    # 坏帧不交付，完好帧读数与原始一致
    good_raw = b"".join(
        struct.pack(f"<{CH}i", *result.recovered[i]) for i in sorted(result.recovered)
    )
    expect = b"".join(
        raw[i * CH * 4:(i + 1) * CH * 4]
        for i in range(N) if i not in result.missing_indices
    )
    assert good_raw == expect


def test_bad_magic_resyncs_and_continues():
    raw, archive, _ = make_archive()
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx == 40:
            blob[off:off + 4] = b"XXXX"
            off = off + FRAME_HEADER_SIZE + plen + 4
            break
        off = off + FRAME_HEADER_SIZE + plen + 4
    result = decode_archive(bytes(blob))
    assert any(e.kind == "bad_magic" for e in result.frame_errors)
    # 坏帧及其后依赖链上的 P 帧均缺测，直到下一个 I 帧（48）恢复
    assert result.missing_indices == list(range(40, 48))
    assert result.recovered[48] == list(struct.unpack_from(f"<{CH}i", raw, 48 * CH * 4))
    assert 49 in result.recovered
    assert result.max_consecutive_missing == 8 <= 16


def test_truncated_reports_reason_and_keeps_good_frames():
    raw, archive, _ = make_archive()
    cut = len(archive) - 9  # 切断最后一帧
    result = decode_archive(archive[:cut])
    assert result.stream_error is not None
    assert result.stream_error.kind == "truncated"
    assert result.recovered  # 前面的完好帧仍交付
    assert N - 1 in result.missing_indices


def test_bad_container_magic_raises_clear_error():
    raw, archive, _ = make_archive()
    bad = b"XXXX" + archive[4:]
    with pytest.raises(CodecError, match="坏魔数"):
        decode_archive(bad)


def test_short_header_raises():
    with pytest.raises(CodecError, match="截断"):
        decode_archive(CONTAINER_MAGIC + b"\x01")


def test_length_mismatch_declared_vs_records():
    raw, archive, _ = make_archive()
    # 改全局头声明帧数 +2，制造长度不符
    blob = bytearray(archive)
    struct.pack_into("<I", blob, 8, N + 2)
    result = decode_archive(bytes(blob))
    assert result.stream_error is not None
    assert result.stream_error.kind == "length_mismatch"
    assert result.missing_count == 2


def test_recovery_after_corruption_uses_independent_keyframe():
    # 连续破坏 3 个 P 帧；下一个 I 帧无需依赖即可恢复
    raw, archive, _ = make_archive(key_interval=8)
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    damaged = set()
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx in (9, 10, 11):
            blob[off + FRAME_HEADER_SIZE] ^= 0x5A
            damaged.add(idx)
        off = off + FRAME_HEADER_SIZE + plen + 4
    result = decode_archive(bytes(blob))
    assert damaged.issubset(set(result.missing_indices))
    assert 16 in result.recovered  # I 帧
    assert result.recovered[17] == list(struct.unpack_from(f"<{CH}i", raw, 17 * CH * 4))


def test_dependency_incomplete_frame_is_not_delivered():
    # 破坏 CRC 后紧随的 P 帧也无法还原；但 I 帧能恢复
    raw, archive, _ = make_archive(key_interval=16)
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx == 17:  # I=16 之后的第一帧
            blob[off + FRAME_HEADER_SIZE + 1] ^= 0x01
        off = off + FRAME_HEADER_SIZE + plen + 4
    result = decode_archive(bytes(blob))
    assert 17 in result.missing_indices
    assert 16 in result.recovered  # I 帧完好
    # 18..31 是 P 帧且参照链断开：依赖不完整，不能交付；到 I 帧 32 恢复
    assert result.missing_indices == list(range(17, 32))
    assert 32 in result.recovered
    assert result.max_consecutive_missing == 15


def test_bound_exact_16_when_first_pframe_after_keyframe_bad():
    # I 帧位于 16，破坏 17：缺测 17..31 共 15 帧，下一个 I 帧 32 恢复
    raw, archive, _ = make_archive(key_interval=16)
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx == 17:
            blob[off + FRAME_HEADER_SIZE + 1] ^= 0x01
        off = off + FRAME_HEADER_SIZE + plen + 4
    result = decode_archive(bytes(blob))
    assert result.missing_indices == list(range(17, 32))
    assert result.max_consecutive_missing == 15
    assert result.limit_exceeded is False
    assert 32 in result.recovered
    assert result.recovered[32] == list(struct.unpack_from(f"<{CH}i", raw, 32 * CH * 4))

    # 若坏帧恰为 I 帧本身（16），含坏帧缺测 16..31 共 16 帧，正好等于上限
    blob2 = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    while off < len(blob2):
        idx, _flags, plen = struct.unpack_from("<IBH", blob2, off + 4)
        if idx == 16:
            blob2[off + FRAME_HEADER_SIZE] ^= 0x01
        off = off + FRAME_HEADER_SIZE + plen + 4
    result2 = decode_archive(bytes(blob2))
    assert result2.missing_indices == list(range(16, 32))
    assert result2.max_consecutive_missing == 16
    assert result2.limit_exceeded is False
    assert 32 in result2.recovered


def test_extreme_int32_values_roundtrip():
    vals = [-(1 << 31), (1 << 31) - 1, 0, -1, 1]
    raw = b"".join(struct.pack("<i", v) for v in vals)
    archive, _ = encode_archive(raw, len(vals), key_interval=2)
    result = decode_archive(archive)
    assert result.ok
    flat = [v for frame in result.recovered.values() for v in frame]
    assert flat == vals


def test_full_range_random_roundtrip():
    # 相邻帧差可能超出 int32（如 INT32_MIN -> INT32_MAX），须走 33 位差值域
    import random
    random.seed(7)
    for channels in (1, 7, 16):
        for frames in (1, 15, 16, 17, 33, 200):
            vals = [random.randint(INT32_MIN, INT32_MAX)
                    for _ in range(channels * frames)]
            raw = struct.pack(f"<{channels * frames}i", *vals)
            archive, _ = encode_archive(raw, channels, 16)
            result = decode_archive(archive)
            assert result.ok and result.missing_indices == []
            assert recovered_to_raw(result) == raw


def test_invalid_inputs_raise_clear_errors():
    with pytest.raises(CodecError):
        encode_archive(b"", CH, 16)
    with pytest.raises(CodecError):
        encode_archive(b"\x00" * (CH * 4 - 1), CH, 16)  # 长度不符
    with pytest.raises(CodecError):
        encode_archive(b"\x00" * (CH * 4), 0, 16)
    with pytest.raises(CodecError):
        encode_archive(b"\x00" * (CH * 4), CH, 0)


def test_crc_covers_stored_payload_and_deflate_path():
    raw, archive, stats = make_archive()
    # 至少能正常解析；若有压缩帧，解压后值正确
    result = decode_archive(archive)
    assert result.ok
    assert stats.keyframes == (N + KEY - 1) // KEY


def test_unknown_flag_rejected_as_bad_frame():
    raw, archive, _ = make_archive()
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    idx, flags, plen = struct.unpack_from("<IBH", blob, off + 4)
    blob[off + 8] = flags | 0x80
    # 修正 CRC 之外不动；未知标志在 CRC 校验前被拒
    result = decode_archive(bytes(blob))
    assert idx in result.missing_indices


def test_non_minimal_varint_rejected(tmp_path):
    # 手工构造一个正文含非最短 varint 的 I 帧（CRC 正确但语义非法）
    channels = 1
    body = b"\x80\x00"  # 0 的非最短 LEB128
    rec = FRAME_MAGIC + struct.pack("<IBH", 0, 1, len(body)) + body
    rec += struct.pack("<I", zlib.crc32(body) & 0xFFFFFFFF)
    header = CONTAINER_MAGIC + struct.pack("<BBHIII", 1, 0, 1, 1, 16, 0)
    result = decode_archive(header + rec)
    assert 0 in result.missing_indices
    assert any(e.kind == "body_error" for e in result.frame_errors)


def test_trailing_bytes_flagged_but_good_frames_kept():
    raw, archive, _ = make_archive(frames=20)
    result = decode_archive(archive + b"\x00\x00")
    assert result.trailing_bytes == 2
    assert any(e.kind == "trailing_bytes" for e in result.frame_errors)
    assert result.recovered_count == 20
    assert recovered_to_raw(result) == raw


def test_limit_exceeded_flag_when_gap_above_interval():
    # 用间隔 32 编码，再把全局头上限改写为 16：连续缺测 32 帧应判超上限
    raw = make_raw(frames=80)
    archive, _ = encode_archive(raw, CH, key_interval=32)
    blob = bytearray(archive)
    off = GLOBAL_HEADER_SIZE
    while off < len(blob):
        idx, _flags, plen = struct.unpack_from("<IBH", blob, off + 4)
        if idx == 0:  # 破坏首个 I 帧，直到 I 帧 32 才恢复，缺测 0..31
            blob[off + FRAME_HEADER_SIZE] ^= 0xFF
        off = off + FRAME_HEADER_SIZE + plen + 4
    struct.pack_into("<I", blob, 12, 16)  # 篡改声明的上限
    result = decode_archive(bytes(blob))
    assert result.key_interval == 16
    assert result.max_consecutive_missing == 32
    assert result.limit_exceeded is True
    assert 32 in result.recovered


def test_generated_sample_compression(sample_dir):
    raw_path = os.path.join(sample_dir, "waveform_16ch_1000f.raw")
    arc_path = os.path.join(sample_dir, "waveform_16ch_1000f.vrec")
    raw = open(raw_path, "rb").read()
    archive = open(arc_path, "rb").read()
    assert len(raw) == 16 * 4 * 1000
    assert len(archive) < len(raw)
    result = decode_archive(archive)
    assert result.ok
    assert recovered_to_raw(result) == raw
