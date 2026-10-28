"""把 content.py 里的内容填进 templates/ 下的五个官方模板，输出到当前目录。
格式沿用模板：标题方正小标宋，一级标题黑体，二级标题楷体，正文仿宋_GB2312 三号、首行缩进 2 字。
"""
import copy
import re
import sys
from pathlib import Path

import docx
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, Twips
from docx.table import Table
from docx.text.paragraph import Paragraph

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import content as C  # noqa: E402

TPL = HERE / "templates"
FANGSONG, HEITI, KAITI, SONG = "仿宋_GB2312", "黑体", "楷体_GB2312", "宋体"
TEXT_WIDTH_TWIPS = 8840  # A4 减去模板左右页边距


# ---------------------------------------------------------------- 通用小工具
def set_font(run, font, size=None, bold=None, underline=None):
    if size:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if underline is not None:
        run.font.underline = underline
    rpr = run._r.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    for attr in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
        rfonts.set(qn(attr), font)


def add_text(par, text, font, size, bold_font=None):
    """往段落里写文字，**…** 之间的部分加粗。"""
    for part in re.split(r"(\*\*.+?\*\*)", text):
        if not part:
            continue
        if part.startswith("**"):
            set_font(par.add_run(part[2:-2]), bold_font or font, size, bold=True)
        else:
            set_font(par.add_run(part), font, size)


def insert_after(anchor_el, ppr=None):
    """在某个元素（段落或表格）后面插入一个空段落，可选复制段落格式。"""
    p = OxmlElement("w:p")
    anchor_el.addnext(p)
    if ppr is not None:
        p.insert(0, copy.deepcopy(ppr))
    return Paragraph(p, None)


def remove(par):
    par._p.getparent().remove(par._p)


def clear_runs(par):
    for r in list(par._p):
        if r.tag != qn("w:pPr"):
            par._p.remove(r)


def body_ppr(src_ppr, space_before=False):
    """以模板段落的格式为基础（固定行距等），去掉缩进、对齐和段前距，生成正文段落格式。"""
    ppr = copy.deepcopy(src_ppr)
    for el in ppr.findall(qn("w:keepNext")):  # 标题的“与下段同页”不能传给正文，否则全文连成一块
        ppr.remove(el)
    for tag in ("w:spacing", "w:ind", "w:jc"):
        for el in ppr.findall(qn(tag)):
            if tag == "w:spacing":
                # 保留固定行距，去掉段前距
                if not space_before:
                    for a in ("w:before", "w:beforeLines", "w:beforeAutospacing"):
                        el.attrib.pop(qn(a), None)
            else:
                ppr.remove(el)
    return ppr


def new_body_par(anchor_el, src_ppr, first_line=True, space_before=False, center=False):
    p = insert_after(anchor_el, body_ppr(src_ppr, space_before))
    if first_line:
        p.paragraph_format.first_line_indent = Pt(32)  # 三号字 2 个字符
    if center:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    return p


def set_cell_border(table):
    tblpr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "6")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "000000")
        borders.append(el)
    # tblPr 里的元素有固定顺序：边框必须放在 shd / tblLayout / tblCellMar / tblLook 之前
    later = [tblpr.find(qn(t)) for t in ("w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook", "w:tblCaption")]
    later = [el for el in later if el is not None]
    if later:
        later[0].addprevious(borders)
    else:
        tblpr.append(borders)


def build_table(doc, anchor_el, header, rows, ratios):
    """在 anchor_el 后插入一个带边框的表格，返回表格元素。"""
    table = doc.add_table(rows=1 + len(rows), cols=len(header))
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    set_cell_border(table)
    total = sum(ratios)
    widths = [int(TEXT_WIDTH_TWIPS * r / total) for r in ratios]
    grid = table._tbl.tblGrid
    for gc, w in zip(grid.findall(qn("w:gridCol")), widths):
        gc.set(qn("w:w"), str(w))
    for ri, values in enumerate([header] + rows):
        trpr = table.rows[ri]._tr.get_or_add_trPr()
        trpr.append(OxmlElement("w:cantSplit"))  # 行不跨页拆开
        if ri == 0:
            trpr.append(OxmlElement("w:tblHeader"))  # 跨页时重复表头
        for ci, value in enumerate(values):
            cell = table.rows[ri].cells[ci]
            cell.width = Twips(widths[ci])
            par = cell.paragraphs[0]
            par.paragraph_format.space_before = Pt(2)
            par.paragraph_format.space_after = Pt(2)
            par.paragraph_format.line_spacing = 1.15
            if ri == 0:
                par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                set_font(par.add_run(value), HEITI, 12)
            else:
                if len(value) <= 8:
                    par.alignment = WD_ALIGN_PARAGRAPH.CENTER
                set_font(par.add_run(value), FANGSONG, 12)
    tbl = table._tbl
    anchor_el.addnext(tbl)  # 从文末移到指定位置
    return tbl


