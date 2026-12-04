#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ass-subset —— ASS/SSA 字幕字体子集化与嵌入工具

特点
  * 默认就是「子集化 + 嵌入」，没有会把文件撑到几十 MB 的隐藏开关
  * 支持 .ttf / .otf / .ttc / .otc，TTC 按 face 精确提取后再子集化
  * 字体匹配用字体内部全部本地化名（family / full / PostScript），粗斜体按字重就近选择
  * 缺字体、缺字形只警告，不中断；每集独立容错
  * 输出 UTF-8 BOM，文件名与源文件相同，默认写到 <源目录>\\subset，绝不覆盖源文件
  * 图形界面 + 命令行两种用法，共用同一套核心

用法
  python ass_subset.py                 # 打开图形界面
  python ass_subset.py -i <文件或目录> [-f <字体库目录> ...] [-o <输出目录>]
  python ass_subset.py --help
"""

import argparse
import io
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback

VERSION = '1.0.0'

SUB_EXTS = ('.ass', '.ssa')
FONT_EXTS = ('.ttf', '.otf', '.ttc', '.otc')
NAME_IDS = (1, 4, 6, 16)

# 未指定输出目录时，输出到 <源目录>\subset，文件名与源文件保持一致
DEFAULT_OUT_SUBDIR = 'subset'

# 单文件输出体积告警阈值
SIZE_WARN_FILE = 3 * 1024 * 1024
SIZE_WARN_FONT = 2 * 1024 * 1024

DEFAULT_FONT_DIRS = [os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')]

logging.getLogger('fontTools').setLevel(logging.ERROR)


# --------------------------------------------------------------------------- #
# 文本读写
# --------------------------------------------------------------------------- #

def decode_bytes(raw):
    """把字幕字节解码成文本，返回 (text, encoding_name)。"""
    if raw[:2] == b'\xff\xfe':
        return raw[2:].decode('utf-16-le', errors='replace'), 'utf-16-le'
    if raw[:2] == b'\xfe\xff':
        return raw[2:].decode('utf-16-be', errors='replace'), 'utf-16-be'
    if raw[:3] == b'\xef\xbb\xbf':
        return raw[3:].decode('utf-8', errors='replace'), 'utf-8'
    try:
        return raw.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError:
        return raw.decode('gb18030', errors='replace'), 'gb18030'


def encode_text(text, keep_encoding, source_encoding):
    """输出编码：默认统一 UTF-8 BOM，keep_encoding 时沿用源编码。"""
    if keep_encoding and source_encoding != 'utf-8':
        if source_encoding == 'utf-16-le':
            return b'\xff\xfe' + text.encode('utf-16-le')
        if source_encoding == 'utf-16-be':
            return b'\xfe\xff' + text.encode('utf-16-be')
        if source_encoding == 'gb18030':
            try:
                return text.encode('gb18030')
            except UnicodeEncodeError:
                return b'\xef\xbb\xbf' + text.encode('utf-8')
    return b'\xef\xbb\xbf' + text.encode('utf-8')


# --------------------------------------------------------------------------- #
# uuencode（严格对齐 libass 的解码规则：每 4 字符还原 3 字节，无长度字节）
# --------------------------------------------------------------------------- #

def uuencode_lines(data, line_bytes=60):
    lines = []
    for off in range(0, len(data), line_bytes):
        chunk = data[off:off + line_bytes]
        out = []
        for i in range(0, len(chunk), 3):
            grp = chunk[i:i + 3]
            value = 0
            for j, byte in enumerate(grp):
                value |= byte << (16 - 8 * j)
            for k in range(len(grp) + 1):
                out.append(chr(33 + ((value >> (18 - 6 * k)) & 63)))
        lines.append(''.join(out))
    return lines


# --------------------------------------------------------------------------- #
# ASS 解析
# --------------------------------------------------------------------------- #

class Style(object):
    __slots__ = ('name', 'font', 'bold', 'italic')

    def __init__(self, name, font, bold=False, italic=False):
        self.name = name
        self.font = font
        self.bold = bold
        self.italic = italic


def _split_fields(line, field_count):
    body = line.split(':', 1)[1] if ':' in line else ''
    if body.startswith(' '):
        body = body[1:]
    return body.split(',', field_count - 1) if field_count else body.split(',')


def _flag(value):
    """ASS 的 Bold/Italic 字段：0/1/-1，也可能直接给字重。"""
    v = (value or '').strip()
    if not v:
        return True          # 空值表示开启
    try:
        n = int(v)
    except ValueError:
        return False
    if n == 0:
        return False
    if n == 1 or n == -1:
        return True
    return n >= 600


def parse_ass(text):
    """返回 (styles, events, has_fonts_section)。"""
    styles = {}
    events = []
    section = ''
    style_fields = None
    event_fields = None
    has_fonts = False

    for raw_line in text.splitlines():
        line = raw_line.strip('\ufeff\r\n')
        if not line.strip():
            continue
        if line.startswith('[') and line.rstrip().endswith(']'):
            section = line.strip().lower()
            if section == '[fonts]':
                has_fonts = True
            continue
        low = line.lower()
        if section in ('[v4+ styles]', '[v4 styles]', '[v4 styles+]', '[v4++ styles]'):
            if low.startswith('format:'):
                style_fields = [f.strip().lower() for f in _split_fields(line, 0)]
            elif low.startswith('style:'):
                fields = _split_fields(line, len(style_fields) if style_fields else 0)
                if style_fields:
                    data = dict(zip(style_fields, fields))
                    name = data.get('name', '').strip()
                    font = data.get('fontname', '').strip()
                    bold = _flag(data.get('bold'))
                    italic = _flag(data.get('italic'))
                else:
                    if len(fields) < 4:
                        continue
                    name, font = fields[0].strip(), fields[1].strip()
                    bold = _flag(fields[-4] if len(fields) >= 4 else '0')
                    italic = _flag(fields[-3] if len(fields) >= 3 else '0')
                if font.startswith('@'):
                    font = font[1:]
                styles[name] = Style(name, font, bold, italic)
        elif section == '[events]':
            if low.startswith('format:'):
                event_fields = [f.strip().lower() for f in _split_fields(line, 0)]
            elif low.startswith('dialogue:'):
                count = len(event_fields) if event_fields else 10
                fields = _split_fields(line, count)
                if event_fields:
                    data = dict(zip(event_fields, fields))
                    style_name = data.get('style', '').strip()
                    body = data.get('text', '')
                else:
                    if len(fields) < 10:
                        continue
                    style_name = fields[3].strip()
                    body = fields[9]
                events.append((style_name, body))
    return styles, events, has_fonts


def collect_usage(styles, events):
    """按 (字体名, 粗体, 斜体) 收集实际用到的字符。"""
    usage = {}
    order = []
    default_style = next(iter(styles.values()), Style('Default', 'Arial'))

    def bucket(font, bold, italic):
        key = (font, bold, italic)
        if key not in usage:
            usage[key] = set()
            order.append(key)
        return usage[key]

    for style_name, body in events:
        style = styles.get(style_name) or styles.get(style_name.lower())
        if style is None:
            for s in styles.values():
                if s.name.lower() == style_name.lower():
                    style = s
                    break
        if style is None:
            style = default_style
        font, bold, italic = style.font, style.bold, style.italic
        chars = bucket(font, bold, italic)
        drawing = 0
        i, n = 0, len(body)
        while i < n:
            ch = body[i]
            if ch == '{':
                end = body.find('}', i + 1)
                if end < 0:
                    block, i = body[i + 1:], n
                else:
                    block, i = body[i + 1:end], end + 1
                k = 0
                while k < len(block):
                    if block[k] != '\\':
                        k += 1
                        continue
                    m = k + 1
                    tag = ''
                    while m < len(block) and block[m].isalpha():
                        tag += block[m]
                        m += 1
                    stop = block.find('\\', m)
                    if stop < 0:
                        stop = len(block)
                    args = block[m:stop].strip()
                    tag = tag.lower()
                    if tag == 'fn':
                        if args:
                            new_font = args[1:] if args.startswith('@') else args
                            if (new_font, bold, italic) != (font, bold, italic):
                                font = new_font
                                chars = bucket(font, bold, italic)
                    elif tag == 'b':
                        new_bold = _flag(args) if args else True
                        if new_bold != bold:
                            bold = new_bold
                            chars = bucket(font, bold, italic)
                    elif tag == 'i':
                        new_italic = _flag(args) if args else True
                        if new_italic != italic:
                            italic = new_italic
                            chars = bucket(font, bold, italic)
                    elif tag == 'r':
                        if args and args in styles:
                            ref = styles[args]
                            font, bold, italic = ref.font, ref.bold, ref.italic
                        elif args:
                            for s in styles.values():
                                if s.name.lower() == args.lower():
                                    font, bold, italic = s.font, s.bold, s.italic
                                    break
                            else:
                                font, bold, italic = style.font, style.bold, style.italic
                        else:
                            font, bold, italic = style.font, style.bold, style.italic
                        chars = bucket(font, bold, italic)
                    elif tag == 'p':
                        try:
                            drawing = int(args or 0)
                        except ValueError:
                            drawing = 0
                    k = stop
                continue
            if ch == '\\' and i + 1 < n:
                nxt = body[i + 1]
                if nxt in 'Nn':
                    i += 2
                    continue
                if nxt == 'h':
                    chars.add('\u00a0')
                    i += 2
                    continue
                chars.add('\\')
                i += 1
                continue
            if drawing <= 0 and ch not in '\r\n\t':
                chars.add(ch)
            i += 1
        chars.add(' ')
    return usage, order


# --------------------------------------------------------------------------- #
# 字体库索引
# --------------------------------------------------------------------------- #

def norm_name(name):
    if not name:
        return ''
    s = name.strip().lower()
    s = s.replace('@', '')
    s = ''.join(chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c for c in s)
    s = re.sub(r'[\s_\-]+', '', s)
    s = re.sub(r'[()（）\[\]【】]+', '', s)
    return s


class Face(object):
    __slots__ = ('path', 'index', 'names', 'norm_names', 'weight', 'slant')

    def __init__(self, path, index, names, weight, slant):
        self.path = path
        self.index = index
        self.names = names
        self.norm_names = {norm_name(x) for x in names if x}
        self.weight = weight
        self.slant = slant

    @property
    def label(self):
        base = os.path.basename(self.path)
        return base if self.index == 0 else '%s#%d' % (base, self.index)


def _face_meta(font):
    names = set()
    try:
        for rec in font['name'].names:
            if rec.nameID not in NAME_IDS:
                continue
            try:
                value = rec.toUnicode().strip()
            except Exception:
                continue
            if value:
                names.add(value)
    except Exception:
        pass
    weight = 400
    try:
        weight = int(font['OS/2'].usWeightClass)
    except Exception:
        pass
    slant = 0
    try:
        if font['OS/2'].fsSelection & 1:
            slant = 1
    except Exception:
        pass
    try:
        if abs(float(font['post'].italicAngle)) > 0.1:
            slant = 1
    except Exception:
        pass
    try:
        if font['head'].macStyle & 2:
            slant = 1
    except Exception:
        pass
    return names, weight, slant


def scan_fonts(dirs, log=None, should_stop=None):
    """扫描字体目录，返回 Face 列表。"""
    from fontTools.ttLib import TTFont, TTCollection

    faces = []
    seen = set()
    files = []
    for d in dirs:
        if not d or not os.path.isdir(d):
            continue
        for root, _dirs, names in os.walk(d):
            for name in names:
                if os.path.splitext(name)[1].lower() in FONT_EXTS:
                    files.append(os.path.join(root, name))
    files = sorted(set(files))
    if log:
        log('扫描字体库：%d 个文件' % len(files))

    for path in files:
        if should_stop and should_stop():
            break
        key = path.lower()
        if key in seen:
            continue
        seen.add(key)
        ext = os.path.splitext(path)[1].lower()
        try:
            if ext in ('.ttc', '.otc'):
                coll = TTCollection(path, lazy=True)
                for i, font in enumerate(coll.fonts):
                    names, weight, slant = _face_meta(font)
                    if names:
                        faces.append(Face(path, i, names, weight, slant))
                coll.close()
            else:
                font = TTFont(path, fontNumber=0, lazy=True)
                names, weight, slant = _face_meta(font)
                if names:
                    faces.append(Face(path, 0, names, weight, slant))
                font.close()
        except Exception as exc:
            if log:
                log('跳过无法解析的字体：%s（%s）' % (os.path.basename(path), type(exc).__name__), 'warn')
    if log:
        log('字体库就绪：%d 个文件 / %d 个 face' % (len(files), len(faces)))
    return faces


class FontIndex(object):
    def __init__(self, faces):
        self.faces = faces
        self.by_name = {}
        for face in faces:
            for name in face.norm_names:
                if name:
                    self.by_name.setdefault(name, []).append(face)

    def find(self, font_name, bold, italic):
        key = norm_name(font_name)
        candidates = self.by_name.get(key)
        if not candidates:
            return None
        target_weight = 700 if bold else 400
        target_slant = 1 if italic else 0
        return min(candidates,
                   key=lambda f: (abs(f.weight - target_weight), abs(f.slant - target_slant)))


# --------------------------------------------------------------------------- #
# 子集化
# --------------------------------------------------------------------------- #

def subset_face(face, chars):
    """把 face 子集化为字节，返回 (bytes, missing_codepoints)。"""
    from fontTools.ttLib import TTFont
    from fontTools import subset

    font = TTFont(face.path, fontNumber=face.index)
    try:
        cmap = font.getBestCmap() or {}
        wanted = []
        missing = []
        for ch in sorted(chars):
            code = ord(ch)
            if code in cmap:
                wanted.append(code)
            else:
                missing.append(code)
        if not wanted:
            wanted = [ord(' ')] if ord(' ') in cmap else []

        options = subset.Options()
        options.hinting = False
        options.desubroutinize = True
        options.name_IDs = ['*']
        options.name_legacy = True
        options.name_languages = ['*']
        options.layout_features = ['*']
        options.notdef_outline = True
        options.recalc_bounds = True
        options.recalc_timestamp = False
        options.drop_tables += ['DSIG', 'meta', 'FFTM', 'Zapf']

        subsetter = subset.Subsetter(options=options)
        subsetter.populate(unicodes=wanted)
        subsetter.subset(font)

        buf = io.BytesIO()
        font.save(buf)
        return buf.getvalue(), missing
    finally:
        font.close()


# --------------------------------------------------------------------------- #
# 输出组装
# --------------------------------------------------------------------------- #

def _strip_fonts_section(lines):
    out = []
    skipping = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith('[') and stripped.endswith(']'):
            skipping = stripped.lower() == '[fonts]'
        if not skipping:
            out.append(line)
    return out


def build_subtitle(text, embedded, eol='\r\n'):
    """把 [Fonts] 段插到 [Events] 之前。embedded: [(filename, bytes)]"""
    lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    lines = _strip_fonts_section(lines)

    block = ['[Fonts]']
    for filename, data in embedded:
        block.append('fontname: %s' % filename)
        block.extend(uuencode_lines(data))
        block.append('')

    insert_at = None
    for idx, line in enumerate(lines):
        if line.strip().lower() == '[events]':
            insert_at = idx
            break
    if insert_at is None:
        insert_at = len(lines)
        lines.append('')
    lines[insert_at:insert_at] = block
    return eol.join(lines)


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', name).strip(' .')
    return name or 'font'


# --------------------------------------------------------------------------- #
# 单文件处理
# --------------------------------------------------------------------------- #

class Result(object):
    def __init__(self, source):
        self.source = source
        self.output = ''
        self.input_size = 0
        self.output_size = 0
        self.fonts = []          # [(请求名, face 标签, 子集字节数)]
        self.missing_fonts = []
        self.missing_chars = {}  # 请求名 -> 码点列表
        self.error = ''
        self.warnings = []


def process_file(path, out_dir, index, options, log):
    result = Result(path)
    result.input_size = os.path.getsize(path)
    raw = open(path, 'rb').read()
    text, encoding = decode_bytes(raw)
    styles, events, has_fonts = parse_ass(text)
    if has_fonts:
        result.warnings.append('输入已含 [Fonts] 段，已移除旧字体后重新嵌入')
    if not styles:
        result.warnings.append('未找到样式表，按默认字体处理')
    if not events:
        result.warnings.append('未找到对白行')

    usage, order = collect_usage(styles, events)
    if log:
        log('%s：%d 种字体引用、%d 条对白（源编码 %s）'
            % (os.path.basename(path), len(order), len(events), encoding))

    # 解析每个请求到具体 face，同一 face 合并字符
    plan = []                 # [(request_names, face, chars)]
    face_map = {}
    for key in order:
        font_name, bold, italic = key
        chars = usage[key]
        face = index.find(font_name, bold, italic)
        if face is None:
            if font_name and font_name not in result.missing_fonts:
                result.missing_fonts.append(font_name)
            continue
        slot = face_map.get(id(face))
        if slot is None:
            slot = {'face': face, 'names': [], 'chars': set()}
            face_map[id(face)] = slot
            plan.append(slot)
        slot['names'].append(font_name)
        slot['chars'] |= chars

    embedded = []
    used_names = set()
    for slot in plan:
        face = slot['face']
        try:
            data, missing = subset_face(face, slot['chars'])
        except Exception as exc:
            result.warnings.append('字体子集化失败：%s（%s）' % (face.label, exc))
            if log:
                log('字体子集化失败：%s（%s）' % (face.label, exc), 'error')
            continue
        request = slot['names'][0]
        if missing:
            result.missing_chars[request] = missing
        base = safe_filename(request) + '_subset'
        filename = base + '.ttf'
        seq = 1
        while filename.lower() in used_names:
            filename = '%s_%d.ttf' % (base, seq)
            seq += 1
        used_names.add(filename.lower())
        embedded.append((filename, data))
        result.fonts.append((request, face.label, len(data)))
        if len(data) > SIZE_WARN_FONT:
            result.warnings.append('子集字体偏大：%s %.1f MB' % (filename, len(data) / 1048576.0))

    if result.missing_fonts and log:
        log('缺少字体：%s（已跳过，其余照常输出）' % '、'.join(result.missing_fonts), 'warn')

    eol = '\r\n' if '\r\n' in text else '\n'
    output_text = build_subtitle(text, embedded, eol)
    payload = encode_text(output_text, options.get('keep_encoding'), encoding)

    src_dir = os.path.dirname(os.path.abspath(path))
    target_dir = out_dir or os.path.join(src_dir, DEFAULT_OUT_SUBDIR)
    os.makedirs(target_dir, exist_ok=True)
    base = os.path.basename(path)
    stem, ext = os.path.splitext(base)
    target = os.path.join(target_dir, base)
    if os.path.abspath(target) == os.path.abspath(path):
        result.warnings.append('输出目录与源目录相同，已改名为 %s_2%s 避免覆盖源文件' % (stem, ext))
    seq = 2
    while os.path.abspath(target) == os.path.abspath(path) or os.path.exists(target):
        target = os.path.join(target_dir, '%s_%d%s' % (stem, seq, ext))
        seq += 1
    with open(target, 'wb') as fh:
        fh.write(payload)
    result.output = target
    result.output_size = len(payload)

    if options.get('export_fonts') and embedded:
        font_dir = os.path.join(target_dir, stem + '_fonts')
        os.makedirs(font_dir, exist_ok=True)
        for filename, data in embedded:
            with open(os.path.join(font_dir, filename), 'wb') as fh:
                fh.write(data)

    if result.output_size > SIZE_WARN_FILE:
        result.warnings.append('输出偏大：%.1f MB（请检查是否缺少字体导致回退）'
                               % (result.output_size / 1048576.0))
    if log:
        log('%s → %s（%.2f MB，%d 个字体%s）'
            % (os.path.basename(path), os.path.basename(target),
               result.output_size / 1048576.0, len(embedded),
               '，缺 %d 个字体' % len(result.missing_fonts) if result.missing_fonts else ''))
    return result


# --------------------------------------------------------------------------- #
# 批量
# --------------------------------------------------------------------------- #

def collect_inputs(paths, recursive=True):
    files = []
    for item in paths:
        item = item.strip().strip('"')
        if not item:
            continue
        if os.path.isfile(item):
            if item.lower().endswith(SUB_EXTS):
                files.append(item)
        elif os.path.isdir(item):
            if recursive:
                for root, _dirs, names in os.walk(item):
                    for name in names:
                        if name.lower().endswith(SUB_EXTS):
                            files.append(os.path.join(root, name))
            else:
                for name in os.listdir(item):
                    full = os.path.join(item, name)
                    if os.path.isfile(full) and name.lower().endswith(SUB_EXTS):
                        files.append(full)
    return sorted(set(files))


def process_batch(files, font_dirs, out_dir, options, log, on_progress=None, should_stop=None):
    faces = scan_fonts(font_dirs, log, should_stop)
    index = FontIndex(faces)
    results = []
    for i, path in enumerate(files):
        if should_stop and should_stop():
            if log:
                log('已停止', 'warn')
            break
        if on_progress:
            on_progress(i, len(files), os.path.basename(path))
        try:
            results.append(process_file(path, out_dir, index, options, log))
        except Exception as exc:
            result = Result(path)
            result.error = '%s: %s' % (type(exc).__name__, exc)
            results.append(result)
            if log:
                log('处理失败：%s（%s）' % (os.path.basename(path), exc), 'error')
                log(traceback.format_exc(limit=3), 'error')
    if on_progress:
        on_progress(len(files), len(files), '')
    return results


# --------------------------------------------------------------------------- #
# 命令行
# --------------------------------------------------------------------------- #

def cli(argv):
    parser = argparse.ArgumentParser(
        prog='ass_subset.py',
        description='ASS/SSA 字幕字体子集化并嵌入（默认：子集化 + 嵌入）')
    parser.add_argument('-i', '--input', nargs='+', required=True,
                        help='字幕文件或目录，可多个')
    parser.add_argument('-f', '--fontpath', nargs='*', default=None,
                        help='字体库目录，可多个；缺省使用系统字体目录')
    parser.add_argument('-o', '--output', default=None, help='输出目录（默认 <源目录>\\subset）')
    parser.add_argument('--export-fonts', action='store_true', help='同时导出子集字体文件')
    parser.add_argument('--keep-encoding', action='store_true', help='沿用源文件编码（默认统一 UTF-8）')
    parser.add_argument('--no-recursive', action='store_true', help='目录不递归子文件夹')
    parser.add_argument('-v', '--verbose', action='store_true', help='输出更详细日志')
    parser.add_argument('-V', '--version', action='version', version='ass-subset ' + VERSION)
    args = parser.parse_args(argv)

    font_dirs = args.fontpath if args.fontpath else DEFAULT_FONT_DIRS
    files = collect_inputs(args.input, recursive=not args.no_recursive)
    if not files:
        print('没有找到 .ass/.ssa 文件')
        return 2

    def log(msg, level='info'):
        if level == 'info' and not args.verbose and msg.startswith('跳过'):
            return
        prefix = {'info': '', 'warn': '[警告] ', 'error': '[错误] '}.get(level, '')
        print(prefix + msg)

    started = time.time()
    results = process_batch(files, font_dirs, args.output,
                            {'export_fonts': args.export_fonts,
                             'keep_encoding': args.keep_encoding},
                            log)
    ok = [r for r in results if not r.error]
    total_in = sum(r.input_size for r in results)
    total_out = sum(r.output_size for r in results)
    print('-' * 60)
    print('完成 %d/%d 个文件，用时 %.1fs' % (len(ok), len(results), time.time() - started))
    print('输出总计 %.2f MB（源 %.2f MB）' % (total_out / 1048576.0, total_in / 1048576.0))
    for result in results:
        short = os.path.basename(result.source)
        if result.error:
            print('[失败] %s：%s' % (short, result.error))
            continue
        for warning in result.warnings:
            print('[警告] %s：%s' % (short, warning))
        for font_name, codes in result.missing_chars.items():
            print('[警告] %s：字体 "%s" 缺 %d 个字形 %s（播放器会回退到其它字体）'
                  % (short, font_name, len(codes),
                     ' '.join('U+%04X' % c for c in codes[:8])))
    return 0 if len(ok) == len(results) else 1


# --------------------------------------------------------------------------- #
# 图形界面
# --------------------------------------------------------------------------- #

SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ass_subset_settings.json')


def load_settings():
    try:
        with open(SETTINGS_FILE, 'r', encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_settings(data):
    try:
        with open(SETTINGS_FILE, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    settings = load_settings()

    root = tk.Tk()
    root.title('ass-subset 字幕字体子集化 v%s' % VERSION)
    root.geometry('1000x720')
    root.minsize(880, 600)

    var_input = tk.StringVar(value=settings.get('input', ''))
    var_output = tk.StringVar(value=settings.get('output', ''))
    var_export = tk.BooleanVar(value=settings.get('export_fonts', False))
    var_keep = tk.BooleanVar(value=settings.get('keep_encoding', False))
    var_recursive = tk.BooleanVar(value=settings.get('recursive', True))
    var_status = tk.StringVar(value='就绪')
    font_dirs = list(settings.get('font_dirs') or DEFAULT_FONT_DIRS)

    stop_flag = threading.Event()
    msg_queue = queue.Queue()
    worker = {'thread': None}

    outer = ttk.Frame(root, padding=10)
    outer.pack(fill='both', expand=True)

    # --- 字幕输入 ---
    box = ttk.LabelFrame(outer, text=' 1. 字幕（可多选文件，也可选整个文件夹批量处理） ', padding=8)
    box.pack(fill='x')
    row = ttk.Frame(box)
    row.pack(fill='x')
    ttk.Entry(row, textvariable=var_input).pack(side='left', fill='x', expand=True)
    ttk.Button(row, text='选择文件…', width=10,
               command=lambda: pick_files()).pack(side='left', padx=(6, 0))
    ttk.Button(row, text='选择文件夹…', width=11,
               command=lambda: pick_dir()).pack(side='left', padx=(6, 0))
    ttk.Button(row, text='清空', width=6,
               command=lambda: var_input.set('')).pack(side='left', padx=(6, 0))
    ttk.Label(box, foreground='#666',
              text='多个路径用 ; 分隔；选文件夹时会按下方「包含子文件夹」递归查找 .ass / .ssa').pack(anchor='w', pady=(6, 0))

    # --- 字体库 ---
    fbox = ttk.LabelFrame(outer, text=' 2. 字体库目录（可添加多个；默认含系统字体目录） ', padding=8)
    fbox.pack(fill='x', pady=(10, 0))
    list_wrap = ttk.Frame(fbox)
    list_wrap.pack(side='left', fill='both', expand=True)
    font_list = tk.Listbox(list_wrap, height=4, activestyle='none')
    font_list.pack(side='left', fill='both', expand=True)
    scroll = ttk.Scrollbar(list_wrap, orient='vertical', command=font_list.yview)
    scroll.pack(side='left', fill='y')
    font_list.configure(yscrollcommand=scroll.set)
    for d in font_dirs:
        font_list.insert('end', d)
    btns = ttk.Frame(fbox)
    btns.pack(side='left', fill='y', padx=(8, 0))
    ttk.Button(btns, text='添加目录…', width=11,
               command=lambda: add_font_dir()).pack(fill='x')
    ttk.Button(btns, text='移除选中', width=11,
               command=lambda: remove_font_dir()).pack(fill='x', pady=4)
    ttk.Button(btns, text='恢复默认', width=11,
               command=lambda: reset_font_dirs()).pack(fill='x')

    # --- 输出 ---
    obox = ttk.LabelFrame(outer, text=' 3. 输出 ', padding=8)
    obox.pack(fill='x', pady=(10, 0))
    orow = ttk.Frame(obox)
    orow.pack(fill='x')
    ttk.Entry(orow, textvariable=var_output).pack(side='left', fill='x', expand=True)
    ttk.Button(orow, text='选择目录…', width=10,
               command=lambda: pick_out()).pack(side='left', padx=(6, 0))
    ttk.Button(orow, text='默认（源目录\\subset）', width=18,
               command=lambda: var_output.set('')).pack(side='left', padx=(6, 0))
    optrow = ttk.Frame(obox)
    optrow.pack(fill='x', pady=(6, 0))
    ttk.Checkbutton(optrow, text='包含子文件夹', variable=var_recursive).pack(side='left')
    ttk.Checkbutton(optrow, text='同时导出子集字体文件', variable=var_export).pack(side='left', padx=12)
    ttk.Checkbutton(optrow, text='沿用源文件编码（默认 UTF-8）', variable=var_keep).pack(side='left')
    ttk.Label(obox, foreground='#666',
              text='输出文件名与源文件相同；留空则写到 <源目录>\\subset；同名已存在时自动加 _2，绝不覆盖源文件').pack(anchor='w', pady=(6, 0))

    # --- 操作 ---
    act = ttk.Frame(outer)
    act.pack(fill='x', pady=(10, 0))
    start_btn = ttk.Button(act, text='开始子集化', width=14, command=lambda: start())
    start_btn.pack(side='left')
    stop_btn = ttk.Button(act, text='停止', width=8, state='disabled', command=lambda: stop_flag.set())
    stop_btn.pack(side='left', padx=6)
    progress = ttk.Progressbar(act, mode='determinate')
    progress.pack(side='left', fill='x', expand=True, padx=(10, 6))
    ttk.Label(act, textvariable=var_status, width=32).pack(side='left')

    # --- 结果 ---
    panes = ttk.PanedWindow(outer, orient='vertical')
    panes.pack(fill='both', expand=True, pady=(10, 0))

    table_wrap = ttk.Frame(panes)
    columns = ('file', 'in', 'out', 'fonts', 'missing')
    table = ttk.Treeview(table_wrap, columns=columns, show='headings', height=7)
    for col, title, width in (('file', '文件', 420), ('in', '源大小', 90),
                              ('out', '输出大小', 90), ('fonts', '字体数', 70),
                              ('missing', '缺失字体', 220)):
        table.heading(col, text=title)
        table.column(col, width=width, anchor='w' if col in ('file', 'missing') else 'center')
    table.pack(side='left', fill='both', expand=True)
    tscroll = ttk.Scrollbar(table_wrap, orient='vertical', command=table.yview)
    tscroll.pack(side='left', fill='y')
    table.configure(yscrollcommand=tscroll.set)
    panes.add(table_wrap, weight=3)

    log_wrap = ttk.Frame(panes)
    log_text = tk.Text(log_wrap, height=10, wrap='none', font=('Consolas', 9))
    log_text.pack(side='left', fill='both', expand=True)
    lscroll = ttk.Scrollbar(log_wrap, orient='vertical', command=log_text.yview)
    lscroll.pack(side='left', fill='y')
    log_text.configure(yscrollcommand=lscroll.set)
    log_text.tag_config('warn', foreground='#b26a00')
    log_text.tag_config('error', foreground='#c0392b')
    log_text.tag_config('ok', foreground='#1e7b34')
    panes.add(log_wrap, weight=2)

    def append_log(msg, level='info'):
        log_text.insert('end', msg + '\n', level)
        log_text.see('end')

    def pick_files():
        chosen = filedialog.askopenfilenames(
            title='选择字幕文件', filetypes=[('字幕文件', '*.ass *.ssa'), ('所有文件', '*.*')])
        if chosen:
            add_inputs(list(chosen))

    def pick_dir():
        chosen = filedialog.askdirectory(title='选择字幕文件夹')
        if chosen:
            add_inputs([chosen])

    def add_inputs(items):
        current = [p for p in var_input.get().split(';') if p.strip()]
        for item in items:
            if item not in current:
                current.append(item)
        var_input.set(';'.join(current))

    def add_font_dir():
        chosen = filedialog.askdirectory(title='选择字体库目录')
        if chosen and chosen not in font_dirs:
            font_dirs.append(chosen)
            font_list.insert('end', chosen)

    def remove_font_dir():
        for idx in reversed(font_list.curselection()):
            font_list.delete(idx)
            del font_dirs[idx]

    def reset_font_dirs():
        font_dirs[:] = list(DEFAULT_FONT_DIRS)
        font_list.delete(0, 'end')
        for d in font_dirs:
            font_list.insert('end', d)

    def pick_out():
        chosen = filedialog.askdirectory(title='选择输出目录')
        if chosen:
            var_output.set(chosen)

    def set_running(running):
        start_btn.configure(state='disabled' if running else 'normal')
        stop_btn.configure(state='normal' if running else 'disabled')

    def start():
        inputs = [p for p in var_input.get().split(';') if p.strip()]
        if not inputs:
            messagebox.showwarning('缺少输入', '请先选择字幕文件或字幕文件夹')
            return
        if not font_dirs:
            messagebox.showwarning('缺少字体库', '请至少添加一个字体库目录')
            return
        files = collect_inputs(inputs, recursive=var_recursive.get())
        if not files:
            messagebox.showwarning('没有字幕', '选定位置下没有 .ass / .ssa 文件')
            return
        table.delete(*table.get_children())
        log_text.delete('1.0', 'end')
        stop_flag.clear()
        progress.configure(maximum=len(files), value=0)
        set_running(True)
        var_status.set('处理中…')
        append_log('共 %d 个字幕文件，字体库：%s' % (len(files), '；'.join(font_dirs)))
        options = {'export_fonts': var_export.get(), 'keep_encoding': var_keep.get()}
        out_dir = var_output.get().strip() or None

        def worker_main():
            def log(msg, level='info'):
                msg_queue.put(('log', msg, level))

            def on_progress(done, total, name):
                msg_queue.put(('progress', done, total, name))

            try:
                results = process_batch(files, list(font_dirs), out_dir, options,
                                        log, on_progress, stop_flag.is_set)
                msg_queue.put(('done', results, None))
            except Exception as exc:
                msg_queue.put(('done', None, '%s: %s\n%s' % (type(exc).__name__, exc,
                                                            traceback.format_exc(limit=4))))

        thread = threading.Thread(target=worker_main, daemon=True)
        worker['thread'] = thread
        thread.start()

    def poll():
        try:
            while True:
                msg = msg_queue.get_nowait()
                kind = msg[0]
                if kind == 'log':
                    append_log(msg[1], msg[2])
                elif kind == 'progress':
                    done, total, name = msg[1], msg[2], msg[3]
                    progress.configure(maximum=max(total, 1), value=done)
                    var_status.set(('(%d/%d) %s' % (done + 1, total, name))[:32] if name else '完成')
                elif kind == 'done':
                    results, error = msg[1], msg[2]
                    set_running(False)
                    if error:
                        append_log(error, 'error')
                        var_status.set('出错')
                        messagebox.showerror('处理失败', error.splitlines()[0])
                        continue
                    total_out = 0
                    failed = 0
                    for result in results:
                        if result.error:
                            failed += 1
                            table.insert('', 'end', values=(os.path.basename(result.source),
                                                            '', '失败', '', result.error[:60]))
                            continue
                        total_out += result.output_size
                        table.insert('', 'end', values=(
                            os.path.basename(result.source),
                            '%.2f MB' % (result.input_size / 1048576.0),
                            '%.2f MB' % (result.output_size / 1048576.0),
                            len(result.fonts),
                            '、'.join(result.missing_fonts)[:60]))
                        for warning in result.warnings:
                            append_log('  ! %s：%s' % (os.path.basename(result.source), warning), 'warn')
                        for name, codes in result.missing_chars.items():
                            append_log('  ! %s 缺字形 %d 个：%s' % (
                                name, len(codes),
                                ' '.join('U+%04X' % c for c in codes[:8])), 'warn')
                    var_status.set('完成：%d 个文件，共 %.2f MB' % (len(results), total_out / 1048576.0))
                    append_log('完成：%d 个文件，输出共 %.2f MB%s' % (
                        len(results), total_out / 1048576.0,
                        '，%d 个失败' % failed if failed else ''), 'ok')
        except queue.Empty:
            pass
        root.after(80, poll)

    def on_close():
        save_settings({
            'input': var_input.get(),
            'output': var_output.get(),
            'font_dirs': font_dirs,
            'export_fonts': var_export.get(),
            'keep_encoding': var_keep.get(),
            'recursive': var_recursive.get(),
        })
        root.destroy()

    root.protocol('WM_DELETE_WINDOW', on_close)

    def report_exception(exc_type, exc_value, exc_tb):
        detail = ''.join(traceback.format_exception(exc_type, exc_value, exc_tb))
        append_log(detail, 'error')
        var_status.set('出错，详见日志')

    root.report_callback_exception = report_exception
    root.after(80, poll)
    append_log('提示：把字幕文件夹和字体库目录选好后，点「开始子集化」。默认输出约 0.5–1.5 MB/集。')
    root.mainloop()


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ('--gui', '-g'):
        try:
            run_gui()
        except Exception:
            detail = traceback.format_exc()
            log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ass_subset_error.log')
            try:
                with open(log_path, 'a', encoding='utf-8') as fh:
                    fh.write(time.strftime('[%Y-%m-%d %H:%M:%S]\n') + detail + '\n')
            except Exception:
                pass
            try:
                import tkinter.messagebox as messagebox
                messagebox.showerror('ass-subset 启动失败', detail[-1200:])
            except Exception:
                print(detail, file=sys.stderr)
            return 1
        return 0
    return cli(argv)


if __name__ == '__main__':
    sys.exit(main())
