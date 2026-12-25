"""仅标准库的极简 .xlsx 写出器：内联字符串 + 数字单元格，供明细导出与离线校验。"""
from __future__ import annotations

import io
import re
import zipfile
from xml.sax.saxutils import escape

_BAD_XML = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _col_letter(n: int) -> str:
    out = ''
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _cell_text(value: object) -> str:
    text = _BAD_XML.sub('', str(value))
    return text[:32767]


def _sheet_xml(rows: list[list]) -> str:
    body: list[str] = []
    for r_idx, row in enumerate(rows, 1):
        cells: list[str] = []
        for c_idx, value in enumerate(row, 1):
            if value is None or value == '':
                continue
            ref = f'{_col_letter(c_idx)}{r_idx}'
            if isinstance(value, bool):
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{"是" if value else "否"}</t></is></c>')
            elif isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}" t="n"><v>{value}</v></c>')
            else:
                text = escape(_cell_text(value))
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>')
        body.append(f'<row r="{r_idx}">' + ''.join(cells) + '</row>')
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData>' + ''.join(body) + '</sheetData></worksheet>')


def _safe_sheet_names(names: list[str]) -> list[str]:
    result: list[str] = []
    for i, name in enumerate(names, 1):
        clean = re.sub(r'[\[\]:*?/\\]', '_', name or f'Sheet{i}')[:31] or f'Sheet{i}'
        base = clean
        n = 2
        while clean in result:
            suffix = f'_{n}'
            clean = base[:31 - len(suffix)] + suffix
            n += 1
        result.append(clean)
    return result


def xlsx_bytes(sheets: list[tuple[str, list[list]]]) -> bytes:
    names = _safe_sheet_names([s[0] for s in sheets])
    n = len(sheets)
    content_types = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                     '<Default Extension="xml" ContentType="application/xml"/>',
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
                     '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>']
    for i in range(1, n + 1):
        content_types.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
                             'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>')
    content_types.append('</Types>')

    workbook_sheets = ''.join(
        f'<sheet name="{escape(names[i - 1])}" sheetId="{i}" r:id="rId{i}"/>' for i in range(1, n + 1))
    workbook = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets>{workbook_sheets}</sheets></workbook>')
    wb_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    for i in range(1, n + 1):
        wb_rels.append(f'<Relationship Id="rId{i}" '
                       f'Target="worksheets/sheet{i}.xml" '
                       'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"/>')
    wb_rels.append(f'<Relationship Id="rId{n + 1}" Target="styles.xml" '
                   'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"/>')
    wb_rels.append('</Relationships>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Target="xl/workbook.xml" '
                 'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
                 '</Relationships>')
    styles = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
              '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
              '<fills count="2"><fill><patternFill patternType="none"/></fill>'
              '<fill><patternFill patternType="gray125"/></fill></fills>'
              '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
              '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
              '</styleSheet>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('[Content_Types].xml', ''.join(content_types))
        zf.writestr('_rels/.rels', root_rels)
        zf.writestr('xl/workbook.xml', workbook)
        zf.writestr('xl/_rels/workbook.xml.rels', ''.join(wb_rels))
        zf.writestr('xl/styles.xml', styles)
        for i, (_, rows) in enumerate(sheets, 1):
            zf.writestr(f'xl/worksheets/sheet{i}.xml', _sheet_xml(rows))
    return out.getvalue()


def write_xlsx(path, sheets: list[tuple[str, list[list]]]) -> None:
    with open(path, 'wb') as fh:
        fh.write(xlsx_bytes(sheets))