# ---------------------------------------------------------------- 课题研究报告 / 作品设计说明
def fill_report(template, out, title, name, keywords, sections, refs):
    doc = docx.Document(TPL / template)
    pars = doc.paragraphs
    body_src = pars[9]._p.pPr  # 模板里“一、…”段落的格式：首行缩进、固定行距

    # 标题去掉“（模版）”
    pars[0].runs[0].text = title
    # 删除给申报人看的红字提示和“正文包括以下四个部分”这句说明
    hint, hint_blank, intro_line = pars[2], pars[3], pars[8]
    # 名称
    clear_runs(pars[4])
    set_font(pars[4].add_run(name), "方正小标宋简体", 16)
    # 关键词
    pars[6].runs[1].text = keywords

    for heading_par in [p for p in pars if p.text in sections]:
        blocks = sections[heading_par.text]
        set_font(heading_par.runs[0], HEITI, 16)  # 一级标题改黑体
        heading_par.paragraph_format.keep_with_next = True  # 标题不单独留在页尾
        anchor = heading_par._p
        for block in blocks:
            kind = block[0]
            if kind == "h2":
                p = new_body_par(anchor, body_src, space_before=True)
                add_text(p, block[1], KAITI, 16)
                p.runs[0].font.bold = True
                p.paragraph_format.keep_with_next = True
                anchor = p._p
            elif kind == "p":
                p = new_body_par(anchor, body_src)
                add_text(p, block[1], FANGSONG, 16, bold_font=FANGSONG)
                anchor = p._p
            elif kind == "img":
                # 图片段落用单倍行距：模板正文是固定行距，会把图片裁掉
                _, fname, caption, width_cm = block
                pic = new_body_par(anchor, body_src, first_line=False, center=True)
                pic = Paragraph(pic._p, doc._body)  # 插图需要知道属于哪个文档
                pic.paragraph_format.line_spacing = 1.0
                pic.paragraph_format.space_before = Pt(6)
                pic.paragraph_format.keep_with_next = True
                pic.add_run().add_picture(str(HERE / "images" / fname), width=Cm(width_cm))
                cap = new_body_par(pic._p, body_src, first_line=False, center=True)
                cap.paragraph_format.space_after = Pt(6)
                set_font(cap.add_run(caption), HEITI, 12)
                anchor = cap._p
            elif kind == "table":
                _, caption, header, rows, ratios = block
                cap = new_body_par(anchor, body_src, first_line=False, center=True)
                set_font(cap.add_run(caption), HEITI, 14)
                cap.paragraph_format.keep_with_next = True
                anchor = build_table(doc, cap._p, header, rows, ratios)
                spacer = insert_after(anchor)  # 表格后留一点空隙
                spacer.paragraph_format.space_after = Pt(2)
                anchor = spacer._p

    # 参考文献
    ref_par = [p for p in doc.paragraphs if p.text.startswith("参考文献")][0]
    ref_par.runs[1].text = ""
    ref_par.paragraph_format.keep_with_next = True
    anchor = ref_par._p
    for ref in refs:
        p = new_body_par(anchor, body_src, first_line=False)
        p.paragraph_format.left_indent = Twips(420)  # 悬挂缩进，序号后面的文字对齐
        p.paragraph_format.first_line_indent = Twips(-420)
        p.paragraph_format.line_spacing = Pt(20)
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT  # 两端对齐会把含长网址的条目拉出很大字距
        set_font(p.add_run(ref), FANGSONG, 12)
        anchor = p._p

    for p in (hint, hint_blank, intro_line):
        remove(p)
    doc.save(HERE / out)


# ---------------------------------------------------------------- 项目申报表
def fill_application(out):
    doc = docx.Document(TPL / "项目申报表.docx")
    pars = doc.paragraphs
    # 组别：初中组
    runs = pars[4].runs
    assert runs[6].text == "初中组"
    runs[5].text = "☑"
    # 申报项目：创新创意
    run = pars[6].runs[2]
    assert "创新创意" in run.text
    run.text = run.text.replace("□创新创意", "☑创新创意")

    table = doc.tables[0]
    name_cell = table.rows[7].cells[1]
    set_font(name_cell.paragraphs[0].add_run(C.PROJECT), FANGSONG, 12)

    intro_cell = table.rows[8].cells[0]
    p = intro_cell.paragraphs[1]
    p.paragraph_format.first_line_indent = Pt(24)
    set_font(p.add_run(C.APPLICATION_INTRO), FANGSONG, 12)
    for extra in intro_cell.paragraphs[3:]:
        remove(extra)
    doc.save(HERE / out)


