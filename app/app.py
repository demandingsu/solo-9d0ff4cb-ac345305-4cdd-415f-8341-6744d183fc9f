#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""站牌 APNG 裁剪工具后端。

接收非隔行、8 位 RGBA 的 APNG（默认图即首帧，各帧直接替换所覆盖像素）：

* 魔数错误、块长越界、文件截断、控制信息（IHDR/acTL/fcTL）损坏时，
  返回具体原因，前端可换文件继续裁剪；
* 帧数据（IDAT/fdAT）CRC 校验失败但控制信息完好时，标记坏帧，
  并跟踪画布污染范围：坏帧结束后若画布恢复完好，后续完好选段仍可导出；
* 选段包含坏帧、或画面仍受坏帧影响时，标出坏帧号并拒绝导出；
* 导出结果为可独立播放的 APNG：每帧整幅画面、保留各帧停留时长、
  默认图即选段首帧。

仅使用 Python 标准库。
"""

import binascii
import json
import os
import struct
import tempfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_UPLOAD = 256 * 1024 * 1024
STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

DISPOSE_NAMES = {0: "保留", 1: "清为背景", 2: "恢复上一帧"}
BLEND_NAMES = {0: "直接替换", 1: "Alpha 混合"}


class PngError(Exception):
    """文件级错误：魔数错误、块长越界、截断、控制信息损坏等。"""


# ---------------------------------------------------------------- 基础工具

def chunk_crc(typ, data):
    return binascii.crc32(typ + data) & 0xFFFFFFFF


def make_chunk(typ, data):
    return struct.pack(">I", len(data)) + typ + data + struct.pack(">I", chunk_crc(typ, data))


def _swar_byte_add(a, b, m7, m8):
    """两个等长字节串（按大端读作整数）逐字节相加 mod 256。

    利用 (x+y) mod 256 = ((x&0x7F)+(y&0x7F)) ^ ((x^y)&0x80)：
    低 7 位相加不会跨字节进位，第 8 位用异或补上。
    """
    return ((a & m7) + (b & m7)) ^ ((a ^ b) & m8)


def _sub_row(seg, stride, m7, m8):
    """还原 Sub 滤波行（bpp=4）：recon[i] = filt[i] + recon[i-4]。

    按 4 字节车道做前缀和，用 Hillis-Steele 倍增：
    每轮把当前结果右移 2^k*32 位再逐字节加，O(log n) 次大整数运算。
    """
    r = int.from_bytes(seg, "big")
    shift = 32
    bits = stride * 8
    while shift < bits:
        r = _swar_byte_add(r, r >> shift, m7, m8)
        shift <<= 1
    return bytearray(r.to_bytes(stride, "big"))


def _avg_row(seg, prev, stride):
    line = bytearray(seg)
    for i in range(4):                      # 前 4 字节无左邻，按 0 计
        line[i] = (line[i] + (prev[i] >> 1)) & 0xFF
    for i in range(4, stride):
        line[i] = (line[i] + ((line[i - 4] + prev[i]) >> 1)) & 0xFF
    return line


def _paeth_row(seg, prev, stride):
    line = bytearray(seg)
    for i in range(4):                      # paeth(0, b, 0) = b
        line[i] = (line[i] + prev[i]) & 0xFF
    for i in range(4, stride):
        a = line[i - 4]
        b = prev[i]
        c = prev[i - 4]
        p = a + b - c
        pa = p - a
        if pa < 0:
            pa = -pa
        pb = p - b
        if pb < 0:
            pb = -pb
        pc = p - c
        if pc < 0:
            pc = -pc
        if pa <= pb and pa <= pc:
            line[i] = (line[i] + a) & 0xFF
        elif pb <= pc:
            line[i] = (line[i] + b) & 0xFF
        else:
            line[i] = (line[i] + c) & 0xFF
    return line


def unfilter(raw, w, h):
    """还原 PNG 扫描线（bpp=4）。成功返回 bytearray，失败返回 None。"""
    stride = w * 4
    if len(raw) != h * (1 + stride):
        return None
    out = bytearray(h * stride)
    prev = bytearray(stride)
    m7 = int.from_bytes(b"\x7f" * stride, "big")
    m8 = int.from_bytes(b"\x80" * stride, "big")
    p = 0
    for y in range(h):
        f = raw[p]
        p += 1
        seg = raw[p:p + stride]
        p += stride
        if f == 0:
            line = bytearray(seg)
        elif f == 1:
            line = _sub_row(seg, stride, m7, m8)
        elif f == 2:
            a = int.from_bytes(seg, "big")
            b = int.from_bytes(prev, "big")
            line = bytearray(_swar_byte_add(a, b, m7, m8).to_bytes(stride, "big"))
        elif f == 3:
            line = _avg_row(seg, prev, stride)
        elif f == 4:
            line = _paeth_row(seg, prev, stride)
        else:
            return None
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return out


# ---------------------------------------------------------------- 解析

def parse_apng(buf):
    """解析 APNG。

    返回 (ihdr, actl, frames, default_bad)：
      ihdr  = (宽, 高)
      actl  = (声明帧数, 播放次数)
      frames = [ {index,x,y,w,h,delay_num,delay_den,dispose_op,blend_op,
                  segments,is_default}, ... ]   segments = [(crc_ok, data)]
      default_bad = 独立默认图（不属于动画）数据是否校验失败
    文件级问题抛 PngError。
    """
    if len(buf) < 8:
        raise PngError("文件截断：不足 8 字节，连 PNG 文件签名都不完整")
    if buf[:8] != PNG_SIG:
        raise PngError("魔数错误：文件头不是 PNG 签名（89 50 4E 47 0D 0A 1A 0A），"
                       "这不是一个 PNG/APNG 文件")
    pos = 8
    ihdr = None
    actl = None
    frames = []
    pending = None          # 已读到 fcTL、等待图像数据的帧
    default_segments = []   # 不属于动画的默认图 IDAT
    idat_seen = False

    def finalize_pending():
        nonlocal pending
        if pending is not None:
            if not pending["segments"]:
                raise PngError("控制信息异常：第 %d 帧（fcTL）后缺少图像数据"
                               % pending["index"])
            frames.append(pending)
            pending = None

    while True:
        if pos + 8 > len(buf):
            raise PngError("文件截断：偏移 %d 处缺少完整块头"
                           "（文件可能未传完，缺少 IEND 结束块）" % pos)
        (length,) = struct.unpack(">I", buf[pos:pos + 4])
        typ = buf[pos + 4:pos + 8]
        if length > len(buf) - pos - 12:
            name = typ.decode("latin-1", "replace")
            raise PngError("块长越界：偏移 %d 的 %s 块声明数据长度 %d 字节，"
                           "但文件中仅剩 %d 字节，文件可能被截断"
                           % (pos, name, length, max(0, len(buf) - pos - 12)))
        data = buf[pos + 8:pos + 8 + length]
        (crc_stored,) = struct.unpack(">I", buf[pos + 8 + length:pos + 12 + length])
        crc_ok = chunk_crc(typ, data) == crc_stored
        pos += 12 + length

        if typ == b"IHDR":
            if ihdr is not None:
                raise PngError("控制信息异常：文件中出现多个 IHDR 块")
            if not crc_ok:
                raise PngError("控制信息损坏：IHDR 块 CRC 校验失败")
            if length != 13:
                raise PngError("控制信息异常：IHDR 块长度应为 13 字节")
            w, h, depth, ctype, comp, filt, inter = struct.unpack(">IIBBBBB", data)
            if w == 0 or h == 0:
                raise PngError("控制信息异常：IHDR 画布尺寸非法")
            if depth != 8 or ctype != 6:
                raise PngError("格式不支持：本站仅接收 8 位 RGBA（位深 8、颜色类型 6）"
                               "的 APNG，当前文件位深 %d、颜色类型 %d" % (depth, ctype))
            if inter != 0:
                raise PngError("格式不支持：本站仅接收非隔行扫描的 APNG，"
                               "当前文件为隔行扫描")
            if comp != 0 or filt != 0:
                raise PngError("控制信息异常：IHDR 中压缩/滤波方式非法")
            ihdr = (w, h)
        elif typ == b"acTL":
            if not crc_ok:
                raise PngError("控制信息损坏：acTL 动画控制块 CRC 校验失败")
            if length != 8:
                raise PngError("控制信息异常：acTL 块长度应为 8 字节")
            actl = struct.unpack(">II", data)
        elif typ == b"fcTL":
            if not crc_ok:
                raise PngError("控制信息损坏：第 %d 帧的帧控制块（fcTL）CRC 校验失败，"
                               "无法安全裁剪，请更换文件" % (len(frames) + 1))
            if length != 26:
                raise PngError("控制信息异常：fcTL 块长度应为 26 字节")
            finalize_pending()
            seq, fw, fh, fx, fy, dn, dd, dop, bop = struct.unpack(">IIIIIHHBB", data)
            idx = len(frames) + 1
            if ihdr is not None:
                cw, chh = ihdr
                if fw == 0 or fh == 0 or fx + fw > cw or fy + fh > chh:
                    raise PngError("控制信息异常：第 %d 帧区域 (%d,%d %dx%d) 超出画布 %dx%d"
                                   % (idx, fx, fy, fw, fh, cw, chh))
            if dop > 2 or bop > 1:
                raise PngError("控制信息异常：第 %d 帧 dispose/blend 取值非法" % idx)
            pending = {"index": idx, "x": fx, "y": fy, "w": fw, "h": fh,
                       "delay_num": dn, "delay_den": dd,
                       "dispose_op": dop, "blend_op": bop,
                       "segments": [], "is_default": False}
        elif typ == b"IDAT":
            if pending is not None and not idat_seen:
                # fcTL 位于 IDAT 之前：默认图即首帧
                pending["is_default"] = True
                pending["segments"].append((crc_ok, data))
                idat_seen = True
            elif pending is not None and pending["is_default"]:
                pending["segments"].append((crc_ok, data))
            elif pending is None and not frames:
                default_segments.append((crc_ok, data))
                idat_seen = True
            else:
                raise PngError("控制信息异常：IDAT 块出现位置不符合 APNG 结构")
        elif typ == b"fdAT":
            if pending is None:
                raise PngError("控制信息异常：fdAT 块缺少对应的 fcTL")
            if pending["is_default"]:
                raise PngError("控制信息异常：首帧已使用 IDAT，不应再出现 fdAT")
            if length < 4:
                raise PngError("控制信息异常：fdAT 块长度不足 4 字节")
            pending["segments"].append((crc_ok, data[4:]))
        elif typ == b"IEND":
            finalize_pending()
            break
        # 其它辅助块（tEXt、pHYs 等）跳过

    if ihdr is None:
        raise PngError("控制信息异常：缺少 IHDR 块")
    if actl is None:
        raise PngError("这不是 APNG：缺少 acTL 动画控制块，请确认上传的是动图")
    if not frames:
        raise PngError("这不是 APNG：未找到任何动画帧（fcTL/fdAT）")
    default_bad = any(not ok for ok, _ in default_segments)
    return ihdr, actl, frames, default_bad


def frame_data_ok(frame):
    """帧数据是否完好：CRC、zlib 流、解压长度、滤波字节全部合法。

    通过这些校验后 unfilter 必然成功，因此可用于快速判定坏帧。
    """
    for ok, _ in frame["segments"]:
        if not ok:
            return False
    data = b"".join(seg for _, seg in frame["segments"])
    try:
        raw = zlib.decompress(data)
    except Exception:
        return False
    stride = frame["w"] * 4
    if len(raw) != frame["h"] * (1 + stride):
        return False
    p = 0
    for _ in range(frame["h"]):
        if raw[p] > 4:
            return False
        p += 1 + stride
    return True


def decode_frame(frame):
    """校验并解码一帧的像素。数据损坏返回 None，否则返回 RGBA 字节。"""
    if not frame_data_ok(frame):
        return None
    data = b"".join(seg for _, seg in frame["segments"])
    return unfilter(zlib.decompress(data), frame["w"], frame["h"])


# ---------------------------------------------------------------- 画布模拟与污染跟踪

def _rect_sub(a, b):
    """矩形 a 减去矩形 b，返回剩余矩形列表。rect = (x, y, w, h)。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    ix1, iy1 = max(ax, bx), max(ay, by)
    ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if ix1 >= ix2 or iy1 >= iy2:
        return [a]
    res = []
    if ay < iy1:
        res.append((ax, ay, aw, iy1 - ay))
    if iy2 < ay + ah:
        res.append((ax, iy2, aw, ay + ah - iy2))
    if ax < ix1:
        res.append((ax, iy1, ix1 - ax, iy2 - iy1))
    if ix2 < ax + aw:
        res.append((ix2, iy1, ax + aw - ix2, iy2 - iy1))
    return res


