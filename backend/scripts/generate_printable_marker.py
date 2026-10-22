#!/usr/bin/env python3
"""
Generate Largest Possible ArUco Fiducial Marker on US Letter Paper.

Produces:
1. templates/aruco_marker_letter.pdf (Vector PDF ready to print at 100% scale)
2. templates/aruco_marker_letter.png (300 DPI high-resolution raster image)
3. templates/aruco_marker_printable.png (Mirror copy of printable PNG)
4. templates/aruco_marker_0.png (Clean standalone square with quiet zone)

Dictionary: cv2.aruco.DICT_4X4_50
Marker ID : 0
Grid Size : 6x6 (4x4 data + 1-cell black border)
"""

from pathlib import Path
import cv2
import numpy as np
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

# US Letter dimensions
PAGE_W_IN = 8.5
PAGE_H_IN = 11.0
DPI = 300

# 7.75 inches square provides the maximum printable area while guaranteeing
# a safe 0.375" (9.5mm) margin on all sides so home printers never clip the edges.
MARKER_SIZE_IN = 7.75

# ArUco DICT_4X4_50 ID 0 grid (6x6 including black border)
# 0 = Black cell, 1 = White cell
ARUCO_GRID_ID0 = np.array(
    [
        [0, 0, 0, 0, 0, 0],
        [0, 1, 0, 1, 1, 0],
        [0, 0, 1, 0, 1, 0],
        [0, 0, 0, 1, 1, 0],
        [0, 0, 0, 1, 0, 0],
        [0, 0, 0, 0, 0, 0],
    ],
    dtype=int,
)


def generate_pdf(output_path: Path):
    """Generates a crisp, resolution-independent vector PDF."""
    inch = 72.0
    page_w, page_h = letter  # 612 x 792 pt

    marker_pt = MARKER_SIZE_IN * inch  # 558 pt
    x_offset = (page_w - marker_pt) / 2.0  # 27 pt (0.375")

    # Center marker vertically with space for header and footer
    y_offset = (page_h - marker_pt) / 2.0 - 10.0  # ~107 pt from bottom

    c = canvas.Canvas(str(output_path), pagesize=letter)
    c.setTitle("Smart Garage Vision - ArUco Marker ID 0 (Letter)")
    c.setAuthor("Smart Garage Camera Vision")

    # ── Header ─────────────────────────────────────────────────────────────
    header_y = y_offset + marker_pt + 40.0

    c.setFont("Helvetica-Bold", 12)
    c.setFillColor(colors.HexColor("#0f172a"))
    c.drawCentredString(page_w / 2.0, header_y, "▲ THIS EDGE FACES UP (CEILING DIRECTION) ▲")

    c.setFont("Helvetica", 9)
    c.setFillColor(colors.HexColor("#475569"))
    c.drawCentredString(
        page_w / 2.0,
        header_y - 15.0,
        "SMART GARAGE VISION // ARUCO MARKER #0 (DICT_4X4_50) • MAX LETTER SHEET",
    )

    # Orientation indicator arrow
    c.setStrokeColor(colors.HexColor("#0f172a"))
    c.setLineWidth(1.5)
    arrow_cx = page_w / 2.0
    arrow_y = header_y + 14.0
    c.line(arrow_cx - 30, arrow_y, arrow_cx + 30, arrow_y)
    c.line(arrow_cx, arrow_y + 8, arrow_cx - 8, arrow_y)
    c.line(arrow_cx, arrow_y + 8, arrow_cx + 8, arrow_y)

    # ── ArUco Marker Cells (Vector Rectangles) ─────────────────────────────
    cell_pt = marker_pt / 6.0
    c.setFillColor(colors.black)

    for row in range(6):
        for col in range(6):
            if ARUCO_GRID_ID0[row, col] == 0:
                # ArUco bit 0 is black.
                # In PDF coordinate system, y=0 is at bottom.
                # Row 0 is top of the marker.
                cell_x = x_offset + col * cell_pt
                cell_y = y_offset + (5 - row) * cell_pt
                c.rect(cell_x, cell_y, cell_pt, cell_pt, stroke=0, fill=1)

    # ── Footer & Physical Calibration Rulers ───────────────────────────────
    footer_y = y_offset - 25.0

    # 1. Verification Ruler (1-inch and 5-centimeter scale)
    ruler_x = x_offset
    ruler_y = footer_y - 10.0

    c.setStrokeColor(colors.HexColor("#334155"))
    c.setLineWidth(1.0)
    c.line(ruler_x, ruler_y, ruler_x + inch, ruler_y)  # 1 inch line
    c.line(ruler_x, ruler_y - 4, ruler_x, ruler_y + 4)
    c.line(ruler_x + inch, ruler_y - 4, ruler_x + inch, ruler_y + 4)

    c.setFont("Helvetica-Bold", 8)
    c.setFillColor(colors.HexColor("#334155"))
    c.drawString(ruler_x + inch + 8, ruler_y - 3, "1.0 INCH SCALE (Verify print scale with physical ruler)")

    # 50 mm ruler
    mm_50 = 50.0 * (inch / 25.4)
    ruler2_x = ruler_x + 330
    c.line(ruler2_x, ruler_y, ruler2_x + mm_50, ruler_y)
    c.line(ruler2_x, ruler_y - 4, ruler2_x, ruler_y + 4)
    c.line(ruler2_x + mm_50, ruler_y - 4, ruler2_x + mm_50, ruler_y + 4)
    c.drawString(ruler2_x + mm_50 + 8, ruler_y - 3, "50 MM SCALE")

    # 2. Print & Mounting Instructions
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(colors.HexColor("#0f172a"))
    c.drawCentredString(
        page_w / 2.0,
        footer_y - 38.0,
        "PRINT AT 100% SCALE (DO NOT SELECT 'FIT TO PAGE' / 'SHRINK TO FIT')",
    )

    c.setFont("Helvetica", 8)
    c.setFillColor(colors.HexColor("#64748b"))
    c.drawCentredString(
        page_w / 2.0,
        footer_y - 52.0,
        f"Actual Tag Size: {MARKER_SIZE_IN:.2f}\" x {MARKER_SIZE_IN:.2f}\" (197mm x 197mm) • Grid: 6x6 cells (1.29\"/cell)",
    )
    c.drawCentredString(
        page_w / 2.0,
        footer_y - 65.0,
        "MOUNTING: Mount flat on middle door section (Panel 2 or 3) to clear parked vehicles while preserving 0-100% height tracking.",
    )

    c.save()
    print(f"Generated Vector PDF : {output_path} ({page_w:.0f}x{page_h:.0f} pt)")


