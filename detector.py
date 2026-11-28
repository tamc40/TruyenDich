"""Speech-bubble / text-region detector (RT-DETR ONNX weights, own integration).

Tall webtoon pages are split into roughly comic-shaped tiles because the model
works on a 640x640 square; boxes from overlapping tiles are merged.
Classes: 0 bubble, 1 text inside a bubble, 2 free text (narration/caption).
"""
import numpy as np
from PIL import Image

import models

BUBBLE, TEXT_BUBBLE, TEXT_FREE = 0, 1, 2
SIZE = 640


def available():
    return models.installed("detector")


def _run(tile):
    session = models.session("detector", threads=4)
    array = np.asarray(tile.convert("RGB").resize((SIZE, SIZE), Image.Resampling.BILINEAR), np.float32) / 255.0
    feed = {"images": array.transpose(2, 0, 1)[None], "orig_target_sizes": np.array([[tile.width, tile.height]], np.int64)}
    labels, boxes, scores = session.run(["labels", "boxes", "scores"], feed)
    return labels[0], boxes[0], scores[0]


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0])); iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _contained(inner, outer):
    ix = max(0, min(inner[2], outer[2]) - max(inner[0], outer[0])); iy = max(0, min(inner[3], outer[3]) - max(inner[1], outer[1]))
    area = max(1, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return ix * iy / area


def detect(image, threshold=0.35, cancel=None):
    """Return [{'cls','box':[x1,y1,x2,y2],'score'}] in page pixels."""
    width, height = image.size
    tile_height = max(width, int(width * 1.35))
    step = max(1, int(tile_height * 0.82))
    found = []
    top = 0
    while True:
        if cancel is not None and cancel.is_set():
            from core import Cancelled
            raise Cancelled()
        bottom = min(height, top + tile_height)
        tile = image.crop((0, top, width, bottom))
        labels, boxes, scores = _run(tile)
        for label, box, score in zip(labels, boxes, scores):
            if score < threshold or int(label) not in (0, 1, 2):
                continue
            x1, y1, x2, y2 = (float(v) for v in box)
            x1, x2 = max(0.0, x1), min(float(width), x2)
            y1, y2 = max(0.0, y1) + top, min(float(bottom - top), y2) + top
            if x2 - x1 < 6 or y2 - y1 < 6:
                continue
            # Boxes cut by an inner tile edge are less trustworthy than the
            # same object seen whole in the neighbouring tile.
            cut = (y1 - top < 3 and top > 0) or (bottom - y2 < 3 and bottom < height)
            found.append({"cls": int(label), "box": [x1, y1, x2, y2], "score": float(score) - (0.2 if cut else 0)})
        if bottom >= height:
            break
        top += step
    found.sort(key=lambda item: -item["score"])
    kept = []
    for item in found:
        duplicate = next((k for k in kept if k["cls"] == item["cls"] and (_iou(k["box"], item["box"]) > 0.45 or _contained(item["box"], k["box"]) > 0.85)), None)
        if duplicate is None:
            kept.append(item)
        elif _contained(duplicate["box"], item["box"]) > 0.85 and item["score"] > duplicate["score"] - 0.25:
            # Prefer the complete object over a tile-cut fragment.
            duplicate["box"] = [min(duplicate["box"][0], item["box"][0]), min(duplicate["box"][1], item["box"][1]), max(duplicate["box"][2], item["box"][2]), max(duplicate["box"][3], item["box"][3])]
    for item in kept:
        item["box"] = [int(round(v)) for v in item["box"]]
        item["score"] = round(max(0.0, item["score"]), 3)
    return kept


def region_for(rect, regions):
    """Best region for an OCR line rect: (bubble or None, text region or None)."""
    centre = ((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)
    def inside(box, pad=4):
        return box[0] - pad <= centre[0] <= box[2] + pad and box[1] - pad <= centre[1] <= box[3] + pad
    bubbles = [r for r in regions if r["cls"] == BUBBLE and inside(r["box"])]
    texts = [r for r in regions if r["cls"] in (TEXT_BUBBLE, TEXT_FREE) and (inside(r["box"], 8) or _contained(rect, r["box"]) > 0.5)]
    area = lambda r: (r["box"][2] - r["box"][0]) * (r["box"][3] - r["box"][1])
    bubble = min(bubbles, key=area) if bubbles else None
    text = min(texts, key=area) if texts else None
    return bubble, text
