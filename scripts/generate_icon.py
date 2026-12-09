import os
import struct
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


def main() -> int:
    app = QGuiApplication.instance() or QGuiApplication([])
    root = Path(__file__).resolve().parents[1]
    output = root / "assets" / "cloud-storage.ico"
    output.parent.mkdir(parents=True, exist_ok=True)
    renderer = QSvgRenderer(str(root / "website/public/web/assets/logo.svg"))
    if not renderer.isValid():
        raise ValueError("The Cloud Storage vector logo is missing or invalid")
    image = QImage(1024, 1024, QImage.Format.Format_ARGB32)
    image.fill(QColor("#111318"))
    painter = QPainter(image)
    renderer.render(painter, QRectF(180, 180, 664, 664))
    painter.end()
    sizes = [16, 24, 32, 48, 64, 128, 256]
    chunks, entries = [], []
    offset = 6 + 16 * len(sizes)
    for size in sizes:
        raw = QByteArray()
        buffer = QBuffer(raw)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        scaled = image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        if not scaled.save(buffer, "PNG"):
            raise OSError("Unable to encode an icon image")
        data = bytes(raw)
        entries.append(struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset))
        chunks.append(data)
        offset += len(data)
    icon = struct.pack("<HHH", 0, 1, len(sizes)) + b"".join(entries) + b"".join(chunks)
    output.write_bytes(icon)
    output.with_name("cloud-storage-drive.ico").write_bytes(icon)
    app.quit()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
