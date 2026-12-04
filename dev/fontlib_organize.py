#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""字体库整理：按字体内部名称重命名，并剔除同一字体的重复文件。

用法
  python fontlib_organize.py                 # 预演（只打印计划，不改动）
  python fontlib_organize.py --apply         # 执行
  python fontlib_organize.py -d D:\\fonts --apply

规则
  * 文件名 = 字体内部名称。优先中文名（zh-CN / zh-TW），没有中文名用英文名，
    再没有用日文名；同一 face 的 full name 若比 family name 多出字重信息则用 full name。
  * 当前文件名本身已经是内部名称（任一 nameID 1/4/6/16、任一语言）时保留不动，
    只把扩展名统一成小写。
  * 多 face 的 TTC 用 " & " 连接各 face 名称。
  * 重复判定：PostScript 名相同、字重相同，但内容不同（同一字体的不同版本），
    或内容完全相同（sha256 相同）。保留字形数多的那份，其余移到字体目录之外的
    _removed 目录（不删除）。
  * 执行前写 manifest（旧名/新名/sha256），可据此回滚。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time

from fontTools.ttLib import TTFont, TTCollection

FONT_EXTS = ('.ttf', '.otf', '.ttc', '.otc')
# 语言优先级：zh-CN > zh-TW > Mac 中文 > en > ja > 其它
LANG_ORDER = [2052, 1028, 33, 1033, 1041, 1034, 1040, 1029, 1036, 1043, 1049, 2057, 1031]
BAD_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def norm(s):
    s = (s or '').strip().lower().replace('@', '')
    return ''.join(c for c in s if not c.isspace() and c not in '_-()（）[]【】')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def face_records(font):
    out = []
    for rec in font['name'].names:
        if rec.nameID not in (1, 2, 4, 6, 16):
            continue
        try:
            v = rec.toUnicode().strip()
        except Exception:
            continue
        if v:
            out.append({'id': rec.nameID, 'plat': rec.platformID,
                        'lang': rec.langID, 'v': v})
    return out


def pick(records, nid):
    """按语言优先级取一条名称；同语言优先 Windows(plat3) 记录。"""
    for lang in LANG_ORDER:
        for plat in (3, 1, 0):
            for rec in records:
                if rec['id'] == nid and rec['lang'] == lang and rec['plat'] == plat:
                    return rec['v']
    for rec in records:
        if rec['id'] == nid:
            return rec['v']
    return ''


def face_label(records):
    fam = pick(records, 1)
    full = pick(records, 4)
    if not fam:
        fam = full
    if full and fam and full != fam and full.lower().startswith(fam.lower()):
        return full
    return fam


def sanitize(s):
    s = BAD_CHARS.sub(' ', s)
    s = re.sub(r'\s+', ' ', s).strip()
    return s.rstrip('. ')


def scan(font_dir):
    entries = []
    for name in sorted(os.listdir(font_dir)):
        path = os.path.join(font_dir, name)
        if not os.path.isfile(path) or os.path.splitext(name)[1].lower() not in FONT_EXTS:
            continue
        entry = {'file': name, 'size': os.path.getsize(path), 'faces': []}
        try:
            entry['sha256'] = sha256_file(path)
            if name.lower().endswith(('.ttc', '.otc')):
                coll = TTCollection(path, lazy=True)
                try:
                    for i, font in enumerate(coll.fonts):
                        entry['faces'].append(_face(font, i))
                finally:
                    coll.close()
            else:
                font = TTFont(path, lazy=True)
                try:
                    entry['faces'].append(_face(font, 0))
                finally:
                    font.close()
        except Exception as exc:
            entry['error'] = '%s: %s' % (type(exc).__name__, exc)
        entries.append(entry)
    return entries


def _face(font, index):
    records = face_records(font)
    weight = 400
    try:
        weight = int(font['OS/2'].usWeightClass)
    except Exception:
        pass
    glyphs = 0
    try:
        glyphs = len(font.getGlyphOrder())
    except Exception:
        pass
    return {'index': index, 'records': records, 'label': sanitize(face_label(records)),
            'weight': weight, 'glyphs': glyphs,
            'ps': pick(records, 6), 'family': pick(records, 1)}


def build_plan(entries, full=False):
    plan = []
    for e in entries:
        if e.get('error') or not e['faces']:
            plan.append({'file': e['file'], 'skip': e.get('error') or '无可用名称'})
            continue
        labels = []
        for face in e['faces']:
            if face['label'] and face['label'] not in labels:
                labels.append(face['label'])
        stem = ' & '.join(labels)[:150].rstrip(' &')
        ext = os.path.splitext(e['file'])[1].lower()
        internal = {norm(r['v']) for f in e['faces'] for r in f['records'] if r['id'] in (1, 4, 6, 16)}
        cur = norm(os.path.splitext(e['file'])[0])
        keep_current = (not full) and cur in internal
        target = (os.path.splitext(e['file'])[0] if keep_current else stem) + ext
        plan.append({'file': e['file'], 'target': target, 'faces': e['faces'],
                     'sha256': e['sha256'], 'size': e['size']})
    return plan