def _taint_clear(taint, rect):
    for k in list(taint):
        rest = []
        for r in taint[k]:
            rest.extend(_rect_sub(r, rect))
        if rest:
            taint[k] = rest
        else:
            del taint[k]


def _read_region(canvas, cw, region):
    x, y, w, h = region
    stride, cs = w * 4, cw * 4
    out = bytearray(h * stride)
    for r in range(h):
        s = (y + r) * cs + x * 4
        out[r * stride:(r + 1) * stride] = canvas[s:s + stride]
    return out


def _write_region(canvas, cw, region, data):
    x, y, w, h = region
    stride, cs = w * 4, cw * 4
    for r in range(h):
        s = (y + r) * cs + x * 4
        canvas[s:s + stride] = data[r * stride:(r + 1) * stride]


def _fill_region(canvas, cw, region, value=0):
    x, y, w, h = region
    stride, cs = w * 4, cw * 4
    row = bytes([value]) * stride
    for r in range(h):
        s = (y + r) * cs + x * 4
        canvas[s:s + stride] = row


def _apply_frame(canvas, cw, fr, pixels):
    """把解码后的帧画到画布上（blend_op 0=直接替换，1=Alpha 混合）。"""
    x, y, w, h = fr["x"], fr["y"], fr["w"], fr["h"]
    stride, cs = w * 4, cw * 4
    if fr["blend_op"] == 0:
        for r in range(h):
            s = (y + r) * cs + x * 4
            canvas[s:s + stride] = pixels[r * stride:(r + 1) * stride]
        return
    for r in range(h):
        s = (y + r) * cs + x * 4
        base = r * stride
        for i in range(0, stride, 4):
            sa = pixels[base + i + 3]
            if sa == 0:
                continue
            j = s + i
            if sa == 255:
                canvas[j:j + 4] = pixels[base + i:base + i + 4]
                continue
            sr, sg, sb = pixels[base + i], pixels[base + i + 1], pixels[base + i + 2]
            dr, dg, db, da = canvas[j], canvas[j + 1], canvas[j + 2], canvas[j + 3]
            fa, ba = sa / 255.0, da / 255.0
            oa = fa + ba * (1.0 - fa)
            if oa <= 0.0:
                canvas[j:j + 4] = b"\x00\x00\x00\x00"
                continue
            canvas[j] = round((sr * fa + dr * ba * (1.0 - fa)) / oa)
            canvas[j + 1] = round((sg * fa + dg * ba * (1.0 - fa)) / oa)
            canvas[j + 2] = round((sb * fa + db * ba * (1.0 - fa)) / oa)
            canvas[j + 3] = round(oa * 255)