def generate_png(output_path: Path):
    """Generates an ultra-high resolution 300 DPI raster PNG (2550 x 3300 px)."""
    width_px = int(PAGE_W_IN * DPI)  # 2550
    height_px = int(PAGE_H_IN * DPI)  # 3300

    img = np.ones((height_px, width_px, 3), dtype=np.uint8) * 255

    marker_px = int(MARKER_SIZE_IN * DPI)  # 2325 px
    x_offset = (width_px - marker_px) // 2  # 112 px
    y_offset = int(1.15 * DPI)  # 345 px

    cell_px = marker_px / 6.0

    # Draw ArUco Cells
    for row in range(6):
        for col in range(6):
            if ARUCO_GRID_ID0[row, col] == 0:
                x0 = int(round(x_offset + col * cell_px))
                y0 = int(round(y_offset + row * cell_px))
                x1 = int(round(x_offset + (col + 1) * cell_px))
                y1 = int(round(y_offset + (row + 1) * cell_px))
                img[y0:y1, x0:x1] = (0, 0, 0)

    # Top Header Text
    font = cv2.FONT_HERSHEY_SIMPLEX
    header_text_1 = "^ THIS EDGE FACES UP (CEILING DIRECTION) ^"
    header_text_2 = "SMART GARAGE VISION // ARUCO MARKER #0 (DICT_4X4_50) - MAX LETTER SHEET"

    cv2.putText(img, header_text_1, (width_px // 2 - 580, y_offset - 80), font, 1.25, (15, 23, 42), 3, cv2.LINE_AA)
    cv2.putText(img, header_text_2, (width_px // 2 - 680, y_offset - 30), font, 0.75, (71, 85, 105), 2, cv2.LINE_AA)

    # Footer Instructions
    footer_y = y_offset + marker_px + 80
    foot_1 = "PRINT AT 100% SCALE (DO NOT SELECT 'FIT TO PAGE' / 'SHRINK TO FIT')"
    foot_2 = f"Actual Tag Size: {MARKER_SIZE_IN:.2f}\" x {MARKER_SIZE_IN:.2f}\" (197mm x 197mm) - 300 DPI High-Resolution Sheet"
    foot_3 = "MOUNTING: Mount flat on middle door section (Panel 2 or 3) to clear parked vehicles while preserving 0-100% height tracking."

    cv2.putText(img, foot_1, (width_px // 2 - 620, footer_y), font, 0.95, (15, 23, 42), 3, cv2.LINE_AA)
    cv2.putText(img, foot_2, (width_px // 2 - 550, footer_y + 50), font, 0.70, (100, 116, 139), 2, cv2.LINE_AA)
    cv2.putText(img, foot_3, (width_px // 2 - 740, footer_y + 95), font, 0.65, (100, 116, 139), 2, cv2.LINE_AA)

    # 1-inch and 50-mm rulers at footer
    ruler_y = footer_y + 160
    r_x1 = x_offset
    r_x2 = x_offset + DPI  # 300 px = 1 inch
    cv2.line(img, (r_x1, ruler_y), (r_x2, ruler_y), (51, 65, 85), 3)
    cv2.line(img, (r_x1, ruler_y - 12), (r_x1, ruler_y + 12), (51, 65, 85), 3)
    cv2.line(img, (r_x2, ruler_y - 12), (r_x2, ruler_y + 12), (51, 65, 85), 3)
    cv2.putText(img, "1.0 INCH SCALE", (r_x2 + 25, ruler_y + 6), font, 0.65, (51, 65, 85), 2, cv2.LINE_AA)

    mm50_px = int(50.0 * (DPI / 25.4))  # ~591 px
    r2_x1 = r_x2 + 350
    r2_x2 = r2_x1 + mm50_px
    cv2.line(img, (r2_x1, ruler_y), (r2_x2, ruler_y), (51, 65, 85), 3)
    cv2.line(img, (r2_x1, ruler_y - 12), (r2_x1, ruler_y + 12), (51, 65, 85), 3)
    cv2.line(img, (r2_x2, ruler_y - 12), (r2_x2, ruler_y + 12), (51, 65, 85), 3)
    cv2.putText(img, "50 MM SCALE", (r2_x2 + 25, ruler_y + 6), font, 0.65, (51, 65, 85), 2, cv2.LINE_AA)

    cv2.imwrite(str(output_path), img)
    print(f"Generated 300 DPI PNG: {output_path} ({width_px}x{height_px} px)")


def generate_square_template(output_path: Path):
    """Generates a clean 600x600 px standalone template image with quiet zone."""
    img = np.ones((600, 600, 3), dtype=np.uint8) * 255
    marker_px = 500
    x_off = 50
    y_off = 50
    cell_px = marker_px / 6.0

    for row in range(6):
        for col in range(6):
            if ARUCO_GRID_ID0[row, col] == 0:
                x0 = int(round(x_off + col * cell_px))
                y0 = int(round(y_off + row * cell_px))
                x1 = int(round(x_off + (col + 1) * cell_px))
                y1 = int(round(y_off + (row + 1) * cell_px))
                img[y0:y1, x0:x1] = (0, 0, 0)

    cv2.imwrite(str(output_path), img)
    print(f"Generated Clean Square: {output_path} (600x600 px)")


def main():
    templates_dir = Path(__file__).resolve().parents[2] / "templates"
    templates_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = templates_dir / "aruco_marker_letter.pdf"
    png_path = templates_dir / "aruco_marker_letter.png"
    printable_path = templates_dir / "aruco_marker_printable.png"
    square_path = templates_dir / "aruco_marker_0.png"

    generate_pdf(pdf_path)
    generate_png(png_path)
    generate_png(printable_path)
    generate_square_template(square_path)

    # Verification: Ensure OpenCV ArUco detector detects ID 0 with 100% confidence
    test_img = cv2.imread(str(png_path))
    gray = cv2.cvtColor(test_img, cv2.COLOR_BGR2GRAY)
    from backend.vision.detector import _ARUCO_DETECTOR

    corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)
    if ids is not None and 0 in ids.flatten():
        print(f"✓ Verification Passed: ArUco ID 0 detected with corners at: {corners[0][0].tolist()}")
    else:
        print("✗ Verification Failed: Marker not detected in generated output!")


if __name__ == "__main__":
    main()
