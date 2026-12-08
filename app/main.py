"""FastAPI 应用：无损二进制差分录波编解码服务。"""

from __future__ import annotations

import base64

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response

from .codec import (
    CodecError,
    decode_archive,
    encode_archive,
    recovered_to_raw,
)
from .schemas import DecodeResponse, EncodeResponse, FrameErrorModel

app = FastAPI(
    title="振动录波无损差分编解码服务",
    version="1.0.0",
    description=(
        "输入等间隔多通道有符号 32 位整数采样帧（小端、定宽），输出可再提交解码的"
        "差分压缩归档。帧正文带 CRC32，周期性 I 帧保证单帧损坏后的连续缺测（含坏帧）"
        "不超过设定上限，遇到下一个完好 I 帧即恢复交付。"
    ),
)

MAX_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MiB 保护阈值


@app.get("/health", tags=["运维"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/v1/encode",
    tags=["编解码"],
    response_model=EncodeResponse,
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def encode(
    raw: UploadFile = File(..., description="定宽 int32-LE 原始采样帧（通道*4 字节/帧）"),
    channels: int = Form(..., ge=1, le=64, description="通道数（1..64）"),
    max_missing_frames: int = Form(
        16, ge=1, le=4096,
        description="单帧正文校验失败所致连续缺测帧数上限（含坏帧），同时作为 I 帧间隔",
    ),
    response_format: str = Form(
        "json", pattern="^(json|binary)$",
        description="json=base64 封装便于 /docs 试跑；binary=直接返回归档字节",
    ),
):
    data = await raw.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"上传超过 {MAX_UPLOAD_BYTES} 字节上限")
    try:
        archive, stats = encode_archive(data, channels, max_missing_frames)
    except CodecError as exc:
        # 参数/数据级错误：明确 400，服务继续可用
        raise HTTPException(400, f"编码失败：{exc}") from exc

    if response_format == "binary":
        return Response(
            content=archive,
            media_type="application/octet-stream",
            headers={
                "X-Archive-Bytes": str(stats.archive_bytes),
                "X-Raw-Bytes": str(stats.raw_bytes),
                "X-Frame-Count": str(stats.frame_count),
                "X-Channels": str(stats.channels),
                "X-Key-Interval": str(stats.key_interval),
                "Content-Disposition": 'attachment; filename="waveform.vrec"',
            },
        )

    return EncodeResponse(
        archive_base64=base64.b64encode(archive).decode("ascii"),
        raw_bytes=stats.raw_bytes,
        archive_bytes=stats.archive_bytes,
        saved_bytes=stats.raw_bytes - stats.archive_bytes,
        ratio=stats.archive_bytes / stats.raw_bytes,
        channels=stats.channels,
        frame_count=stats.frame_count,
        key_interval=stats.key_interval,
        keyframes=stats.keyframes,
        pframes=stats.pframes,
        deflated_frames=stats.deflated_frames,
    )


def _frame_error_model(err) -> FrameErrorModel:
    return FrameErrorModel(kind=err.kind, reason=err.reason, offset=err.offset,
                           frame_index=err.frame_index)


@app.post("/v1/decode", tags=["编解码"], response_model=DecodeResponse)
async def decode(
    archive: UploadFile = File(..., description="/v1/encode 产出的 .vrec 归档（允许局部受损）"),
):
    data = await archive.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, f"上传超过 {MAX_UPLOAD_BYTES} 字节上限")
    try:
        result = decode_archive(data)
    except CodecError as exc:
        # 归档级不可解析：报明原因，HTTP 400，服务进程不受影响
        raise HTTPException(400, f"归档无效：{exc}") from exc

    raw_recovered = recovered_to_raw(result)
    status = "complete" if result.ok else ("partial" if result.recovered else "invalid")

    return DecodeResponse(
        status=status,
        channels=result.channels,
        declared_frames=result.declared_frames,
        key_interval=result.key_interval,
        parsed_records=result.parsed_records,
        recovered_frames=result.recovered_count,
        missing_frames=result.missing_count,
        recovered_frame_indices=sorted(result.recovered),
        missing_frame_indices=result.missing_indices,
        max_consecutive_missing=result.max_consecutive_missing,
        limit_exceeded=result.limit_exceeded,
        recovered_base64=base64.b64encode(raw_recovered).decode("ascii"),
        frame_errors=[_frame_error_model(e) for e in result.frame_errors],
        stream_error=_frame_error_model(result.stream_error) if result.stream_error else None,
        trailing_bytes=result.trailing_bytes,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request, exc):  # pragma: no cover - 兜底
    return JSONResponse(status_code=500, content={"detail": f"内部错误：{exc}"})
