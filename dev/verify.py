# -*- coding: utf-8 -*-
"""校验 ass-subset 产物：
  1) [Fonts] 段按 libass 规则解码后能得到合法字体
  2) 字体内部名能对上样式里请求的字体名（播放器靠它匹配）
  3) cmap 覆盖正文用到的字符（缺字形只算警告，属字体自身覆盖问题）
  4) 除 [Fonts] 段外，正文与源文件逐行一致
  5) 输出为 UTF-8 BOM，必需表齐全
"""
import io
import os
import sys

from fontTools.ttLib import TTFont

sys.path.insert(0, r'D:\ass-subset')
from ass_subset import decode_bytes, parse_ass, collect_usage, norm_name  # noqa: E402

SRC_DIR = r'D:\天降之物第二季简体字幕'
OUT_DIR = r'D:\ass-subset\示例输出'
REQUIRED_TABLES = {'cmap', 'head', 'hhea', 'hmtx', 'maxp', 'name', 'OS/2', 'post'}


def decode_font(lines):
    """按 libass decode_chars 的规则解码（每 4 字符还原 3 字节，无长度字节）。"""
    blob = bytearray()
    vals = [((ord(c) - 33) & 63) for c in ''.join(lines)]
    for k in range(0, len(vals) - 3, 4):
        g = vals[k:k + 4]
        v = (g[0] << 18) | (g[1] << 12) | (g[2] << 6) | g[3]
        blob += bytes([(v >> 16) & 0xff, (v >> 8) & 0xff, v & 0xff])
    rest = len(vals) % 4
    if rest == 2:
        v = vals[-2] << 18 | vals[-1] << 12
        blob += bytes([(v >> 16) & 0xff])
    elif rest == 3:
        v = vals[-3] << 18 | vals[-2] << 12 | vals[-1] << 6
        blob += bytes([(v >> 16) & 0xff, (v >> 8) & 0xff])
    return bytes(blob)


def split_fonts(lines):
    fonts = []
    i = 0
    while i < len(lines):
        if lines[i].startswith('fontname:'):
            name = lines[i][len('fontname:'):].strip()
            data = []
            i += 1
            while i < len(lines) and not lines[i].startswith('fontname:') \
                    and not (lines[i].startswith('[') and lines[i].endswith(']')):
                if lines[i].strip():
                    data.append(lines[i].strip())
                i += 1
            fonts.append((name, decode_font(data)))
        else:
            i += 1
    return fonts


def strip_fonts(text):
    out, skipping = [], False
    for line in text.replace('\r\n', '\n').split('\n'):
        s = line.strip()
        if s.startswith('[') and s.endswith(']'):
            skipping = s.lower() == '[fonts]'
        if not skipping:
            out.append(line)
    return out


def main():
    ok = True
    warn_count = 0
    files = sorted(f for f in os.listdir(OUT_DIR) if f.lower().endswith('.ass'))
    print('校验目录：%s（%d 个文件）\n' % (OUT_DIR, len(files)))

    for name in files:
        out_path = os.path.join(OUT_DIR, name)
        src_path = os.path.join(SRC_DIR, name)
        raw = open(out_path, 'rb').read()
        text, _enc = decode_bytes(raw)
        lines = text.replace('\r\n', '\n').split('\n')
        fonts = split_fonts(lines)
        problems, warnings = [], []

        if not raw.startswith(b'\xef\xbb\xbf'):
            problems.append('输出不是 UTF-8 BOM')

        if os.path.exists(src_path):
            src_text, _ = decode_bytes(open(src_path, 'rb').read())
            if strip_fonts(src_text) != strip_fonts(text):
                problems.append('正文与源文件不一致')

        styles, events, _ = parse_ass(text)
        usage, _order = collect_usage(styles, events)

        embedded = []
        for fname, blob in fonts:
            if blob[:4] not in (b'\x00\x01\x00\x00', b'OTTO', b'true', b'ttcf'):
                problems.append('%s 不是有效字体头' % fname)
                continue
            try:
                font = TTFont(io.BytesIO(blob))
            except Exception as exc:
                problems.append('%s 无法解析：%s' % (fname, exc))
                continue
            missing_tables = REQUIRED_TABLES - set(font.keys())
            if missing_tables:
                problems.append('%s 缺表 %s' % (fname, sorted(missing_tables)))
            cmap = font.getBestCmap() or {}
            names = set()
            for rec in font['name'].names:
                try:
                    names.add(rec.toUnicode())
                except Exception:
                    pass
            embedded.append((fname, cmap, names, len(blob), font['maxp'].numGlyphs))

        for key in usage:
            font_name = key[0]
            chars = usage[key]
            target = norm_name(font_name)
            hit = next(((f, c) for f, c, n, _s, _g in embedded
                        if any(norm_name(x) == target for x in n)), None)
            if hit is None:
                problems.append('嵌入字体里找不到内部名 "%s"' % font_name)
                continue
            cmap = hit[1]
            missing = [c for c in chars if ord(c) not in cmap and c != ' ']
            if missing:
                warnings.append('"%s" 缺 %d 个字形：%s' % (
                    font_name, len(missing), ''.join(missing[:10])))

        total = sum(e[3] for e in embedded)
        if problems:
            ok = False
        warn_count += len(warnings)
        print('%s %-56s %5.2fMB  字体%d  嵌入%6.1fKB' % (
            'OK  ' if not problems else 'FAIL', name[:56],
            len(raw) / 1048576.0, len(embedded), total / 1024.0))
        for p in problems:
            print('      [问题]', p)
        for w in warnings:
            print('      [字体覆盖]', w)

    print('\n%s：%d 个文件结构校验通过，%d 处字体自身覆盖警告'
          % ('全部通过' if ok else '存在工具问题', len(files), warn_count))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
