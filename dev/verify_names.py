# -*- coding: utf-8 -*-
"""校验：D:\\fonts 内每个文件名都是其字体内部名称的一部分。"""
import os
import re
import sys

from fontTools.ttLib import TTFont, TTCollection

FONT_EXTS = ('.ttf', '.otf', '.ttc', '.otc')
NAME_IDS = (1, 4, 6, 16)


def norm(s):
    s = (s or '').strip().lower().replace('@', '')
    return ''.join(c for c in s if not c.isspace() and c not in '_-()（）[]【】')


def main(root):
    bad = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not os.path.isfile(path) or os.path.splitext(name)[1].lower() not in FONT_EXTS:
            continue
        try:
            if name.lower().endswith(('.ttc', '.otc')):
                coll = TTCollection(path, lazy=True)
                fonts = list(coll.fonts)
            else:
                fonts = [TTFont(path, lazy=True)]
        except Exception as exc:
            bad.append((name, '解析失败 %s' % exc))
            continue
        internal = set()
        for f in fonts:
            for rec in f['name'].names:
                if rec.nameID in NAME_IDS:
                    try:
                        internal.add(norm(rec.toUnicode()))
                    except Exception:
                        pass
        stem = norm(os.path.splitext(name)[0])
        parts = [norm(x) for x in re.split(r'\s&\s', os.path.splitext(name)[0])]
        if stem not in internal and not all(p in internal for p in parts):
            bad.append((name, '文件名不是内部名称'))
        fonts[0].close()
    print('检查 %d 个文件，不合规 %d 个' % (
        sum(1 for n in os.listdir(root)
            if os.path.splitext(n)[1].lower() in FONT_EXTS), len(bad)))
    for name, why in bad:
        print('  ', name, why)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else r'D:\fonts'))
