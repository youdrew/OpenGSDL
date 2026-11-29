# -*- coding: utf-8 -*-
"""极简 xlsx 读取（纯 stdlib，NeuroMap venv 无 openpyxl）。

只实现我们需要的子集：shared strings / inline strings / 数字 / 稀疏单元格。
用法:
    from vector_atlas.xlsx_reader import read_sheet_dicts
    fields, rows = read_sheet_dicts(path, '区域类型')
    # fields: 字段名列表（第 2 行，row1）；rows: [{field: value}] 数据行（跳过表头 3 行）
表头约定（Sunshine/HexTool 设计表）：row0 中文名，row1 英文字段名，row2 类型，row3+ 数据。
"""
import re
import zipfile
import xml.etree.ElementTree as ET

NS_MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
NS_R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'


def _norm_target(t):
    """rels target 可能是 'worksheets/sheet1.xml' 或 '/xl/worksheets/sheet1.xml'。"""
    t = t.lstrip('/')
    if not t.startswith('xl/'):
        t = 'xl/' + t
    return t


def sheet_map(path):
    """返回 {sheet_name: zip 内路径}。"""
    with zipfile.ZipFile(path) as zf:
        wb = ET.fromstring(zf.read('xl/workbook.xml'))
        rels = ET.fromstring(zf.read('xl/_rels/workbook.xml.rels'))
        rid2target = {r.get('Id'): _norm_target(r.get('Target')) for r in rels}
        out = {}
        for s in wb.iter(NS_MAIN + 'sheet'):
            out[s.get('name')] = rid2target[s.get(NS_R + 'id')]
        return out


def _load_shared_strings(zf):
    try:
        root = ET.fromstring(zf.read('xl/sharedStrings.xml'))
    except KeyError:
        return []
    return [''.join(t.text or '' for t in si.iter(NS_MAIN + 't')) for si in root.iter(NS_MAIN + 'si')]


def _col_idx(ref):
    m = re.match(r'([A-Z]+)', ref)
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def read_sheet_rows(path, sheet_name):
    """返回 [[cell0, cell1, ...], ...]，每行按列号对齐，空单元为 ''。只含非空行。"""
    with zipfile.ZipFile(path) as zf:
        sheets = sheet_map(path)
        if sheet_name not in sheets:
            raise KeyError('sheet %r not found in %s (have: %s)' % (sheet_name, path, list(sheets)))
        shared = _load_shared_strings(zf)
        root = ET.fromstring(zf.read(sheets[sheet_name]))
    rows = []
    for row in root.iter(NS_MAIN + 'row'):
        vals = {}
        for c in row.iter(NS_MAIN + 'c'):
            idx = _col_idx(c.get('r', ''))
            t = c.get('t')
            v = c.find(NS_MAIN + 'v')
            if t == 's':
                vals[idx] = shared[int(v.text)] if v is not None and v.text else ''
            elif t == 'inlineStr':
                is_el = c.find(NS_MAIN + 'is')
                vals[idx] = ''.join(x.text or '' for x in is_el.iter(NS_MAIN + 't')) if is_el is not None else ''
            else:
                vals[idx] = v.text if v is not None else ''
        if vals:
            rows.append([vals.get(i, '') for i in range(max(vals) + 1)])
    return rows


def read_sheet_dicts(path, sheet_name, header_row=None, data_start=None, markers=('id',)):
    """按表头约定读出 (字段名列表, [dict 行])。dict 值保持字符串，调用方自行转型。

    表头行自动检测：在前 8 行里找「包含任一 markers 字段名」的行作为英文字段名行，
    其下一行视为类型行，再往下是数据。这样兼容两种布局：
      - 无 TRANSLATE 行：row0 中文 / row1 英文 / row2 类型 / row3+ 数据
      - 有 TRANSLATE 行：row0 TRANSLATE / row1 中文 / row2 英文 / row3 类型 / row4+ 数据
    """
    rows = read_sheet_rows(path, sheet_name)
    if header_row is None:
        header_row = -1
        for i, r in enumerate(rows[:8]):
            cells = {str(c).strip() for c in r}
            if any(m in cells for m in markers):
                header_row = i
                break
        if header_row < 0:
            return [], []
    if data_start is None:
        data_start = header_row + 2
    if len(rows) <= data_start:
        return [], []
    fields = [str(f).strip() for f in rows[header_row]]
    out = []
    for r in rows[data_start:]:
        d = {}
        for i, f in enumerate(fields):
            if f:
                d[f] = r[i] if i < len(r) else ''
        out.append(d)
    return fields, out
