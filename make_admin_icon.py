"""Generate the dedicated administrator application icon with Qt only."""
import struct
from pathlib import Path

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PyQt6.QtGui import QColor, QImage, QPainter, QPen


SIZES = (16, 24, 32, 48, 64, 128, 256)


def render(size):
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#142a4b"))
    p.drawRoundedRect(0, 0, size, size, int(size * .22), int(size * .22))
    p.setBrush(QColor("#244d83"))
    p.drawRoundedRect(int(size * .17), int(size * .16), int(size * .66),
                      int(size * .68), int(size * .11), int(size * .11))
    for y in (31, 50, 69):
        p.setBrush(QColor("#dceaff"))
        p.drawRoundedRect(int(size * .25), int(size * y / 100), int(size * .49),
                          int(size * .12), int(size * .035), int(size * .035))
        p.setBrush(QColor("#55c9a4"))
        p.drawEllipse(int(size * .29), int(size * (y + 3) / 100),
                      int(size * .055), int(size * .055))
        p.setBrush(QColor("#5479ab"))
        p.drawRoundedRect(int(size * .40), int(size * (y + 4) / 100),
                          int(size * .25), int(size * .035),
                          int(size * .017), int(size * .017))
    p.setBrush(QColor("#f4fbff"))
    p.setPen(QPen(QColor("#55c9a4"), max(1, int(size * .035))))
    p.drawEllipse(int(size * .60), int(size * .55), int(size * .28), int(size * .28))
    p.setPen(QPen(QColor("#199475"), max(1, int(size * .04)),
                  Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    p.drawLine(int(size * .67), int(size * .69), int(size * .73), int(size * .75))
    p.drawLine(int(size * .73), int(size * .75), int(size * .82), int(size * .63))
    p.end()
    return image


def encode_png(image):
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")
    return bytes(data)


def make_icon(path):
    images = [encode_png(render(size)) for size in SIZES]
    header = bytearray(struct.pack("<HHH", 0, 1, len(images)))
    offset = 6 + 16 * len(images)
    for size, data in zip(SIZES, images):
        header += struct.pack("<BBBBHHII", 0 if size == 256 else size,
                              0 if size == 256 else size, 0, 0, 1, 32,
                              len(data), offset)
        offset += len(data)
    Path(path).write_bytes(bytes(header) + b"".join(images))


if __name__ == "__main__":
    make_icon(Path(__file__).with_name("admin.ico"))
