"""Japanese manga text recognition with the optional manga-ocr ONNX weights.

Own integration: a VisionEncoderDecoder exported to ONNX (encoder + decoder
without past key values). A whole text block - vertical, multi-line or
hand-lettered - is read at once with greedy decoding.
"""
import functools

import numpy as np
from PIL import Image

import models

SIZE = 224
START, END, FIRST_TOKEN = 2, 3, 5
MAX_TOKENS = 300


def available():
    return models.installed("manga_ocr")


@functools.lru_cache(maxsize=1)
def _vocab():
    return models.model_path("manga_ocr", "vocab.txt").read_text(encoding="utf-8").splitlines()


def read(crop: Image.Image) -> str:
    """Text of one cropped text block (PIL image)."""
    encoder = models.session("manga_ocr", "encoder_model.onnx", threads=4)
    decoder = models.session("manga_ocr", "decoder_model.onnx", threads=4)
    gray = crop.convert("L").convert("RGB").resize((SIZE, SIZE), Image.Resampling.BILINEAR)
    pixels = (np.asarray(gray, np.float32) / 255.0 - 0.5) / 0.5
    hidden = encoder.run(None, {"pixel_values": pixels.transpose(2, 0, 1)[None]})[0]
    tokens = [START]
    for _ in range(MAX_TOKENS):
        logits = decoder.run(None, {"input_ids": np.array([tokens], np.int64), "encoder_hidden_states": hidden})[0]
        token = int(logits[0, -1].argmax())
        if token == END:
            break
        tokens.append(token)
    vocab = _vocab()
    text = "".join(vocab[t] for t in tokens[1:] if FIRST_TOKEN <= t < len(vocab) and not vocab[t].startswith("<unused"))
    return text.replace("##", "").replace("…", "...").strip()
