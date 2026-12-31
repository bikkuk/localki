"""Synthetic German Belege for the OCR suite.

Generated, never real. The user's own Belege must not enter this repo (spec §11),
and a generated fixture has ground truth by construction, which a real scan
never does. ``as_scan`` degrades a clean render until it behaves like paper
that went through a flatbed: slight rotation, blur, sensor noise, JPEG.
"""

from __future__ import annotations

import os

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

INVOICE_TRUTH = {
    "rechnungsnummer": "2026-0815",
    "belegdatum": "14.03.2026",
    "netto": "2.350,00",
    "ust_satz": "19",
    "ust_betrag": "446,50",
    "brutto": "2.796,50",
    "lieferant": "Größler & Söhne GmbH",
}

TABLE_ROWS = [
    ("Position", "Menge", "Einzelpreis", "Betrag"),
    ("Beratung", "10", "120,00 €", "1.200,00 €"),
    ("Schulung", "4", "250,00 €", "1.000,00 €"),
    ("Fahrtkosten", "1", "150,00 €", "150,00 €"),
]


def _font(size: int):
    for candidate in (r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\calibri.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(candidate):
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def german_invoice(netto: str = "2.350,00", ust: str = "446,50",
                   brutto: str = "2.796,50", with_table: bool = True) -> Image.Image:
    """A4 at 150 dpi. Umlauts and an eszett in the supplier name on purpose."""
    image = Image.new("RGB", (1240, 1754), "white")
    draw = ImageDraw.Draw(image)
    draw.text((80, 90), "Größler & Söhne GmbH", fill="black", font=_font(38))
    draw.text((80, 140), "Straße der Öfen 12, 80331 München", fill="black", font=_font(22))
    draw.text((80, 260), "RECHNUNG", fill="black", font=_font(34))
    draw.text((80, 320), "Rechnungsnummer: 2026-0815", fill="black", font=_font(24))
    draw.text((80, 356), "Belegdatum: 14.03.2026", fill="black", font=_font(24))
    draw.text((80, 392), "Leistung gemäß Vereinbarung", fill="black", font=_font(24))

    if with_table:
        top = 470
        for row_no, row in enumerate(TABLE_ROWS):
            for x, cell in zip((80, 480, 680, 950), row):
                draw.text((x, top + row_no * 52), cell, fill="black", font=_font(24))
            draw.line((70, top + row_no * 52 - 10, 1160, top + row_no * 52 - 10),
                      fill="black", width=2)
        draw.line((70, top + 4 * 52 - 10, 1160, top + 4 * 52 - 10), fill="black", width=2)
        for x in (70, 470, 670, 940, 1160):
            draw.line((x, top - 10, x, top + 4 * 52 - 10), fill="black", width=2)

    draw.text((700, 760), "Zwischensumme netto:", fill="black", font=_font(24))
    draw.text((980, 760), f"{netto} €", fill="black", font=_font(24))
    draw.text((700, 800), "zzgl. 19 % USt:", fill="black", font=_font(24))
    draw.text((980, 800), f"{ust} €", fill="black", font=_font(24))
    draw.text((700, 844), "Gesamtbetrag:", fill="black", font=_font(26))
    draw.text((980, 844), f"{brutto} €", fill="black", font=_font(26))
    draw.text((80, 1660), "Seite 1 von 1 - Größler & Söhne GmbH", fill="black", font=_font(18))
    return image


def as_scan(image: Image.Image, blur: float = 0.6, quality: int = 72,
            angle: float = 0.4, noise: float = 4.0) -> Image.Image:
    array = np.array(image)
    if blur:
        array = cv2.GaussianBlur(array, (3, 3), blur)
    if angle:
        matrix = cv2.getRotationMatrix2D((array.shape[1] / 2, array.shape[0] / 2), angle, 1.0)
        array = cv2.warpAffine(array, matrix, (array.shape[1], array.shape[0]),
                               borderValue=(255, 255, 255))
    if noise:
        rng = np.random.RandomState(7)
        array = np.clip(
            array.astype(np.int16) + rng.normal(0, noise, array.shape).astype(np.int16),
            0, 255,
        ).astype(np.uint8)
    _, buffer = cv2.imencode(".jpg", array, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    return Image.fromarray(cv2.imdecode(buffer, cv2.IMREAD_COLOR)[:, :, ::-1])


def as_pdf(image: Image.Image, path):
    """Write the render as an image-only PDF — no text layer, like a real scan."""
    image.convert("RGB").save(path, "PDF", resolution=150.0)
    return path
