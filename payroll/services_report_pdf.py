"""Payroll report rendering — one report spec, two outputs (PDF and print HTML).

Payroll reports used to download as .xlsx. They are finished, signed-off
documents rather than working datasets, so they are now issued as locked PDFs
(and a browser print view), matching how the payslip has always worked.

The important design point is that a report is described *once*, as a
``ReportSpec``, and both renderers consume that same spec:

    spec = ReportSpec(title=..., blocks=[Block(columns=[...], rows=[...])])
    build_pdf(spec)      -> encrypted, permission-locked PDF bytes
    report_print.html    -> the same spec rendered for the browser's print

A single spec is what keeps the printed page and the downloaded PDF honest
about each other. Two parallel table definitions would drift the first time a
column was added, and nobody would notice, because nobody opens both.

On "not editable": the PDF is encrypted with a random owner password and the
modify/copy/annotate permission bits cleared, which is the standard mechanism
and is honoured by Acrobat, Chrome, Edge, Preview and the other mainstream
readers. It is a permissions flag, not a cryptographic guarantee against a
determined user with a dedicated tool -- it stops ordinary editing and casual
tampering, which is the actual requirement here.
"""

from __future__ import annotations

import io
import os
from dataclasses import dataclass, field

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.pdfencrypt import StandardEncryption
from reportlab.platypus import (
    BaseDocTemplate, Frame, PageTemplate, Paragraph, Spacer, Table, TableStyle,
)

# ── Palette (mirrors the dashboard's purple theme) ──────────────────────
PURPLE = colors.HexColor('#5B21B6')
BLUE = colors.HexColor('#1E40AF')
GREEN = colors.HexColor('#065F46')
RED = colors.HexColor('#991B1B')
GREY_LINE = colors.HexColor('#CBD5E1')
ZEBRA = colors.HexColor('#F8FAFC')
TOTAL_BG = colors.HexColor('#EDE9FE')
PAID_BG = colors.HexColor('#D1FAE5')
NEG_BG = colors.HexColor('#FEE2E2')
MUTED = colors.HexColor('#64748B')

_ACCENTS = {'purple': PURPLE, 'blue': BLUE, 'green': GREEN, 'red': RED}


# Permission bits (PDF spec, 1-indexed) that ReportLab's four flags do not
# reach. It clears modify/copy/annotate but leaves the "higher bits" all set,
# which would still let a reader fill form fields or insert, delete and rotate
# pages -- editing by another name for a document meant to be final.
_FILL_FORMS = 1 << 8      # bit 9
_ASSEMBLE = 1 << 10       # bit 11


class _LockedEncryption(StandardEncryption):
    """Standard encryption with page-assembly and form-fill also denied.

    Bit 12 (high-resolution printing) is deliberately left on: these reports
    are meant to be printed, just not altered.
    """

    def permissionBits(self):
        return super().permissionBits() & ~(_FILL_FORMS | _ASSEMBLE)


# ── Spec model ──────────────────────────────────────────────────────────

@dataclass
class Col:
    """One column. ``kind`` drives alignment and number formatting.

    ``weight`` is a relative width hint, not an absolute size -- the renderer
    normalises the weights across whatever page width it ends up choosing, so
    a spec never has to know the paper size.
    """
    label: str
    kind: str = 'text'      # 'text' | 'num' | 'int'
    weight: float = 1.0

    @property
    def align(self):
        return 'right' if self.kind in ('num', 'int') else 'left'


class Cell:
    """A rendered value plus the flags that tint it.

    ``display`` is computed once here so the PDF renderer and the Django
    template show byte-identical text -- formatting a number in two places is
    exactly the kind of drift this module exists to prevent.
    """
    __slots__ = ('value', 'kind', 'neg', 'display')

    def __init__(self, value, kind='text', neg=False):
        self.value = value
        self.kind = kind
        self.neg = bool(neg)
        self.display = _fmt(value, kind)

    @property
    def is_num(self):
        return self.kind in ('num', 'int')


def _fmt(value, kind):
    if value is None or value == '':
        return ''
    if kind == 'num':
        try:
            return f'{float(value):,.2f}'
        except (TypeError, ValueError):
            return str(value)
    if kind == 'int':
        try:
            return f'{int(value):,}'
        except (TypeError, ValueError):
            return str(value)
    return str(value)


class Row:
    __slots__ = ('cells', 'paid')

    def __init__(self, cells, paid=False):
        self.cells = cells
        self.paid = bool(paid)


@dataclass
class Block:
    """A heading plus one table. A report may hold several (the Summary tab
    has a section breakdown above the per-employee table)."""
    columns: list
    rows: list = field(default_factory=list)
    heading: str = ''
    total_row: list = None      # list[Cell] or None
    accent: str = 'purple'
    note: str = ''

    @property
    def empty(self):
        return not self.rows


