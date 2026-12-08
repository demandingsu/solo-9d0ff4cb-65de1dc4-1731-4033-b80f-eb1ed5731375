#!/usr/bin/env python3
"""生成 16 通道、1000 帧缓变录波样例及其局部受损归档。

输出（默认仓库 samples/ 目录，路径由参数传入）：

  waveform_16ch_1000f.raw       原始定宽 int32-LE 数据
  waveform_16ch_1000f.vrec      正常归档（max_missing_frames=16）
  damaged_crc.vrec              局部正文翻转 -> CRC 失败的坏帧
  damaged_bad_magic.vrec        帧魔数被改 -> 坏魔数，可重新同步
  damaged_truncated.vrec        尾部截断

在 -I 模式下运行也能导入仓库内的 app 包：脚本显式把仓库根加入 sys.path。
"""

from __future__ import annotations

import argparse
import math
import os
import struct
import sys

# 让 `python -I scripts/make_samples.py <out_dir>` 也能找到仓库根的 app 包
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from app.codec import (  # noqa: E402
    FRAME_HEADER_SIZE,
    GLOBAL_HEADER_SIZE,
    encode_archive,
)

CHANNELS = 16
FRAMES = 1000
KEY_INTERVAL = 16


def build_raw() -> bytes:
    rows = bytearray()
    for n in range(FRAMES):
        for ch in range(CHANNELS):
            # 缓变：低频正弦 + 缓慢漂移 + 极小幅噪声，帧间差值很小
            base = 1000 * ch
            wave = int(2000 * math.sin(2 * math.pi * (0.01 + ch * 0.004) * n))
            drift = (n // 13) - 38
            noise = ((n * 1103515245 + ch * 12345) & 0x7) - 3
            value = base + wave + drift + noise
            rows += struct.pack("<i", value)
    return bytes(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out_dir", help="样例输出目录（不存在则创建）")
    args = parser.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)

    raw = build_raw()
    archive, stats = encode_archive(raw, CHANNELS, KEY_INTERVAL)
    assert len(archive) < len(raw), "样例压缩后未变小，检查编码器"

    paths = {
        "raw": os.path.join(args.out_dir, "waveform_16ch_1000f.raw"),
        "good": os.path.join(args.out_dir, "waveform_16ch_1000f.vrec"),
        "crc": os.path.join(args.out_dir, "damaged_crc.vrec"),
        "magic": os.path.join(args.out_dir, "damaged_bad_magic.vrec"),
        "trunc": os.path.join(args.out_dir, "damaged_truncated.vrec"),
    }

    with open(paths["raw"], "wb") as f:
        f.write(raw)
    with open(paths["good"], "wb") as f:
        f.write(archive)

    # 1) 正文翻转：定位第 100 帧（P 帧）记录，翻转其正文中 4 个字节，
    #    头部长度字段保持不变 -> 记录可定位但 CRC32 失败。
    crc_blob = bytearray(archive)
    target_frame = 100
    off = GLOBAL_HEADER_SIZE
    found = None
    while off < len(crc_blob):
        idx, _flags, plen = struct.unpack_from("<IBH", crc_blob, off + 4)
        if idx == target_frame:
            found = off
            payload_off = off + FRAME_HEADER_SIZE
            for k in range(4):
                crc_blob[payload_off + k] ^= 0xFF
            break
        off = off + FRAME_HEADER_SIZE + plen + 4
    assert found is not None
    with open(paths["crc"], "wb") as f:
        f.write(crc_blob)

    # 2) 坏魔数：改写第 200 帧的帧魔数，解码端应报错并扫描重新同步。
    magic_blob = bytearray(archive)
    target_frame = 200
    off = GLOBAL_HEADER_SIZE
    found = None
    while off < len(magic_blob):
        idx, _flags, plen = struct.unpack_from("<IBH", magic_blob, off + 4)
        if idx == target_frame:
            found = off
            magic_blob[off:off + 4] = b"XXXX"
            break
        off = off + FRAME_HEADER_SIZE + plen + 4
    assert found is not None
    with open(paths["magic"], "wb") as f:
        f.write(magic_blob)

    # 3) 截断：从倒数第 3 个帧记录中间切断。
    #    先记录所有记录边界。
    boundaries = []
    off = GLOBAL_HEADER_SIZE
    while off < len(archive):
        _idx, _flags, plen = struct.unpack_from("<IBH", archive, off + 4)
        boundaries.append(off)
        off = off + FRAME_HEADER_SIZE + plen + 4
    cut = boundaries[-3] + FRAME_HEADER_SIZE + 2
    with open(paths["trunc"], "wb") as f:
        f.write(archive[:cut])

    print("样例生成完成：")
    for label, path in paths.items():
        print(f"  {label:6s} {os.path.getsize(path):7d} B  {path}")
    print(
        f"统计：{stats.frame_count} 帧 x {stats.channels} 通道，"
        f"I 帧 {stats.keyframes}，P 帧 {stats.pframes}，"
        f"zlib 帧 {stats.deflated_frames}，"
        f"压缩比 {stats.archive_bytes / stats.raw_bytes:.3f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
