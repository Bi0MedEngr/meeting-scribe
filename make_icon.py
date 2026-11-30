"""Render AppIcon.png (1024 px): waveform on a deep-blue rounded square with a record dot."""
import sys

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QLinearGradient, QPainter, QPen

app = QGuiApplication(sys.argv[:1] + ["-platform", "offscreen"])
S = 1024
img = QImage(S, S, QImage.Format_ARGB32)
img.fill(Qt.transparent)
p = QPainter(img)
p.setRenderHint(QPainter.Antialiasing)
m = S * 0.09
g = QLinearGradient(0, m, 0, S - m)
g.setColorAt(0, QColor("#1F4E8C"))
g.setColorAt(1, QColor("#0E2747"))
p.setBrush(g)
p.setPen(Qt.NoPen)
p.drawRoundedRect(QRectF(m, m, S - 2 * m, S - 2 * m), S * 0.2, S * 0.2)
pen = QPen(QColor("white"), S * 0.052, Qt.SolidLine, Qt.RoundCap)
p.setPen(pen)
heights = [0.14, 0.30, 0.50, 0.36, 0.58, 0.40, 0.24, 0.12]
x0, dx = S * 0.235, S * 0.075
for i, h in enumerate(heights):
    x = x0 + i * dx
    p.drawLine(QPointF(x, S * (0.53 - h / 2)), QPointF(x, S * (0.53 + h / 2)))
p.setPen(Qt.NoPen)
p.setBrush(QColor("#E0302A"))
p.drawEllipse(QPointF(S * 0.74, S * 0.26), S * 0.075, S * 0.075)
p.end()
img.save(sys.argv[1] if len(sys.argv) > 1 else "AppIcon.png")