# ---------------------------------------------------------------- 查新 / 查重 共用
def cell_content_par(cell, ref_par, text, indent=True, bold=False, size=12):
    """在单元格末尾加一个正文段落，沿用 ref_par 的行距。"""
    p = cell.add_paragraph()
    spacing = ref_par._p.pPr.find(qn("w:spacing")) if ref_par._p.pPr is not None else None
    if spacing is not None:
        p._p.get_or_add_pPr().append(copy.deepcopy(spacing))
    if indent:
        p.paragraph_format.first_line_indent = Pt(size * 2)
    p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    set_font(p.add_run(text), FANGSONG, size, bold=bold or None)
    return p


def keep_first(cell, n=1):
    for p in cell.paragraphs[n:]:
        remove(p)


def fill_cover_name(doc):
    """封面“项目名称：____”下划线里写项目名，保持下划线长度大致不变；去掉封面上的“（模版）”。"""
    for p in doc.paragraphs:
        if p.text.strip() == "（模版）":
            clear_runs(p)
    par = [p for p in doc.paragraphs if p.text.startswith("项目名称：")][0]
    runs = par.runs
    runs[1].text = "  " + C.PROJECT
    runs[2].text = " " * max(4, 29 - 2 * len(C.PROJECT))


def tick_option(par, text):
    """把列表里带 □ 编号的一项改成 ☑（去掉编号，手动画勾，缩进对齐）。"""
    ppr = par._p.pPr
    numpr = ppr.find(qn("w:numPr"))
    if numpr is not None:
        ppr.remove(numpr)
    par.paragraph_format.left_indent = Twips(760)  # 和 □ 编号列表的缩进一致
    par.paragraph_format.first_line_indent = Twips(-360)
    clear_runs(par)
    set_font(par.add_run("☑"), SONG)
    par.add_run("\t")
    set_font(par.add_run(text), FANGSONG)


def fill_novelty(out):
    doc = docx.Document(TPL / "项目查新报告（模版）.docx")
    fill_cover_name(doc)
    t = doc.tables[0]
    rows = t.rows

    # 查新项目名称
    p = rows[0].cells[1].paragraphs[0]
    clear_runs(p)
    set_font(p.add_run(C.PROJECT), FANGSONG, 12)

    # 一、概况；二、查新点
    for ri, paras in ((1, C.NOVELTY_OVERVIEW), (2, C.NOVELTY_POINTS)):
        cell = rows[ri].cells[0]
        ref = cell.paragraphs[1]
        keep_first(cell)
        for text in paras:
            cell_content_par(cell, ref, text, indent=ri == 1)

    # 三、检索范围：勾选“其他”，填检索词
    cell = rows[3].cells[0]
    other = [p for p in cell.paragraphs if p.text.startswith("其他")][0]
    tick_option(other, C.NOVELTY_OTHER_SOURCE)
    numbered = [p for p in cell.paragraphs if re.fullmatch(r"\d\.", p.text.strip())]
    for p, kw in zip(numbered, C.NOVELTY_KEYWORDS):
        p.runs[0].text = kw

    # 四、检索结果
    cell = rows[4].cells[0]
    ref = cell.paragraphs[1]
    ref.runs[1].text = f"（{len(C.NOVELTY_DOCS)}"
    keep_first(cell, 2)
    for i, d in enumerate(C.NOVELTY_DOCS, 1):
        cell_content_par(cell, ref, f"{i}．[题名] {d['title']}", indent=False, bold=True)
        cell_content_par(cell, ref, f"[作者] {d['authors']}", indent=False)
        cell_content_par(cell, ref, f"[来源] {d['source']}", indent=False)
        cell_content_par(cell, ref, f"[摘要] {d['abstract']}", indent=False)

    # 五、查新结论
    cell = rows[5].cells[0]
    ref = cell.paragraphs[1]
    keep_first(cell, 2)
    for i, d in enumerate(C.NOVELTY_DOCS, 1):
        cell_content_par(cell, ref, f"文献{i}：{d['compare']}", indent=False)
    cell_content_par(cell, ref, f"综上所述，国内外在{C.NOVELTY_SUMMARY_FIELD}方面已有相关研究报道，但本项目的研究特点是：")
    for f in C.NOVELTY_FEATURES:
        cell_content_par(cell, ref, f)
    cell_content_par(cell, ref, f"在本次检索范围内，未见与本项目相同的报道。本项目“{C.PROJECT}”具有新颖性。")

    # 六、附件清单
    cell = rows[6].cells[0]
    ref = cell.paragraphs[0]
    keep_first(cell)
    for i, d in enumerate(C.NOVELTY_DOCS, 1):
        cell_content_par(cell, ref, f"附件{i}：{d['title']}，{d['authors']}，{d['source']}。", indent=False)

    # 七、备注
    cell = rows[7].cells[0]
    keep_first(cell)
    for text in C.NOVELTY_REMARKS:
        cell_content_par(cell, ref, text, indent=False)
    doc.save(HERE / out)