def find_duplicates(entries):
    """返回 [(保留文件, [被移除文件...])]。"""
    groups = []
    by_hash = {}
    for e in entries:
        if e.get('error'):
            continue
        by_hash.setdefault(e['sha256'], []).append(e)
    for h, items in by_hash.items():
        if len(items) > 1:
            items = sorted(items, key=lambda x: x['file'])
            groups.append((items[0], items[1:], '内容完全相同'))

    # 同一字体的不同版本：PS 名 + 字重 + face 数一致
    by_ps = {}
    for e in entries:
        if e.get('error') or not e['faces']:
            continue
        keys = [(norm(f['ps']), f['weight']) for f in e['faces'] if f['ps']]
        if len(keys) == len(e['faces']) and keys:
            by_ps.setdefault(tuple(keys), []).append(e)
    for key, items in by_ps.items():
        if len(items) < 2:
            continue
        items = sorted(items, key=lambda x: (-sum(f['glyphs'] for f in x['faces']), -x['size'], x['file']))
        keep, drop = items[0], items[1:]
        if any(keep['sha256'] == d['sha256'] for d in drop):
            continue  # 已由内容相同分组处理
        groups.append((keep, drop, '同一字体不同版本（PS 名相同）'))
    return groups


def rollback(manifest_path):
    manifest = json.load(open(manifest_path, encoding='utf-8'))
    font_dir = manifest['dir']
    for item in reversed(manifest['renamed']):
        src = os.path.join(font_dir, item['to'])
        dst = os.path.join(font_dir, item['from'])
        if not os.path.exists(src):
            print('[跳过] 找不到 %s' % item['to'])
            continue
        os.rename(src, dst)
        print('还原 %s -> %s' % (item['to'], item['from']))
    for item in manifest['removed']:
        src = item['moved_to']
        dst = os.path.join(font_dir, item['file'])
        if not os.path.exists(src):
            print('[跳过] 找不到 %s' % src)
            continue
        if sha256_file(src) != item['sha256']:
            print('[跳过] 哈希不符，不动 %s' % src)
            continue
        shutil.move(src, dst)
        print('还原 %s -> %s' % (src, dst))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('-d', '--dir', default=r'D:\fonts')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--no-dedupe', action='store_true')
    ap.add_argument('--rollback', metavar='MANIFEST', default=None,
                    help='按清单回滚一次整理')
    ap.add_argument('--full', action='store_true',
                    help='强制全部改用「中文名优先」的内部名称（默认保留已经是内部名的文件名）')
    args = ap.parse_args()

    if args.rollback:
        return rollback(args.rollback)

    font_dir = os.path.abspath(args.dir)
    entries = scan(font_dir)
    plan = build_plan(entries, full=args.full)
    groups = [] if args.no_dedupe else find_duplicates(entries)

    removed = {}
    for keep, drops, why in groups:
        for d in drops:
            removed[d['file']] = (keep['file'], why)

    print('字体目录：%s' % font_dir)
    print('文件 %d 个，face %d 个' % (len(entries), sum(len(e['faces']) for e in entries)))

    renames = []
    for p in plan:
        if p.get('skip'):
            print('  [跳过] %s（%s）' % (p['file'], p['skip']))
            continue
        if p['file'] in removed:
            continue
        if p['target'] != p['file']:
            renames.append(p)

    print('\n=== 重命名 %d 个 ===' % len(renames))
    for p in renames:
        print('  %s\n      -> %s' % (p['file'], p['target']))

    print('\n=== 重复文件 %d 个（移到字体目录之外） ===' % len(removed))
    for f, (keep, why) in sorted(removed.items()):
        print('  %s\n      保留：%s（%s）' % (f, keep, why))

    targets = {}
    moving = {p['file'] for p in renames}
    for p in renames:
        key = p['target'].lower()
        if key in targets:
            print('\n[错误] 目标名冲突：%s 与 %s 都想叫 %s' % (targets[key], p['file'], p['target']))
            return 2
        targets[key] = p['file']
        on_disk = os.path.join(font_dir, p['target'])
        same_file = on_disk.lower() == os.path.join(font_dir, p['file']).lower()
        if os.path.exists(on_disk) and not same_file and os.path.basename(on_disk) not in moving:
            print('\n[错误] 目标文件已存在且不在改名清单内：%s' % p['target'])
            return 2

    if not args.apply:
        print('\n预演模式，未改动任何文件。加 --apply 执行。')
        return 0

    stamp = time.strftime('%Y%m%d-%H%M%S')
    quarantine = os.path.join(os.path.dirname(font_dir), '_removed_' + stamp)
    manifest = {'dir': font_dir, 'time': stamp, 'renamed': [], 'removed': []}

    if removed:
        os.makedirs(quarantine, exist_ok=True)
        for f, (keep, why) in sorted(removed.items()):
            src = os.path.join(font_dir, f)
            dst = os.path.join(quarantine, f)
            shutil.move(src, dst)
            manifest['removed'].append({'file': f, 'kept': keep, 'reason': why,
                                        'moved_to': dst, 'sha256': sha256_file(dst)})
            print('移动 %s -> %s' % (f, quarantine))

    # 两阶段改名，避免目标名恰好是另一个待改名文件
    tmp = []
    for i, p in enumerate(renames):
        tmp_name = '__tmp_rename_%03d%s' % (i, os.path.splitext(p['file'])[1])
        os.rename(os.path.join(font_dir, p['file']), os.path.join(font_dir, tmp_name))
        tmp.append((tmp_name, p))
    for tmp_name, p in tmp:
        os.rename(os.path.join(font_dir, tmp_name), os.path.join(font_dir, p['target']))
        manifest['renamed'].append({'from': p['file'], 'to': p['target'], 'sha256': p['sha256']})
        print('改名 %s -> %s' % (p['file'], p['target']))

    mpath = os.path.join(os.path.dirname(font_dir), 'fontlib_manifest_%s.json' % stamp)
    with open(mpath, 'w', encoding='utf-8') as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=1)
    print('\n清单：%s' % mpath)
    return 0


if __name__ == '__main__':
    sys.exit(main())
