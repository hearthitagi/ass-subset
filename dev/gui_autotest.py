# -*- coding: utf-8 -*-
"""GUI 自动回归：注入自动点击逻辑到副本，验证 开始→线程→队列→结果表 全链路。"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(HERE, 'ass_subset.py')
DST = os.path.join(HERE, '_gui_autotest.py')
IN_DIR = os.path.join(HERE, 'test_gui_in')
OUT_DIR = os.path.join(HERE, 'test_gui_out')

TEMPLATE = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},26,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,测试字幕ABC·123
"""

os.makedirs(IN_DIR, exist_ok=True)
os.makedirs(OUT_DIR, exist_ok=True)
for name in os.listdir(OUT_DIR):
    os.remove(os.path.join(OUT_DIR, name))

inputs = []
for i, font in enumerate(['华康少女文字W3', '华康少女文字W3P']):
    path = os.path.join(IN_DIR, 'case%d.ass' % i)
    with open(path, 'w', encoding='utf-8') as fh:
        fh.write(TEMPLATE.format(font=font))
    inputs.append(path)

source = open(SRC, encoding='utf-8').read()
inject = '''
    if os.environ.get('ASS_AUTOTEST'):
        def _auto_start():
            var_input.set(os.environ['ASS_AUTOTEST_IN'])
            var_output.set(os.environ['ASS_AUTOTEST_OUT'])
            font_dirs[:] = [r'D:\\fonts']
            font_list.delete(0, 'end')
            font_list.insert('end', r'D:\\fonts')
            start()
        def _dump():
            with open(os.path.join(os.environ['ASS_AUTOTEST_OUT'], '_gui_log.txt'),
                      'w', encoding='utf-8') as fh:
                fh.write('status: ' + var_status.get() + '\\n')
                fh.write(log_text.get('1.0', 'end'))
            root.destroy()
        root.after(500, _auto_start)
        root.after(12000, _dump)
    root.mainloop()
'''
if '    root.mainloop()' not in source:
    raise SystemExit('未找到 root.mainloop()')
patched = source.replace('    root.mainloop()', inject, 1)
open(DST, 'w', encoding='utf-8').write(patched)

env = dict(os.environ)
env['ASS_AUTOTEST'] = '1'
env['ASS_AUTOTEST_IN'] = ';'.join(inputs)
env['ASS_AUTOTEST_OUT'] = OUT_DIR
env['PYTHONIOENCODING'] = 'utf-8'

proc = subprocess.run([sys.executable, DST], capture_output=True, text=True,
                      encoding='utf-8', env=env, timeout=60)
print('exit', proc.returncode)
print('--- stderr ---')
print(proc.stderr[-3000:] or '（空）')
print('--- 产物 ---')
for name in sorted(os.listdir(OUT_DIR)):
    print(' ', name, os.path.getsize(os.path.join(OUT_DIR, name)))
log_path = os.path.join(OUT_DIR, '_gui_log.txt')
if os.path.exists(log_path):
    print('--- GUI 日志 ---')
    print(open(log_path, encoding='utf-8').read()[-1500:])
os.remove(DST)