def replace_text_keep_format(par, text):
    """整段换成新文字，沿用第一个 run 的字体字号（去掉下划线）。"""
    first = par.runs[0]._r
    rpr = copy.deepcopy(first.rPr) if first.rPr is not None else None
    clear_runs(par)
    run = par.add_run(text)
    if rpr is not None:
        for u in rpr.findall(qn("w:u")):
            rpr.remove(u)
        run._r.insert(0, rpr)


def find_par(cell, prefix):
    return [p for p in cell.paragraphs if p.text.strip().startswith(prefix)][0]


def fill_dupcheck(out):
    doc = docx.Document(TPL / "项目查重报告（模版）.docx")
    fill_cover_name(doc)
    # 封面完成日期（查重检测日期）
    date_par = [p for p in doc.paragraphs if p.text.startswith("完成日期：")][0]
    date_par.runs[1].text = "  " + C.DUPCHECK_DATE
    for r in date_par.runs[2:]:
        r.text = ""
    date_par.runs[2].text = " " * 8

    rows = doc.tables[0].rows
    p = rows[0].cells[1].paragraphs[0]
    clear_runs(p)
    set_font(p.add_run(C.DUPCHECK_TEXT_NAME), FANGSONG, 12)

    replace_text_keep_format(find_par(rows[1].cells[0], "文本总相似比"), C.DUPCHECK_OVERALL)
    tick_option(find_par(rows[2].cells[0], "中国知网"), C.DUPCHECK_SOFTWARE)
    tick_option(find_par(rows[3].cells[0], "中国学术期刊网"), "中国学术期刊网")
    tick_option(find_par(rows[3].cells[0], "其他"), C.DUPCHECK_SCOPE_OTHER)
    replace_text_keep_format(find_par(rows[4].cells[0], "共"), C.DUPCHECK_SIMILAR)

    # 五、附件清单：先列两条附件说明，再放两张报告单首页截图（各带图题）
    cell = rows[5].cells[0]
    ref = cell.paragraphs[0]
    keep_first(cell)
    for text in C.DUPCHECK_ATTACHMENTS:
        cell_content_par(cell, ref, text, indent=False, size=10.5)
    for fname, caption in C.DUPCHECK_SCREENSHOTS:
        pic = cell.add_paragraph()
        pic.alignment = WD_ALIGN_PARAGRAPH.CENTER
        pic.paragraph_format.line_spacing = 1.0  # 单倍行距，固定行距会把图片裁掉
        pic.paragraph_format.space_before = Pt(6)
        pic.paragraph_format.keep_with_next = True
        pic.add_run().add_picture(str(HERE / "images" / fname), width=Cm(14))
        cap = cell.add_paragraph()
        cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
        cap.paragraph_format.space_after = Pt(8)
        set_font(cap.add_run(caption), HEITI, 10.5)

    cell = rows[6].cells[0]
    keep_first(cell)
    for text in C.DUPCHECK_REMARKS:
        cell_content_par(cell, ref, text, indent=False, size=10.5)
    doc.save(HERE / out)


if __name__ == "__main__":
    fill_report("课题研究报告（模版）.docx", "课题研究报告.docx", "课题研究报告",
                C.PROJECT, C.REPORT_KEYWORDS, C.REPORT, C.REPORT_REFS)
    fill_report("作品设计说明（模版）.docx", "作品设计说明.docx", "作品设计说明",
                C.PROJECT, C.DESIGN_KEYWORDS, C.DESIGN, C.DESIGN_REFS)
    fill_novelty("项目查新报告.docx")
    fill_dupcheck("项目查重报告.docx")
    print("done")