def _reset_start(frames, sel_first, cw, ch):
    """选段起点之前（含选段首帧自身）最近的“整幅直接替换、完好、
    显示后不恢复上一帧”的帧位置。

    这样的帧会把整张画布与全部污染一次性重置，它之前的帧既不影响
    选段像素，也不影响污染判定；找不到时从第 1 帧（位置 0）开始。
    """
    for i in range(sel_first - 1, -1, -1):
        fr = frames[i]
        if (fr["x"] == 0 and fr["y"] == 0 and fr["w"] == cw and fr["h"] == ch
                and fr["blend_op"] == 0 and fr["dispose_op"] != 2
                and frame_data_ok(fr)):
            return i
    return 0


def simulate(ihdr, frames, keep_pixels=False, sel_first=None, sel_last=None):
    """按帧序模拟播放。

    返回 (states, shots)：
      states[i] = {"bad": 该帧数据是否损坏,
                   "tainted": 该帧显示期间画布是否仍受坏帧污染,
                   "sources": 造成污染的坏帧号列表}
      shots[帧号] = 该帧显示期间整幅画布字节（仅 keep_pixels 且在选段内时）

    给定选段时：选段之前最后一个“整幅直接替换”的好帧
    （dispose≠恢复上一帧）会把画布与污染彻底重置，它之前的帧不影响
    选段判定，直接跳过；选段之后的帧同样不解。
    """
    cw, ch = ihdr
    canvas = bytearray(cw * ch * 4) if keep_pixels else None
    taint = {}          # 坏帧号 -> 仍被污染的矩形列表
    states = []
    shots = {}
    start = 0
    stop = len(frames)
    if sel_first is not None:
        start = _reset_start(frames, sel_first, cw, ch)
        if sel_last is not None:
            stop = sel_last
    for i, fr in enumerate(frames):
        if i < start:
            # 重置点之前的帧：不参与选段判定，占位即可
            states.append({"bad": False, "tainted": False, "sources": []})
            continue
        if i >= stop:
            break
        idx = fr["index"]
        region = (fr["x"], fr["y"], fr["w"], fr["h"])
        saved_taint = saved_pixels = None
        if fr["dispose_op"] == 2:
            saved_taint = {k: list(v) for k, v in taint.items()}
            if keep_pixels:
                saved_pixels = _read_region(canvas, cw, region)

        if keep_pixels:
            pixels = decode_frame(fr)
            ok = pixels is not None
        else:
            ok = frame_data_ok(fr)
            pixels = None
        if not ok:
            # 帧数据损坏：污染所覆盖区域（直接替换时先清掉被盖住的旧污染）
            if fr["blend_op"] == 0:
                _taint_clear(taint, region)
            taint.setdefault(idx, []).append(region)
        else:
            if keep_pixels:
                _apply_frame(canvas, cw, fr, pixels)
            if fr["blend_op"] == 0:
                # 好帧直接替换：被覆盖区域的污染随之消失
                _taint_clear(taint, region)
        states.append({"bad": not ok,
                       "tainted": bool(taint),
                       "sources": sorted(taint)})
        if keep_pixels and sel_first is not None and sel_first <= idx <= sel_last:
            shots[idx] = bytes(canvas)

        if fr["dispose_op"] == 1:          # 显示后清为背景（透明）
            _taint_clear(taint, region)
            if keep_pixels:
                _fill_region(canvas, cw, region, 0)
        elif fr["dispose_op"] == 2:        # 显示后恢复上一帧
            taint = saved_taint
            if keep_pixels:
                _write_region(canvas, cw, region, saved_pixels)
    return states, shots


