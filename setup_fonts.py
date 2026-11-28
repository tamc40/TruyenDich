"""Download the OFL comic-style Vietnamese fonts into assets/fonts (one-off, offline afterwards)."""
from pathlib import Path
import requests

BASE = "https://raw.githubusercontent.com/google/fonts/main/ofl/"
FONTS = {
    "PatrickHand-Regular.ttf": "patrickhand/PatrickHand-Regular.ttf",
    "Bangers-Regular.ttf": "bangers/Bangers-Regular.ttf",
    "Pangolin-Regular.ttf": "pangolin/Pangolin-Regular.ttf",
    "Mali-Bold.ttf": "mali/Mali-Bold.ttf",
    "BeVietnamPro-Regular.ttf": "bevietnampro/BeVietnamPro-Regular.ttf",
    "BeVietnamPro-SemiBold.ttf": "bevietnampro/BeVietnamPro-SemiBold.ttf",
    "BeVietnamPro-Bold.ttf": "bevietnampro/BeVietnamPro-Bold.ttf",
}
LICENSES = ["patrickhand", "bangers", "pangolin", "mali", "bevietnampro"]

target = Path(__file__).parent / "assets" / "fonts"
target.mkdir(parents=True, exist_ok=True)
with requests.Session() as session:
    for name, path in FONTS.items():
        response = session.get(BASE + path, timeout=60); response.raise_for_status()
        if not response.content.startswith((b"\x00\x01\x00\x00", b"OTTO", b"true")):
            raise SystemExit("Not a font: " + name)
        (target / name).write_bytes(response.content); print(name, len(response.content))
    for family in LICENSES:
        response = session.get(BASE + family + "/OFL.txt", timeout=60); response.raise_for_status()
        (target / f"OFL-{family}.txt").write_bytes(response.content)
