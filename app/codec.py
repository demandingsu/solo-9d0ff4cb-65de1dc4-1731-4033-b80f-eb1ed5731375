"""无损二进制差分编解码器（振动录波帧）。

容器格式（小端）
================

全局头 20 字节::

    偏移  长度  字段
    0     4     容器魔数 b"VREC"
    4     1     版本号（当前为 1）
    5     1     全局标志位（保留，必须为 0）
    6     2     通道数 uint16
    8     4     声明帧数 uint32
    12    4     关键帧间隔 uint32（即“连续缺测上限”，含坏帧）
    16    4     保留 uint32（必须为 0）

其后顺序存放 ``frame_count`` 个帧记录，每条::

    偏移  长度  字段
    0     4     帧魔数 b"VFRM"
    4     4     帧号 uint32
    8     1     帧标志：bit0=关键帧(I)，bit1=正文已 zlib 压缩
    9     2     正文长度 uint16
    11    N     正文（LEB128/zigzag 差分或绝对值，可能再 zlib）
    11+N  4     正文 CRC32（对“存储的正文字节”校验）

关键帧（I 帧）正文为各通道绝对值；其余为 P 帧，存放相对上一帧同通道
的差值。每 ``key_interval`` 帧出现一个 I 帧，因此单个坏帧导致的连续
缺测（含坏帧本身）不超过 ``key_interval``，下一个完好 I 帧即可独立
恢复，无需依赖前面的数据。
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from typing import Optional

CONTAINER_MAGIC = b"VREC"
FRAME_MAGIC = b"VFRM"
FORMAT_VERSION = 1
GLOBAL_HEADER_SIZE = 20
FRAME_HEADER_SIZE = 11  # magic(4) + index(4) + flags(1) + payload_len(2)
CRC_SIZE = 4

FLAG_KEYFRAME = 0x01
FLAG_DEFLATED = 0x02
KNOWN_FRAME_FLAGS = FLAG_KEYFRAME | FLAG_DEFLATED

INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1
UINT32_MAX = (1 << 32) - 1
# 差值域：两帧同通道之差落在 [-2^32, 2^32-1]，zigzag 后为 33 位无符号
INT33_MIN = -(1 << 32)
INT33_MAX = (1 << 32) - 1
UINT33_MAX = (1 << 33) - 1
MAX_VARINT_BYTES = 5

MAX_CHANNELS = 64
MAX_KEY_INTERVAL = 4096
MAX_PAYLOAD_LEN = 0xFFFF


class CodecError(ValueError):
    """全局头级别等不可继续解析的错误。"""


# ---------------------------------------------------------------------------
# zigzag + 无符号 LEB128
# ---------------------------------------------------------------------------

def _zigzag_encode(x: int) -> int:
    # 绝对值走 32 位、差值走 33 位有符号域
    return (x << 1) ^ (x >> 63)


def _zigzag_decode(u: int) -> int:
    return (u >> 1) ^ -(u & 1)


def _uvarint_encode(u: int) -> bytes:
    if u < 0:
        raise ValueError("unsigned varint got negative value")
    out = bytearray()
    while True:
        b = u & 0x7F
        u >>= 7
        if u:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _uvarint_decode(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    u = 0
    start = pos
    while True:
        if pos >= len(buf):
            raise CodecError("正文截断：varint 不完整")
        if pos - start >= MAX_VARINT_BYTES:
            raise CodecError("正文非法：varint 超过 5 字节（超出 33 位域）")
        b = buf[pos]
        pos += 1
        group = b & 0x7F
        u |= group << shift
        if not (b & 0x80):
            # 拒绝非最短编码，防止歧义数据
            if shift > 0 and group == 0:
                raise CodecError("正文非法：varint 非最短编码")
            break
        shift += 7
    if u > UINT33_MAX:
        raise CodecError("正文非法：varint 超出 33 位差值域")
    return u, pos


# ---------------------------------------------------------------------------
# 帧正文
# ---------------------------------------------------------------------------

def _encode_body(values: list[int], prev: Optional[list[int]], is_keyframe: bool) -> bytes:
    out = bytearray()
    for i, v in enumerate(values):
        if not is_keyframe and prev is not None:
            v = v - prev[i]
        out += _uvarint_encode(_zigzag_encode(v))
    return bytes(out)


def _decode_body(payload: bytes, channels: int, is_keyframe: bool,
                 prev: Optional[list[int]]) -> list[int]:
    values: list[int] = []
    pos = 0
    for _ in range(channels):
        u, pos = _uvarint_decode(payload, pos)
        z = _zigzag_decode(u)
        if is_keyframe:
            if z < INT32_MIN or z > INT32_MAX:
                raise CodecError("正文非法：I 帧绝对值超出 int32 范围")
        else:
            if z < INT33_MIN or z > INT33_MAX:
                raise CodecError("正文非法：差值超出 33 位域")
        values.append(z)
    if pos != len(payload):
        raise CodecError(f"正文长度不符：解码 {channels} 通道后仍有 {len(payload) - pos} 字节")
    if not is_keyframe:
        if prev is None:
            raise CodecError("依赖不完整：缺少可参照的前一帧")
        values = [prev[i] + values[i] for i in range(channels)]
        for v in values:
            if v < INT32_MIN or v > INT32_MAX:
                raise CodecError("正文非法：还原值超出 int32 范围")
    return values


# ---------------------------------------------------------------------------
# 编码
# ---------------------------------------------------------------------------

@dataclass
class EncodeStats:
    frame_count: int
    channels: int
    key_interval: int
    keyframes: int
    pframes: int
    deflated_frames: int
    raw_bytes: int
    archive_bytes: int


def _validate_params(channels: int, key_interval: int) -> None:
    if not isinstance(channels, int) or not (1 <= channels <= MAX_CHANNELS):
        raise CodecError(f"通道数必须在 1..{MAX_CHANNELS} 之间")
    if not isinstance(key_interval, int) or not (1 <= key_interval <= MAX_KEY_INTERVAL):
        raise CodecError(f"连续缺测帧数上限必须在 1..{MAX_KEY_INTERVAL} 之间")


def encode_archive(raw: bytes, channels: int, key_interval: int) -> tuple[bytes, EncodeStats]:
    """把定宽 int32-LE 多通道采样帧编码为归档字节串。

    ``key_interval`` 即单帧校验失败时允许的最大连续缺测帧数（含坏帧）：
    每 ``key_interval`` 帧强制写入一个可独立解码的 I 帧。
    """
    _validate_params(channels, key_interval)
    frame_stride = channels * 4
    if len(raw) == 0:
        raise CodecError("输入为空：没有可编码的采样帧")
    if len(raw) % frame_stride != 0:
        raise CodecError(
            f"长度不符：原始数据 {len(raw)} 字节不能被单帧 {frame_stride} 字节整除"
        )
    frame_count = len(raw) // frame_stride
    if frame_count > UINT32_MAX:
        raise CodecError("帧数超出 uint32 范围")

    out = bytearray()
    out += CONTAINER_MAGIC
    out += struct.pack("<BBHIII", FORMAT_VERSION, 0, channels, frame_count,
                       key_interval, 0)

    keyframes = pframes = deflated = 0
    prev: Optional[list[int]] = None

    for idx in range(frame_count):
        base = idx * frame_stride
        frame_words = struct.unpack_from(f"<{channels}i", raw, base)
        is_key = (idx % key_interval == 0)
        body = _encode_body(list(frame_words), prev, is_key)

        flags = FLAG_KEYFRAME if is_key else 0
        stored = body
        packed = zlib.compress(body, level=9)
        if len(packed) < len(body):
            stored = packed
            flags |= FLAG_DEFLATED
            deflated += 1

        if len(stored) > MAX_PAYLOAD_LEN:
            raise CodecError("帧正文超出 uint16 长度上限")
        crc = zlib.crc32(stored) & 0xFFFFFFFF

        out += FRAME_MAGIC
        out += struct.pack("<IBH", idx, flags, len(stored))
        out += stored
        out += struct.pack("<I", crc)

        if is_key:
            keyframes += 1
            prev = list(frame_words)
        else:
            pframes += 1
            prev = list(frame_words)

    stats = EncodeStats(
        frame_count=frame_count,
        channels=channels,
        key_interval=key_interval,
        keyframes=keyframes,
        pframes=pframes,
        deflated_frames=deflated,
        raw_bytes=len(raw),
        archive_bytes=len(out),
    )
    return bytes(out), stats


# ---------------------------------------------------------------------------
# 解码
# ---------------------------------------------------------------------------

@dataclass
class FrameError:
    kind: str
    reason: str
    offset: int
    frame_index: Optional[int] = None


@dataclass
class DecodeResult:
    channels: int
    declared_frames: int
    key_interval: int
    parsed_records: int = 0
    recovered: dict[int, list[int]] = field(default_factory=dict)
    missing_indices: list[int] = field(default_factory=list)
    frame_errors: list[FrameError] = field(default_factory=list)
    stream_error: Optional[FrameError] = None
    trailing_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.stream_error is None and not self.frame_errors

    @property
    def recovered_count(self) -> int:
        return len(self.recovered)

    @property
    def missing_count(self) -> int:
        return len(self.missing_indices)

    @property
    def max_consecutive_missing(self) -> int:
        longest = run = 0
        prev_idx: Optional[int] = None
        for i in self.missing_indices:
            if prev_idx is not None and i == prev_idx + 1:
                run += 1
            else:
                run = 1
            longest = max(longest, run)
            prev_idx = i
        return longest

    @property
    def limit_exceeded(self) -> bool:
        return self.max_consecutive_missing > self.key_interval


def _parse_global_header(data: bytes) -> tuple[int, int, int]:
    if len(data) < GLOBAL_HEADER_SIZE:
        raise CodecError(
            f"归档截断：全局头需要 {GLOBAL_HEADER_SIZE} 字节，实际仅 {len(data)} 字节"
        )
    if data[0:4] != CONTAINER_MAGIC:
        raise CodecError("坏魔数：容器头不是 b'VREC'")
    version, gflags, channels, frame_count, key_interval, reserved = \
        struct.unpack_from("<BBHIII", data, 4)
    if version != FORMAT_VERSION:
        raise CodecError(f"不支持的归档版本：{version}，当前支持 {FORMAT_VERSION}")
    if gflags != 0 or reserved != 0:
        raise CodecError("全局头保留字段非零，归档可能已损坏或来自更高版本")
    if channels == 0 or channels > MAX_CHANNELS:
        raise CodecError(f"全局头通道数非法：{channels}")
    if key_interval == 0 or key_interval > MAX_KEY_INTERVAL:
        raise CodecError(f"全局头关键帧间隔非法：{key_interval}")
    return channels, frame_count, key_interval


def _try_parse_record(data: bytes, off: int) -> Optional[tuple[int, int, int, bytes, int]]:
    """在 off 处尝试解析一条结构完整且 CRC 通过的帧记录。

    返回 (frame_index, flags, payload_len, stored_payload, next_offset)，
    无法构成可信记录时返回 None。
    """
    if off + FRAME_HEADER_SIZE > len(data):
        return None
    if data[off:off + 4] != FRAME_MAGIC:
        return None
    index, flags, payload_len = struct.unpack_from("<IBH", data, off + 4)
    end = off + FRAME_HEADER_SIZE + payload_len + CRC_SIZE
    if end > len(data):
        return None
    if flags & ~KNOWN_FRAME_FLAGS:
        return None
    payload = data[off + FRAME_HEADER_SIZE:off + FRAME_HEADER_SIZE + payload_len]
    (crc,) = struct.unpack_from("<I", data, off + FRAME_HEADER_SIZE + payload_len)
    if (zlib.crc32(payload) & 0xFFFFFFFF) != crc:
        return None
    return index, flags, payload_len, payload, end


def decode_archive(data: bytes) -> DecodeResult:
    """解码归档；任何单帧/局部损坏都不抛异常，只在结果中标注。"""
    channels, declared, key_interval = _parse_global_header(data)
    result = DecodeResult(
        channels=channels,
        declared_frames=declared,
        key_interval=key_interval,
    )

    off = GLOBAL_HEADER_SIZE
    expected_index = 0
    prev: Optional[list[int]] = None

    while off < len(data):
        # 帧魔数 / 帧头截断
        if off + FRAME_HEADER_SIZE > len(data):
            result.stream_error = FrameError(
                kind="truncated",
                reason=f"截断：偏移 {off} 处帧头不完整（需 {FRAME_HEADER_SIZE} 字节，"
                       f"剩余 {len(data) - off} 字节）",
                offset=off,
            )
            break

        if data[off:off + 4] != FRAME_MAGIC:
            result.frame_errors.append(FrameError(
                kind="bad_magic",
                reason=f"坏魔数：偏移 {off} 处不是帧魔数 b'VFRM'，尝试重新同步",
                offset=off,
            ))
            # 扫描下一个 CRC 可信的帧魔数重新同步
            scan = off + 1
            synced = False
            while True:
                nxt = data.find(FRAME_MAGIC, scan)
                if nxt < 0:
                    break
                candidate = _try_parse_record(data, nxt)
                if candidate is not None:
                    off = nxt
                    synced = True
                    break
                scan = nxt + 1
            if not synced:
                result.stream_error = FrameError(
                    kind="truncated",
                    reason=f"截断：偏移 {off} 起未找到可重新同步的完整帧",
                    offset=off,
                )
                break
            # 跳过的坏帧真值未知，参照链必须作废，避免交付依赖不完整的读数
            prev = None
            # 同步成功，落到正常记录处理流程

        record = _try_parse_record(data, off)
        if record is None:
            # 魔数正确但长度越界或 CRC 失败：区分原因
            if off + FRAME_HEADER_SIZE > len(data):
                result.stream_error = FrameError(
                    kind="truncated", reason="截断：帧头不完整", offset=off)
                break
            _idx, flags, payload_len = struct.unpack_from("<IBH", data, off + 4)
            end = off + FRAME_HEADER_SIZE + payload_len + CRC_SIZE
            if end > len(data):
                result.stream_error = FrameError(
                    kind="truncated",
                    reason=f"截断：帧号 {_idx} 声明正文 {payload_len} 字节，"
                           f"但归档在 {len(data)} 字节处结束（需要到 {end}）",
                    offset=off, frame_index=_idx,
                )
                break
            if flags & ~KNOWN_FRAME_FLAGS:
                result.frame_errors.append(FrameError(
                    kind="body_error",
                    reason=f"帧号 {_idx} 含未知标志位 0x{flags:02x}，按坏帧处理",
                    offset=off, frame_index=_idx,
                ))
            else:
                result.frame_errors.append(FrameError(
                    kind="crc_mismatch",
                    reason=f"帧号 {_idx} 正文 CRC32 校验失败，按坏帧处理",
                    offset=off, frame_index=_idx,
                ))
            off = end
            expected_index = _idx + 1
            prev = None
            continue

        index, flags, payload_len, stored, next_off = record
        result.parsed_records += 1

        if index != expected_index:
            result.frame_errors.append(FrameError(
                kind="index_mismatch",
                reason=f"帧号不符：期望 {expected_index}，实际 {index}",
                offset=off, frame_index=index,
            ))
            # 出现帧号缺口/跳号，参照链不可信，须等下一个 I 帧重新锚定
            prev = None
        if not (0 <= index < declared):
            result.frame_errors.append(FrameError(
                kind="index_mismatch",
                reason=f"帧号 {index} 超出声明范围 0..{declared - 1}",
                offset=off, frame_index=index,
            ))
            off = next_off
            expected_index = index + 1
            continue

        is_key = bool(flags & FLAG_KEYFRAME)
        try:
            payload = (zlib.decompress(stored) if flags & FLAG_DEFLATED else stored)
            values = _decode_body(payload, channels, is_key, prev)
        except CodecError as exc:
            result.frame_errors.append(FrameError(
                kind="body_error", reason=str(exc), offset=off, frame_index=index,
            ))
            prev = None
        except zlib.error as exc:
            result.frame_errors.append(FrameError(
                kind="body_error", reason=f"zlib 解压失败：{exc}",
                offset=off, frame_index=index,
            ))
            prev = None
        else:
            result.recovered[index] = values
            prev = values

        off = next_off
        expected_index = index + 1

    if off > len(data):
        off = len(data)
    if off < len(data):
        result.trailing_bytes = len(data) - off
        result.frame_errors.append(FrameError(
            kind="trailing_bytes",
            reason=(
                "长度不符：流在截断错误处终止，"
                if result.stream_error is not None
                else "长度不符：最后一帧之后尚有 "
            ) + f"{result.trailing_bytes} 个未消费字节",
            offset=off,
        ))

    present = set(result.recovered)
    result.missing_indices = [i for i in range(declared) if i not in present]

    if result.parsed_records != declared and result.stream_error is None:
        result.stream_error = FrameError(
            kind="length_mismatch",
            reason=f"长度不符：全局头声明 {declared} 帧，实际解析到 "
                   f"{result.parsed_records} 条帧记录",
            offset=off,
        )
    return result


def recovered_to_raw(result: DecodeResult) -> bytes:
    """把恢复出的帧按帧号升序拼回定宽 int32-LE 字节流（仅含完好帧）。"""
    out = bytearray()
    for idx in sorted(result.recovered):
        out += struct.pack(f"<{result.channels}i", *result.recovered[idx])
    return bytes(out)