# ---------------------------------------------------------------- 导出

def encode_apng(cw, ch, sel_frames, shots, num_plays):
    """把选段打包成独立 APNG：每帧整幅画面、保留停留时长、默认图即首帧。"""
    parts = [PNG_SIG]
    parts.append(make_chunk(b"IHDR", struct.pack(">IIBBBBB", cw, ch, 8, 6, 0, 0, 0)))
    parts.append(make_chunk(b"acTL", struct.pack(">II", len(sel_frames), num_plays)))
    stride = cw * 4
    seq = 0
    for n, fr in enumerate(sel_frames):
        fctl = struct.pack(">IIIIIHHBB", seq, cw, ch, 0, 0,
                           fr["delay_num"], fr["delay_den"], 0, 0)
        seq += 1
        parts.append(make_chunk(b"fcTL", fctl))
        raw = shots[fr["index"]]
        scan = bytearray((stride + 1) * ch)
        sp = 0
        for yy in range(ch):
            scan[sp + 1:sp + 1 + stride] = raw[yy * stride:(yy + 1) * stride]
            sp += 1 + stride
        comp = zlib.compress(bytes(scan), 9)
        if n == 0:
            parts.append(make_chunk(b"IDAT", comp))   # 默认图 = 选段首帧
        else:
            parts.append(make_chunk(b"fdAT", struct.pack(">I", seq) + comp))
            seq += 1
    parts.append(make_chunk(b"IEND", b""))
    return b"".join(parts)