@dataclass
class ReportSpec:
    title: str
    subtitle: str = ''
    blocks: list = field(default_factory=list)
    filename_stem: str = 'payroll_report'
    generated_by: str = ''
    generated_at: str = ''
    # Sign-off boxes drawn under the last block (e.g. "Prepared by" /
    # "Approved by" / "Received by" on a settlement voucher). A voucher is
    # signed on paper, so the ruled lines belong in the document itself.
    signatures: list = field(default_factory=list)
    # Vouchers and other narrow, few-column documents read better upright;
    # the wide payroll tables stay landscape.
    portrait: bool = False


# ── Row-building helpers (used by the view when assembling a spec) ───────

def text(v):
    return Cell('' if v is None else v, 'text')


def num(v, neg=False):
    """A money cell. ``neg=True`` tints it only when there is actually an
    amount, so a zero deduction is not flagged red."""
    try:
        f = float(v or 0)
    except (TypeError, ValueError):
        f = 0.0
    return Cell(f, 'num', neg=(neg and f > 0))


def integer(v):
    return Cell(v if v not in (None, '') else 0, 'int')


def blank():
    return Cell('', 'text')


# ── PDF renderer ────────────────────────────────────────────────────────

def _page_geometry(max_cols):
    """Pick paper and type size from the widest table in the report.

    Wide payroll tables (the deductions ledger, or performance with one column
    per bank) do not fit A4 at a readable size, so they step up to A3 rather
    than being squeezed until the figures collide.
    """
    if max_cols <= 10:
        return landscape(A4), 7.5, 8.0
    if max_cols <= 14:
        return landscape(A3), 7.5, 8.0
    if max_cols <= 20:
        return landscape(A3), 6.5, 7.0
    return landscape(A3), 5.5, 6.0


def _styles(font_size, header_size):
    base = ParagraphStyle(
        'cell', fontName='Helvetica', fontSize=font_size,
        leading=font_size + 1.6, textColor=colors.HexColor('#1A1A1A'),
    )
    return {
        'cell': base,
        'cell_r': ParagraphStyle('cell_r', parent=base, alignment=TA_RIGHT),
        'cell_c': ParagraphStyle('cell_c', parent=base, alignment=TA_CENTER),
        'hdr': ParagraphStyle(
            'hdr', fontName='Helvetica-Bold', fontSize=header_size,
            leading=header_size + 1.8, textColor=colors.white, alignment=TA_LEFT,
        ),
        'hdr_r': ParagraphStyle(
            'hdr_r', fontName='Helvetica-Bold', fontSize=header_size,
            leading=header_size + 1.8, textColor=colors.white, alignment=TA_RIGHT,
        ),
        'total': ParagraphStyle('total', parent=base, fontName='Helvetica-Bold'),
        'total_r': ParagraphStyle(
            'total_r', parent=base, fontName='Helvetica-Bold', alignment=TA_RIGHT),
        'title': ParagraphStyle(
            'title', fontName='Helvetica-Bold', fontSize=14, leading=17,
            textColor=PURPLE,
        ),
        'subtitle': ParagraphStyle(
            'subtitle', fontName='Helvetica', fontSize=9, leading=12, textColor=MUTED),
        'heading': ParagraphStyle(
            'heading', fontName='Helvetica-Bold', fontSize=10, leading=13,
            textColor=colors.HexColor('#1E293B'), spaceBefore=2, spaceAfter=4),
        'note': ParagraphStyle(
            'note', fontName='Helvetica-Oblique', fontSize=7.5, leading=10, textColor=MUTED),
    }


def _build_table(block, avail_width, st):
    cols = block.columns
    weights = [max(c.weight, 0.35) for c in cols]
    total_w = sum(weights) or 1.0
    widths = [avail_width * (w / total_w) for w in weights]

    header = [
        Paragraph(c.label, st['hdr_r'] if c.align == 'right' else st['hdr'])
        for c in cols
    ]
    data = [header]

    for row in block.rows:
        line = []
        for cell, col in zip(row.cells, cols):
            style = st['cell_r'] if (col.align == 'right' or cell.is_num) else st['cell']
            line.append(Paragraph(_esc(cell.display), style))
        # A short row still has to fill the grid or the table raises.
        while len(line) < len(cols):
            line.append(Paragraph('', st['cell']))
        data.append(line)

    if block.total_row:
        line = []
        for cell, col in zip(block.total_row, cols):
            style = st['total_r'] if (col.align == 'right' or cell.is_num) else st['total']
            line.append(Paragraph(_esc(cell.display), style))
        while len(line) < len(cols):
            line.append(Paragraph('', st['total']))
        data.append(line)

    accent = _ACCENTS.get(block.accent, PURPLE)
    cmds = [
        ('BACKGROUND', (0, 0), (-1, 0), accent),
        ('GRID', (0, 0), (-1, -1), 0.4, GREY_LINE),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ('LEFTPADDING', (0, 0), (-1, -1), 4),
        ('RIGHTPADDING', (0, 0), (-1, -1), 4),
    ]

    # Zebra striping first, then the per-row/per-cell tints paint over it, so a
    # paid row reads as paid regardless of whether it landed on an odd stripe.
    for i, row in enumerate(block.rows, start=1):
        if i % 2 == 0:
            cmds.append(('BACKGROUND', (0, i), (-1, i), ZEBRA))
    for i, row in enumerate(block.rows, start=1):
        if row.paid:
            cmds.append(('BACKGROUND', (0, i), (-1, i), PAID_BG))
        for j, cell in enumerate(row.cells):
            if cell.neg:
                cmds.append(('BACKGROUND', (j, i), (j, i), NEG_BG))

    if block.total_row:
        cmds.append(('BACKGROUND', (0, len(data) - 1), (-1, len(data) - 1), TOTAL_BG))
        cmds.append(('LINEABOVE', (0, len(data) - 1), (-1, len(data) - 1), 0.9, accent))

    t = Table(data, colWidths=widths, repeatRows=1, hAlign='LEFT')
    t.setStyle(TableStyle(cmds))
    return t


