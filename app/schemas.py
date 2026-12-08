"""API 请求/响应模型。"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field


class FrameErrorModel(BaseModel):
    kind: str = Field(description="错误类别：bad_magic/crc_mismatch/truncated/length_mismatch/body_error/trailing_bytes/index_mismatch")
    reason: str = Field(description="可读原因说明")
    offset: int = Field(description="在归档中的字节偏移")
    frame_index: Optional[int] = Field(default=None, description="关联帧号（若可确定）")


class EncodeResponse(BaseModel):
    archive_base64: str = Field(description="可重新提交 /v1/decode 的归档（base64）")
    raw_bytes: int = Field(description="原始定宽数据字节数")
    archive_bytes: int = Field(description="归档字节数")
    saved_bytes: int = Field(description="节省的字节数（raw-archive，可能为负）")
    ratio: float = Field(description="archive_bytes / raw_bytes")
    channels: int
    frame_count: int
    key_interval: int = Field(description="连续缺测帧数上限（含坏帧），同时也是 I 帧间隔")
    keyframes: int
    pframes: int
    deflated_frames: int = Field(description="正文经 zlib 压缩的帧数")


class DecodeResponse(BaseModel):
    status: str = Field(description="complete=完好逐帧还原；partial=存在缺测但服务正常；invalid=归档级错误")
    channels: int
    declared_frames: int
    key_interval: int
    parsed_records: int
    recovered_frames: int
    missing_frames: int
    recovered_frame_indices: list[int]
    missing_frame_indices: list[int]
    max_consecutive_missing: int
    limit_exceeded: bool
    recovered_base64: str = Field(description="完好帧按帧号升序拼回的定宽 int32-LE 字节流（base64，仅含校验通过且依赖完整的读数）")
    frame_errors: list[FrameErrorModel]
    stream_error: Optional[FrameErrorModel] = None
    trailing_bytes: int = 0