def write_png_chunk(sink, typ, data):
    """把一个 PNG 块直接写入二进制 sink（不在内存拼接整块）。"""
    sink.write(struct.pack(">I", len(data)))
    sink.write(typ)
    sink.write(data)
    crc = binascii.crc32(typ) & 0xFFFFFFFF
    crc = binascii.crc32(data, crc) & 0xFFFFFFFF
    sink.write(struct.pack(">I", crc))


def stream_export_apng(cw, ch, frames, first, last, num_plays, sink):
    """把选段重打包为可独立播放的 APNG，逐块流式写入 sink。

    与 encode_apng 产物语义完全一致：每个输出帧都是整幅画布快照
    （fcTL 区域为整幅、dispose/blend=0），保留原帧停留时长，
    默认图（IDAT）即选段首帧，acTL 播放次数沿用原文件。

    内存有界：全程只保留一张整幅画布（cw*ch*4 字节）、当前帧像素与
    当前一帧的扫描线/压缩数据，不缓存任何帧的整幅快照，因此峰值 RSS
    与帧数无关——1920×1080、24 帧也不会因导出整段而撑爆屏端/服务内存。
    调用方应先用 simulate(keep_pixels=False) 完成坏帧/污染校验。
    """
    sel_count = last - first + 1
    start = _reset_start(frames, first, cw, ch)
    stride = cw * 4
    canvas = bytearray(cw * ch * 4)
    saved_pixels = None

    sink.write(PNG_SIG)
    write_png_chunk(sink, b"IHDR", struct.pack(">IIBBBBB", cw, ch, 8, 6, 0, 0, 0))
    write_png_chunk(sink, b"acTL", struct.pack(">II", sel_count, num_plays))

    seq = 0
    out_n = 0
    for i in range(start, last):
        fr = frames[i]
        region = (fr["x"], fr["y"], fr["w"], fr["h"])
        if fr["dispose_op"] == 2:
            # 恢复上一帧：先保存该区域被本帧覆盖前的画布内容
            saved_pixels = _read_region(canvas, cw, region)
        pixels = decode_frame(fr)
        if pixels is not None:
            _apply_frame(canvas, cw, fr, pixels)

        if i >= first - 1:
            # 该帧显示期间（应用本帧后、dispose 前）的整幅画布即输出画面
            fctl = struct.pack(">IIIIIHHBB", seq, cw, ch, 0, 0,
                              fr["delay_num"], fr["delay_den"], 0, 0)
            seq += 1
            write_png_chunk(sink, b"fcTL", fctl)
            scan = bytearray((stride + 1) * ch)
            for yy in range(ch):
                dst = yy * (stride + 1)
                src = yy * stride
                scan[dst + 1:dst + 1 + stride] = canvas[src:src + stride]
            comp = zlib.compress(bytes(scan), 9)
            if out_n == 0:
                write_png_chunk(sink, b"IDAT", comp)   # 默认图 = 选段首帧
            else:
                write_png_chunk(sink, b"fdAT", struct.pack(">I", seq) + comp)
                seq += 1
            out_n += 1

        if fr["dispose_op"] == 1:          # 显示后清为背景（透明）
            _fill_region(canvas, cw, region, 0)
        elif fr["dispose_op"] == 2:        # 显示后恢复上一帧
            _write_region(canvas, cw, region, saved_pixels)
            saved_pixels = None

    write_png_chunk(sink, b"IEND", b"")


