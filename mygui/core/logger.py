from datetime import datetime
from pathlib import Path
import os
from xml.sax.saxutils import escape
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# ============================================================================
# LOGGER UTILITY
# ============================================================================

class Logger:
    def __init__(self, log_file=None):
        self.log_file = log_file
        self.logs = []

    def log(self, message, error=False):
        timestamp = datetime.now().strftime("%H:%M:%S")
        log_entry = f"[{timestamp}] {message}"
        self.logs.append({"text": log_entry, "error": error})
        
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(log_entry + "\n")
            except Exception:
                pass


    def get_logs(self):
        return self.logs

    def clear(self):
        self.logs = []
        
_PDF_UNICODE_FONTS = None


def _get_pdf_unicode_fonts():
    """Register available TrueType fonts and return their Unicode cmaps."""
    global _PDF_UNICODE_FONTS
    if _PDF_UNICODE_FONTS is not None:
        return _PDF_UNICODE_FONTS

    candidates = []
    windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates.extend((
        ("Arial", windows_fonts / "arial.ttf"),
        ("SegoeUI", windows_fonts / "segoeui.ttf"),
        ("SegoeUISymbol", windows_fonts / "seguisym.ttf"),
        ("SegoeUIEmoji", windows_fonts / "seguiemj.ttf"),
        ("SimSun", windows_fonts / "simsun.ttc"),
    ))
    # ReportLab ships Vera, giving non-Windows builds a Unicode-capable fallback.
    try:
        import reportlab
        candidates.append((
            "VeraUnicode", Path(reportlab.__file__).parent / "fonts" / "Vera.ttf",
        ))
    except Exception:
        pass

    fonts = []
    for name, font_path in candidates:
        if not font_path.is_file():
            continue
        try:
            if name == "SimSun":
                font = TTFont(name, str(font_path), subfontIndex=0)
            else:
                font = TTFont(name, str(font_path))
            pdfmetrics.registerFont(font)
            fonts.append((name, font.face.charToGlyph))
        except Exception:
            continue

    _PDF_UNICODE_FONTS = fonts
    return fonts


def _pdf_unicode_markup(value, fonts):
    """Escape text and use a registered font that contains each character."""
    runs = []
    current_font = None
    current_text = []
    for char in str(value):
        codepoint = ord(char)
        if codepoint < 32 and char not in "\t\n\r":
            char = " "
            codepoint = ord(char)
        font_name = next(
            (name for name, cmap in fonts if cmap.get(codepoint)), None,
        )
        if font_name != current_font:
            if current_text:
                escaped = escape("".join(current_text))
                runs.append(
                    f'<font name="{current_font}">{escaped}</font>'
                    if current_font else escaped
                )
            current_font = font_name
            current_text = []
        current_text.append(char)
    if current_text:
        escaped = escape("".join(current_text))
        runs.append(
            f'<font name="{current_font}">{escaped}</font>'
            if current_font else escaped
        )
    return "".join(runs)


def export_logs_to_pdf(log_entries, pdf_path: Path):
    pdf_path = Path(pdf_path)
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    unicode_fonts = _get_pdf_unicode_fonts()
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(pdf_path), pagesize=A4)
    story = []

    title_style = styles["Title"]
    if unicode_fonts:
        title_style.fontName = unicode_fonts[0][0]
    title_markup = _pdf_unicode_markup("HAL Connection Logs", unicode_fonts)
    story.append(Paragraph(f"<b>{title_markup}</b>", title_style))
    story.append(Spacer(1, 12))
    
    if not log_entries:
        story.append(Paragraph("No logs available.", styles["Normal"]))

    

    for entry in log_entries:
        color = "red" if entry["error"] else "black"
        text_style = styles["Normal"]
        markup = _pdf_unicode_markup(entry["text"], unicode_fonts)
        story.append(Paragraph(f"<font color='{color}'>{markup}</font>", text_style))
        story.append(Spacer(1, 6))

    doc.build(story)