def _esc(s):
    return (str(s).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def build_pdf(spec: ReportSpec) -> bytes:
    """Render a spec to encrypted, permission-locked PDF bytes."""
    max_cols = max([len(b.columns) for b in spec.blocks] or [8])
    if spec.portrait:
        pagesize, font_size, header_size = A4, 8.5, 9.0
    else:
        pagesize, font_size, header_size = _page_geometry(max_cols)
    st = _styles(font_size, header_size)

    margin = 10 * mm
    avail_width = pagesize[0] - 2 * margin

    # A random owner password: nobody needs to know it, and it must not be a
    # constant an operator could look up in the source to unlock every report.
    enc = _LockedEncryption(
        userPassword='',
        ownerPassword=os.urandom(16).hex(),
        canPrint=1, canModify=0, canCopy=0, canAnnotate=0,
        strength=128,
    )

    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf, pagesize=pagesize,
        leftMargin=margin, rightMargin=margin,
        topMargin=margin, bottomMargin=14 * mm,
        title=spec.title, author='TCR Payroll', subject=spec.subtitle,
        creator='TCR Attendance & Payroll System',
        encrypt=enc,
    )
    frame = Frame(
        margin, 14 * mm, avail_width,
        pagesize[1] - margin - 14 * mm, id='body',
        leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0,
    )

    def _decorate(canvas, _doc):
        canvas.saveState()
        canvas.setFont('Helvetica', 7)
        canvas.setFillColor(MUTED)
        footer_y = 8 * mm
        left = spec.generated_at and f'Generated {spec.generated_at}' or ''
        if spec.generated_by:
            left = f'{left}  ·  by {spec.generated_by}' if left else f'by {spec.generated_by}'
        if left:
            canvas.drawString(margin, footer_y, left)
        canvas.drawCentredString(
            pagesize[0] / 2.0, footer_y,
            'Locked document — read-only')
        canvas.drawRightString(
            pagesize[0] - margin, footer_y, f'Page {canvas.getPageNumber()}')
        canvas.setStrokeColor(GREY_LINE)
        canvas.setLineWidth(0.4)
        canvas.line(margin, footer_y + 4 * mm, pagesize[0] - margin, footer_y + 4 * mm)
        canvas.restoreState()

    doc.addPageTemplates([PageTemplate(id='main', frames=[frame], onPage=_decorate)])

    story = [Paragraph(_esc(spec.title), st['title'])]
    if spec.subtitle:
        story.append(Paragraph(_esc(spec.subtitle), st['subtitle']))
    story.append(Spacer(1, 6))

    for block in spec.blocks:
        if block.heading:
            story.append(Paragraph(_esc(block.heading), st['heading']))
        if block.empty and not block.total_row:
            story.append(Paragraph('No records for this period.', st['note']))
            story.append(Spacer(1, 8))
            continue
        story.append(_build_table(block, avail_width, st))
        if block.note:
            story.append(Spacer(1, 3))
            story.append(Paragraph(_esc(block.note), st['note']))
        story.append(Spacer(1, 10))

    if spec.signatures:
        story.append(Spacer(1, 14))
        sig_style = ParagraphStyle(
            'sig', fontName='Helvetica-Bold', fontSize=font_size,
            leading=font_size + 2, textColor=colors.HexColor('#1E293B'))
        # Interleave narrow spacer columns so each signatory gets its own rule
        # with a clear gap, rather than one line running the width of the page.
        n = len(spec.signatures)
        gap = 18.0
        sig_width = (avail_width - gap * (n - 1)) / n
        widths, cells, cmds = [], [], [
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 22),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ]
        for i, label in enumerate(spec.signatures):
            if i:
                widths.append(gap)
                cells.append(Paragraph('', sig_style))
            col = len(widths)
            widths.append(sig_width)
            cells.append(Paragraph(_esc(label), sig_style))
            cmds.append(('LINEBELOW', (col, 0), (col, 0), 0.6, colors.HexColor('#475569')))

        sig = Table([cells, [Paragraph('', sig_style) for _ in cells]],
                    colWidths=widths, hAlign='LEFT')
        sig.setStyle(TableStyle(cmds))
        story.append(sig)

    doc.build(story)
    return buf.getvalue()
