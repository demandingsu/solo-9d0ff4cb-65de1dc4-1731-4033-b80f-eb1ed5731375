"""API 层自测（TestClient，无需外部网络）。"""

from __future__ import annotations

import base64
import os

from fastapi.testclient import TestClient

from app.codec import GLOBAL_HEADER_SIZE, decode_archive, recovered_to_raw
from app.main import app

client = TestClient(app)


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_encode_decode_roundtrip(sample_dir):
    raw = open(os.path.join(sample_dir, "waveform_16ch_1000f.raw"), "rb").read()
    r = client.post(
        "/v1/encode",
        files={"raw": ("w.raw", raw, "application/octet-stream")},
        data={"channels": "16", "max_missing_frames": "16"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["archive_bytes"] < body["raw_bytes"]
    assert body["frame_count"] == 1000
    assert body["key_interval"] == 16
    archive = base64.b64decode(body["archive_base64"])

    r2 = client.post(
        "/v1/decode",
        files={"archive": ("w.vrec", archive, "application/octet-stream")},
    )
    assert r2.status_code == 200
    dec = r2.json()
    assert dec["status"] == "complete"
    assert dec["missing_frame_indices"] == []
    assert base64.b64decode(dec["recovered_base64"]) == raw


def test_encode_binary_mode(sample_dir):
    raw = open(os.path.join(sample_dir, "waveform_16ch_1000f.raw"), "rb").read()
    r = client.post(
        "/v1/encode",
        files={"raw": ("w.raw", raw, "application/octet-stream")},
        data={"channels": "16", "max_missing_frames": "16", "response_format": "binary"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert int(r.headers["X-Archive-Bytes"]) == len(r.content)
    # 二进制归档可直接重新提交解码
    r2 = client.post(
        "/v1/decode",
        files={"archive": ("w.vrec", r.content, "application/octet-stream")},
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "complete"


def test_decode_damaged_samples(sample_dir):
    # 坏帧后的 P 帧因依赖链断开一并缺测，下一个 I 帧（每 16 帧）独立恢复
    expected = {
        "damaged_crc.vrec": set(range(100, 112)),        # 坏帧 100，I 帧 112 恢复
        "damaged_bad_magic.vrec": set(range(200, 208)),  # 坏帧 200，I 帧 208 恢复
    }
    for name, missing in expected.items():
        blob = open(os.path.join(sample_dir, name), "rb").read()
        r = client.post(
            "/v1/decode",
            files={"archive": (name, blob, "application/octet-stream")},
        )
        assert r.status_code == 200, name
        dec = r.json()
        assert dec["status"] == "partial"
        assert set(dec["missing_frame_indices"]) == missing
        assert dec["max_consecutive_missing"] <= 16
        assert dec["limit_exceeded"] is False
        assert dec["recovered_frames"] == 1000 - len(missing)
        assert dec["frame_errors"]
        # 完好帧读数仍可逐帧还原
        result = decode_archive(blob)
        assert base64.b64decode(dec["recovered_base64"]) == recovered_to_raw(result)

    trunc = open(os.path.join(sample_dir, "damaged_truncated.vrec"), "rb").read()
    r = client.post(
        "/v1/decode",
        files={"archive": ("t.vrec", trunc, "application/octet-stream")},
    )
    assert r.status_code == 200
    dec = r.json()
    assert dec["stream_error"]["kind"] == "truncated"
    assert dec["recovered_frames"] > 0


def test_bad_container_magic_returns_400_and_service_lives(sample_dir):
    good = open(os.path.join(sample_dir, "waveform_16ch_1000f.vrec"), "rb").read()
    bad = b"XXXX" + good[4:]
    r = client.post(
        "/v1/decode",
        files={"archive": ("bad.vrec", bad, "application/octet-stream")},
    )
    assert r.status_code == 400
    assert "坏魔数" in r.json()["detail"]
    # 服务继续可用
    assert client.get("/health").status_code == 200

    r = client.post(
        "/v1/decode",
        files={"archive": ("short.vrec", good[:GLOBAL_HEADER_SIZE - 1],
                           "application/octet-stream")},
    )
    assert r.status_code == 400
    assert "截断" in r.json()["detail"]


def test_encode_validation_errors(sample_dir):
    raw = open(os.path.join(sample_dir, "waveform_16ch_1000f.raw"), "rb").read()
    # 破坏整除关系
    r = client.post(
        "/v1/encode",
        files={"raw": ("w.raw", raw[:-1], "application/octet-stream")},
        data={"channels": "16", "max_missing_frames": "16"},
    )
    assert r.status_code == 400
    assert "长度不符" in r.json()["detail"]
    assert client.get("/health").status_code == 200


def test_docs_available():
    r = client.get("/docs")
    assert r.status_code == 200
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    assert "/v1/encode" in paths and "/v1/decode" in paths
