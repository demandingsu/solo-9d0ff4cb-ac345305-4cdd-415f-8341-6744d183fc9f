#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成测试用 APNG 样本：完好、坏帧（各种恢复情形）、截断、魔数错误等。"""

import binascii
import os
import struct
import zlib

SIG = b"\x89PNG\r\n\x1a\n"


def chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data
            + struct.pack(">I", binascii.crc32(typ + data) & 0xFFFFFFFF))


def solid_frame_data(w, h, rgba):
    row = bytes(rgba) * w
    return zlib.compress(b"".join(b"\x00" + row for _ in range(h)))


def make_apng(cw, ch, frames, num_plays=0):
    """frames: [(x, y, w, h, rgba, delay_num, delay_den, dispose, blend)]"""
    parts = [SIG]
    parts.append(chunk(b"IHDR", struct.pack(">IIBBBBB", cw, ch, 8, 6, 0, 0, 0)))
    parts.append(chunk(b"acTL", struct.pack(">II", len(frames), num_plays)))
    seq = 0
    for i, (x, y, w, h, rgba, dn, dd, dop, bop) in enumerate(frames):
        parts.append(chunk(b"fcTL", struct.pack(">IIIIIHHBB",
                                                seq, w, h, x, y, dn, dd, dop, bop)))
        seq += 1
        data = solid_frame_data(w, h, rgba)
        if i == 0:
            parts.append(chunk(b"IDAT", data))
        else:
            parts.append(chunk(b"fdAT", struct.pack(">I", seq) + data))
            seq += 1
    parts.append(chunk(b"IEND", b""))
    return b"".join(parts)


def corrupt_frame(buf, frame_index):
    """破坏第 frame_index（1 起）帧的图像数据（CRC 随之失败，控制信息不动）。"""
    # 找到第 frame_index 个 fcTL 之后的第一个 IDAT/fdAT 数据字节并翻转
    pos = 8
    fctl_seen = 0
    while pos + 8 <= len(buf):
        (length,) = struct.unpack(">I", buf[pos:pos + 4])
        typ = buf[pos + 4:pos + 8]
        if typ == b"fcTL":
            fctl_seen += 1
        elif typ in (b"IDAT", b"fdAT") and fctl_seen == frame_index:
            # 翻转数据区中间一个字节（fdAT 跳过 4 字节序号，落在压缩流里）
            off = pos + 8 + (4 if typ == b"fdAT" else 0) + 2
            buf = bytearray(buf)
            buf[off] ^= 0xFF
            return bytes(buf)
        pos += 12 + length
    raise ValueError("frame not found")


def corrupt_fctl_crc(buf, frame_index):
    """让第 frame_index 个 fcTL 的 CRC 失效（控制信息损坏）。"""
    pos = 8
    seen = 0
    while pos + 8 <= len(buf):
        (length,) = struct.unpack(">I", buf[pos:pos + 4])
        typ = buf[pos + 4:pos + 8]
        if typ == b"fcTL":
            seen += 1
            if seen == frame_index:
                buf = bytearray(buf)
                buf[pos + 8 + length] ^= 0xFF   # CRC 首字节
                return bytes(buf)
        pos += 12 + length
    raise ValueError("fcTL not found")


RED = (200, 30, 30, 255)
GREEN = (30, 200, 30, 255)
BLUE = (30, 30, 200, 255)
YELLOW = (230, 210, 40, 255)
CW, CH = 64, 48
A = (10, 10, 20, 20)   # 区域 A
B = (30, 20, 20, 20)   # 区域 B


def build_samples(outdir):
    os.makedirs(outdir, exist_ok=True)
    samples = {}

    # 1. 完好：4 帧，部分区域帧 + 整幅帧，不同停留时长
    samples["valid.apng"] = make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2,  0, 0),   # 500ms 整幅
        (*A, GREEN,            1, 4,  0, 0),   # 250ms 区域 A
        (*B, BLUE,             1, 10, 0, 0),   # 100ms 区域 B
        (0, 0, CW, CH, YELLOW, 2, 50, 0, 0),   # 40ms 整幅
    ])

    # 2. 第 2 帧坏，dispose=清背景 → 第 3 帧起画布恢复
    samples["bad_dispose_bg.apng"] = corrupt_frame(make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2, 0, 0),
        (*A, GREEN,            1, 4, 1, 0),    # 坏帧，显示后清背景
        (*B, BLUE,             1, 10, 0, 0),
        (0, 0, CW, CH, YELLOW, 2, 50, 0, 0),
    ]), 2)

    # 3. 第 2 帧坏，dispose=保留，后续无整幅覆盖 → 第 3、4 帧画面仍被污染
    samples["bad_taint_lingers.apng"] = corrupt_frame(make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2, 0, 0),
        (*A, GREEN,            1, 4, 0, 0),    # 坏帧，污染残留
        (*B, BLUE,             1, 10, 0, 0),
        (36, 4, 20, 20, YELLOW, 2, 50, 0, 0),  # 与 A 不重叠，无法清除污染
    ]), 2)

    # 4. 第 2 帧坏，dispose=保留，但第 3 帧整幅好帧覆盖 → 第 3 帧起恢复
    samples["bad_recover_cover.apng"] = corrupt_frame(make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2, 0, 0),
        (*A, GREEN,            1, 4, 0, 0),    # 坏帧
        (0, 0, CW, CH, BLUE,   1, 10, 0, 0),   # 整幅好帧，覆盖污染
        (*B, YELLOW,           2, 50, 0, 0),
    ]), 2)

    # 5. 第 2 帧坏，dispose=恢复上一帧 → 第 3 帧起画布恢复
    samples["bad_dispose_prev.apng"] = corrupt_frame(make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2, 0, 0),
        (*A, GREEN,            1, 4, 2, 0),    # 坏帧，显示后恢复上一帧
        (*B, BLUE,             1, 10, 0, 0),
        (0, 0, CW, CH, YELLOW, 2, 50, 0, 0),
    ]), 2)

    # 6. fcTL 控制信息损坏
    samples["bad_fctl.apng"] = corrupt_fctl_crc(make_apng(CW, CH, [
        (0, 0, CW, CH, RED,    1, 2, 0, 0),
        (*A, GREEN,            1, 4, 0, 0),
    ]), 2)

    # 7. 截断：尾部不足一个块头
    v = samples["valid.apng"]
    samples["truncated_tail.apng"] = v[:-5]
    # 8. 截断：某块声明长度越界（从中部切断）
    samples["truncated_mid.apng"] = v[:len(v) // 2]
    # 9. 魔数错误
    samples["not_png.bin"] = b"GIF89a" + b"\x00" * 64
    # 10. 普通 PNG（无 acTL）
    samples["plain.png"] = (SIG
                            + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 0))
                            + chunk(b"IDAT", solid_frame_data(8, 8, RED))
                            + chunk(b"IEND", b""))
    # 11. 非 RGBA（颜色类型 2）
    samples["rgb.png"] = (SIG
                          + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
                          + chunk(b"IEND", b""))
    # 12. 隔行扫描
    samples["interlaced.png"] = (SIG
                                 + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 6, 0, 0, 1))
                                 + chunk(b"IEND", b""))

    for name, data in samples.items():
        with open(os.path.join(outdir, name), "wb") as f:
            f.write(data)
    return samples


if __name__ == "__main__":
    outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
    build_samples(outdir)
    print("样本已生成到", outdir)
