#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""unfilter 正确性测试：随机数据 + 全部滤波类型，与独立慢速参考实现比对。"""

import importlib.util
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location("apng_app", os.path.join(ROOT, "app", "app.py"))
apng_app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(apng_app)


def ref_paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def ref_unfilter(raw, w, h):
    """教科书式逐字节参考实现。"""
    stride = w * 4
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        f = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        for i in range(stride):
            a = line[i - 4] if i >= 4 else 0
            b = prev[i]
            c = prev[i - 4] if i >= 4 else 0
            if f == 0:
                x = 0
            elif f == 1:
                x = a
            elif f == 2:
                x = b
            elif f == 3:
                x = (a + b) >> 1
            elif f == 4:
                x = ref_paeth(a, b, c)
            line[i] = (line[i] + x) & 0xFF
        out[y * stride:(y + 1) * stride] = line
        prev = line
    return bytes(out)


def main():
    random.seed(20261209)
    cases = 0
    for trial in range(60):
        w = random.randint(1, 70)
        h = random.randint(1, 12)
        stride = w * 4
        rows = []
        for _ in range(h):
            f = random.randint(0, 4)
            rows.append(bytes([f]) + bytes(random.getrandbits(8)
                                           for _ in range(stride)))
        raw = b"".join(rows)
        got = apng_app.unfilter(raw, w, h)
        want = ref_unfilter(raw, w, h)
        assert got is not None and bytes(got) == want, \
            "第 %d 组不一致 (w=%d h=%d)" % (trial, w, h)
        cases += 1
    # 非法滤波类型与长度不符
    assert apng_app.unfilter(b"\x05\x00\x00\x00\x00", 1, 1) is None
    assert apng_app.unfilter(b"\x00\x00", 1, 1) is None
    print("unfilter 对照测试通过：%d 组随机用例 + 非法输入" % cases)
    return 0


if __name__ == "__main__":
    sys.exit(main())