# ---------------------------------------------------------------- HTTP 服务

class Handler(BaseHTTPRequestHandler):
    server_version = "ApngTrim/1.0"

    def log_message(self, fmt, *args):   # 静默访问日志
        pass

    # ---- 工具 ----
    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        length = self.headers.get("Content-Length")
        if length is None:
            self._send_json(411, {"error": "缺少 Content-Length"})
            return None
        try:
            n = int(length)
        except ValueError:
            self._send_json(400, {"error": "Content-Length 非法"})
            return None
        if n > MAX_UPLOAD:
            self._send_json(413, {"error": "文件过大（上限 %d MB）"
                                  % (MAX_UPLOAD // 1048576)})
            return None
        return self.rfile.read(n)

    # ---- 静态页面 ----
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            path = "/index.html"
        safe = os.path.normpath(path).lstrip("/")
        full = os.path.realpath(os.path.join(STATIC_DIR, safe))
        if full != STATIC_DIR and not full.startswith(STATIC_DIR + os.sep):
            self._send_json(404, {"error": "not found"})
            return
        if not os.path.isfile(full):
            self._send_json(404, {"error": "not found"})
            return
        mime = {".html": "text/html; charset=utf-8",
                ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8"}.get(
                    os.path.splitext(full)[1], "application/octet-stream")
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- API ----
    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/inspect":
            self._handle_inspect()
        elif path == "/api/export":
            self._handle_export()
        else:
            self._send_json(404, {"error": "not found"})

    def _handle_inspect(self):
        buf = self._read_body()
        if buf is None:
            return
        try:
            ihdr, actl, frames, default_bad = parse_apng(buf)
        except PngError as e:
            self._send_json(400, {"error": str(e)})
            return
        states, _ = simulate(ihdr, frames)
        cw, ch = ihdr
        flist = []
        for fr, st in zip(frames, states):
            den = fr["delay_den"] or 100
            flist.append({
                "index": fr["index"],
                "x": fr["x"], "y": fr["y"], "w": fr["w"], "h": fr["h"],
                "delay_num": fr["delay_num"], "delay_den": fr["delay_den"],
                "delay_ms": round(fr["delay_num"] * 1000.0 / den, 2),
                "dispose_op": fr["dispose_op"],
                "dispose_name": DISPOSE_NAMES[fr["dispose_op"]],
                "blend_op": fr["blend_op"],
                "blend_name": BLEND_NAMES[fr["blend_op"]],
                "bad": st["bad"], "tainted": st["tainted"],
                "sources": st["sources"],
            })
        self._send_json(200, {
            "width": cw, "height": ch,
            "declared_frames": actl[0], "num_plays": actl[1],
            "frame_count": len(frames),
            "frames": flist,
            "bad_frames": [f["index"] for f in flist if f["bad"]],
            "default_image_bad": default_bad,
        })

    def _handle_export(self):
        qs = parse_qs(urlparse(self.path).query)
        try:
            first = int(qs.get("first", [""])[0])
            last = int(qs.get("last", [""])[0])
        except ValueError:
            self._send_json(400, {"error": "首末帧号非法"})
            return
        buf = self._read_body()
        if buf is None:
            return
        try:
            ihdr, actl, frames, _ = parse_apng(buf)
        except PngError as e:
            self._send_json(400, {"error": str(e)})
            return
        del buf                       # 块数据已复制进 frames，及时释放上传缓冲
        n = len(frames)
        if not (1 <= first <= last <= n):
            self._send_json(400, {"error": "选段越界：首末帧需满足 1 ≤ 首帧 ≤ 末帧 ≤ %d" % n})
            return

        cw, ch = ihdr
        # 第一阶段：只做 CRC/解压校验与污染矩形模拟（不解码像素、不缓存画面），
        # 坏帧/污染结论与旧整段模拟完全一致；不通过立即返回带坏帧号的 JSON，
        # 避免在内存不足时走到重型导出而以“网络错误”收场。
        states, _ = simulate(ihdr, frames, keep_pixels=False,
                             sel_first=first, sel_last=last)
        bad_in = [frames[i]["index"] for i in range(first - 1, last) if states[i]["bad"]]
        if bad_in:
            self._send_json(400, {
                "error": "选段包含数据损坏的帧，拒绝下载。坏帧：第 %s 帧"
                         % "、".join(map(str, bad_in)),
                "bad_frames": bad_in,
            })
            return
        tainted_in = [frames[i]["index"] for i in range(first - 1, last)
                      if states[i]["tainted"]]
        if tainted_in:
            srcs = sorted({s for i in range(first - 1, last)
                           for s in states[i]["sources"]})
            self._send_json(400, {
                "error": "画面仍受坏帧影响，拒绝下载。坏帧：第 %s 帧；"
                         "受影响的帧：第 %s 帧"
                         % ("、".join(map(str, srcs)), "、".join(map(str, tainted_in))),
                "bad_frames": srcs,
                "tainted_frames": tainted_in,
            })
            return

        # 第二阶段：单画布流式重打包到临时文件，再按实际字节数回送。
        # 内存峰值与选段帧数无关；Content-Length/X-Output-Size 均为成品真实字节数。
        tmp = tempfile.TemporaryFile(prefix="apng-segment-")
        headers_sent = False
        try:
            stream_export_apng(cw, ch, frames, first, last, actl[1], tmp)
            tmp.flush()                       # 落盘后才能拿到真实字节数
            size = os.fstat(tmp.fileno()).st_size
            tmp.seek(0)
            self.send_response(200)
            self.send_header("Content-Type", "image/apng")
            self.send_header("Content-Disposition",
                             'attachment; filename="segment_%d-%d.apng"' % (first, last))
            self.send_header("X-Output-Size", str(size))
            self.send_header("Content-Length", str(size))
            self.end_headers()
            headers_sent = True
            while True:
                chunk = tmp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端已取消下载（例如关掉页面），无需再回应
            pass
        except Exception as e:                       # 成品生成/发送中的意外错误
            if not headers_sent:
                try:
                    self._send_json(500, {"error": "导出失败：%s" % e})
                except Exception:
                    pass
        finally:
            tmp.close()


def main():
    port = int(os.environ.get("PORT", "8000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("站牌 APNG 裁剪工具已启动：http://0.0.0.0:%d" % port, flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
