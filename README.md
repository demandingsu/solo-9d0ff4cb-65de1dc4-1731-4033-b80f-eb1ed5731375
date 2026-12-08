# 振动录波无损二进制差分编解码服务

基于 FastAPI 的无损录波压缩/恢复服务。输入等间隔多通道有符号 32 位
整数采样帧（小端、定宽），输出带帧级 CRC32 的差分压缩归档；归档可
重新提交解码，局部损坏时只交付校验通过且依赖完整的原读数，并标明
缺测帧号，遇到后续可独立解码的完整帧自动恢复。

## 1. 编码设计（为什么省空间且可恢复）

- **差分 + zigzag + LEB128**：缓变录波帧间差值小，P 帧只存与上一帧
  同通道的差值；zigzag 把有符号数映射为无符号数，LEB128 小值仅占
  1~2 字节，相比每通道固定 4 字节显著缩小。差值按 33 位有符号域编码
  （两 int32 之差落在 ±2³²，LEB128 最多 5 字节），因此 INT32_MIN↔MAX
  的极端帧间跳变也能无损表达。
- **周期 I 帧（关键帧）**：每 `max_missing_frames` 帧写入一个存放
  绝对值、可独立解码的 I 帧。因此任一单帧正文校验失败时，包含坏帧
  在内的连续缺测帧数不超过该上限，下一个完好 I 帧无需任何前文即可
  重新锚定并继续恢复。
- **帧级 CRC32 + 帧魔数**：每帧正文独立校验，损坏被限制在局部；
  坏魔数时扫描后续可信记录重新同步，不会因为一处损坏丢掉整段数据。
- **可选 zlib**：单帧正文若 zlib-9 后更小则压缩（标志位标记），
  解压前先过 CRC。
- 全程可逆，无量化、无丢字，完好归档逐字节还原。

### 容器格式（小端）

全局头 20 字节：`b"VREC"` + 版本(1B) + 保留(1B) + 通道数(u16) +
声明帧数(u32) + I 帧间隔(u32) + 保留(u32)。

其后每帧：`b"VFRM"` + 帧号(u32) + 标志(1B：bit0=I 帧，bit1=zlib) +
正文长度(u16) + 正文 + 正文 CRC32(u32)。

## 2. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 存活检查 |
| POST | `/v1/encode` | multipart：`raw` 原始定宽字节、`channels`、`max_missing_frames`（默认 16）、`response_format`（json/binary） |
| POST | `/v1/decode` | multipart：`archive` 归档（允许局部受损） |

`/v1/encode` 的 JSON 响应返回 base64 归档及 `raw_bytes`、
`archive_bytes`、`saved_bytes`、`ratio` 等字节统计；`binary` 模式
直接返回 `application/octet-stream`，统计在 `X-*` 响应头。

`/v1/decode` 只在 `recovered_base64` 中交付校验通过且依赖完整的
帧（按帧号升序拼回定宽 int32-LE），并给出：

- `recovered_frame_indices` / `missing_frame_indices`：完好与缺测帧号
- `max_consecutive_missing` / `limit_exceeded`：最大连续缺测及是否超上限
- `frame_errors`：逐帧错误（`crc_mismatch`、`bad_magic`、`body_error`、
  `index_mismatch`、`trailing_bytes` 等，均带字节偏移和原因）
- `stream_error`：截断、帧数长度不符等流级原因
- `status`：`complete` / `partial` / `invalid`

坏容器魔数、全局头截断等归档级错误返回 HTTP 400 并报明原因，
服务进程不受影响，后续请求继续可用。

## 3. Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs ，在 /v1/encode、/v1/decode 上
# 选择 samples/ 下的文件直接试跑
```

镜像内含 `samples/` 样例与健康检查。

## 4. 样例（`samples/`，由 `scripts/make_samples.py` 生成）

| 文件 | 说明 |
|---|---|
| `waveform_16ch_1000f.raw` | 16 通道 × 1000 帧缓变录波，定宽 64000 B |
| `waveform_16ch_1000f.vrec` | 正常归档，45830 B（压缩比 0.716，小于原始定宽数据） |
| `damaged_crc.vrec` | 第 100 帧正文翻转 → CRC32 失败 |
| `damaged_bad_magic.vrec` | 第 200 帧魔数改写 → 坏魔数并重新同步 |
| `damaged_truncated.vrec` | 尾部帧记录截断 |

重新生成：

```bash
python -I scripts/make_samples.py samples
```

## 5. 本地自测

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q
```

## 6. 验证结果（2026-12-08）

- `pytest`：**27 passed**，覆盖逐帧无损还原、全量程随机值（含 INT32_MIN↔MAX
  帧间跳变的 33 位差值域）、16 通道 1000 帧压缩比、CRC/坏魔数/截断/
  长度不符/尾部多余字节、依赖链断开不交付、I 帧独立恢复、连续缺测
  上限边界（恰为 16）与超上限报警、极端 int32、API 全链路与服务存活。
- 真实 uvicorn + curl 端到端：编码 64000 B → 45830 B（省 18170 B，
  压缩比 0.716）；完好归档解码与原始字节逐字节一致；三类受损样例
  分别恢复 988/992/997 帧且正确标注缺测帧号与原因，最大连续缺测
  均 ≤ 16；坏容器魔数、短头返回 400 后 `/health` 仍正常；`/docs` 可访问。

## 7. 余项与边界

- 当前沙箱无 Docker 守护进程，`docker-compose.yml` 仅做结构校验，
  未在本机实际构建镜像；镜像基于 `python:3.12-slim`，依赖已锁版本。
- 上传体上限 64 MiB（`app/main.py` 可调）；单帧正文上限 65535 B
  （u16 长度字段），通道数 1..64，帧数受 u32 约束。
- 未引入 numpy 等重依赖，纯标准库 + FastAPI 栈，单线程即可运行；
  大流量场景可在 compose 中增加多副本/负载均衡。
