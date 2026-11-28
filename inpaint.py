"""Background-aware glyph removal.

Flat bubble backgrounds are refilled with their own colour (crisp, instant);
mildly textured ones use OpenCV TELEA; only complex artwork goes through the
optional LaMa model (own integration of the ONNX weights, fixed 512x512).
"""
import logging

import cv2
import numpy as np

import models

FLAT_STD = 9.0
TEXTURE_STD = 24.0
LAMA = 512
REVISION = 'optional-native-lama-tiles-rgb-background-v2'
LAMA_CONTEXT = 64


def available():
    return models.installed("inpaint")


def _ring(mask):
    outer = cv2.dilate(mask, np.ones((11, 11), np.uint8))
    return (outer > 0) & (mask == 0)


def _lama_output(session, image, hole):
    output = session.run(None, {"image": image.transpose(2, 0, 1)[None], "mask": hole[None, None]})[0][0]
    output = output.transpose(1, 2, 0)
    if output.shape != (LAMA, LAMA, 3) or not np.isfinite(output).all():
        raise ValueError('LaMa returned invalid image pixels')
    if output.max() > 1.5:  # some exports return 0..255
        output = output / 255.0
    return np.clip(output * 255.0, 0, 255).astype(np.uint8)


def _lama_scaled(patch, mask, session):
    """Keep the existing bounded-cost path for the default quality mode."""
    height, width = mask.shape
    side = max(height, width)
    # Reflect-pad to a square so resizing to 512 keeps the aspect ratio.
    square = cv2.copyMakeBorder(patch, 0, side - height, 0, side - width, cv2.BORDER_REFLECT)
    square_mask = cv2.copyMakeBorder(mask, 0, side - height, 0, side - width, cv2.BORDER_CONSTANT, value=0)
    image = cv2.resize(square, (LAMA, LAMA), interpolation=cv2.INTER_AREA if side > LAMA else cv2.INTER_CUBIC).astype(np.float32) / 255.0
    hole = (cv2.resize(square_mask, (LAMA, LAMA), interpolation=cv2.INTER_NEAREST) > 0).astype(np.float32)
    hole = cv2.dilate(hole, np.ones((3, 3), np.uint8))
    output = _lama_output(session, image, hole)
    restored = cv2.resize(output, (side, side), interpolation=cv2.INTER_CUBIC)[:height, :width]
    result = patch.copy()
    result[mask > 0] = restored[mask > 0]
    return result


def _lama(patch, mask):
    if not mask.any():
        return patch.copy()
    return _lama_scaled(patch, mask, models.session('inpaint', threads=4))


def _lama_native(patch, mask):
    """Repair large text at source resolution with bounded 512px model inputs.

    Each output core has neighbouring context in its model window. Only cores
    containing source-mask pixels run inference, and only those pixels are
    composited. A failed window raises before anything is pasted to the page.
    """
    if not mask.any():
        return patch.copy()
    session = models.session('inpaint', threads=4)
    height, width = mask.shape
    if max(height, width) <= LAMA:
        return _lama_scaled(patch, mask, session)
    result = patch.copy()
    core_size = LAMA - LAMA_CONTEXT * 2
    for cy in range(0, height, core_size):
        ey = min(height, cy + core_size)
        for cx in range(0, width, core_size):
            ex = min(width, cx + core_size)
            selected = mask[cy:ey, cx:ex] > 0
            if not selected.any():
                continue
            left = max(0, min(cx - LAMA_CONTEXT, width - LAMA))
            top = max(0, min(cy - LAMA_CONTEXT, height - LAMA))
            window = patch[top:top + LAMA, left:left + LAMA]
            window_mask = mask[top:top + LAMA, left:left + LAMA]
            bottom_pad, right_pad = LAMA - window.shape[0], LAMA - window.shape[1]
            image = cv2.copyMakeBorder(window, 0, bottom_pad, 0, right_pad, cv2.BORDER_REFLECT)
            hole = cv2.copyMakeBorder(window_mask, 0, bottom_pad, 0, right_pad, cv2.BORDER_CONSTANT, value=0)
            image = image.astype(np.float32) / 255.0
            hole = cv2.dilate((hole > 0).astype(np.float32), np.ones((3, 3), np.uint8))
            restored = _lama_output(session, image, hole)
            core = restored[cy - top:ey - top, cx - left:ex - left]
            result[cy:ey, cx:ex][selected] = core[selected]
    return result


def _caption_fill(patch,mask,group):
    """Use the pale side margins of a narrow vertical caption, row by row.

    A square LaMa pass can retain faint glyphs in this geometry. Limit this
    fill to identified captions with enough unmasked pale margin on every row.
    Only masked source pixels change; artwork and the caption border stay intact.
    """
    lines=(group or {}).get('lines',[])
    if not (group or {}).get('bubble') or not lines or sum(bool(line.get('vertical')) for line in lines)<len(lines)/2:return None
    height,width=mask.shape
    if width>height*.6:return None
    rows=np.flatnonzero(mask.any(axis=1))
    if not len(rows):return None
    colours=[]
    for y in rows:
        margin=patch[y][mask[y]==0]
        if len(margin)<max(6,width*.12):return None
        colours.append(np.median(margin,axis=0))
    colours=np.asarray(colours)
    brightness=colours.mean(axis=1)
    if np.mean(brightness>=190)<.95 or brightness.min()<150:return None
    result=patch.copy()
    for y,colour in zip(rows,colours):result[y][mask[y]>0]=colour.astype(np.uint8)
    group['cleaner']='caption'
    return result


def _clean(patch, mask, group=None, allow_lama=True, native=False):
    """Preserve flat fills; choose TELEA or LaMa for the remaining artwork."""
    if group is not None:
        group.pop('cleanup_fallback', None)
    if not mask.any():
        return patch.copy()
    caption=_caption_fill(patch,mask,group)
    if caption is not None:return caption
    ring = _ring(mask)
    if not ring.any():
        if group is not None:
            group['cleaner'] = 'telea'
        return cv2.inpaint(patch, mask, 3, cv2.INPAINT_TELEA)
    pixels = patch[ring]
    spread = float(cv2.cvtColor(pixels.reshape(-1, 1, 3), cv2.COLOR_RGB2GRAY).std())
    colour_spread = float(pixels.astype(np.float32).std(axis=0).max())
    spread = max(spread, colour_spread)
    if spread < FLAT_STD:
        result = patch.copy()
        result[mask > 0] = np.median(pixels, axis=0).astype(np.uint8)
        if group is not None:
            group["cleaner"] = "flat"
        return result
    if spread < TEXTURE_STD or not allow_lama or not available():
        if group is not None:
            group["cleaner"] = "telea"
        return cv2.inpaint(patch, mask, 3, cv2.INPAINT_TELEA)
    try:
        result = (_lama_native if native else _lama)(patch, mask)
        if group is not None:
            group["cleaner"] = "lama"; group["complex_background"] = True
        return result
    except Exception:
        logging.exception("LaMa failed; using TELEA")
        if group is not None:
            group['cleaner'] = 'telea'
            group['cleanup_fallback'] = True
        return cv2.inpaint(patch, mask, 3, cv2.INPAINT_TELEA)


def clean(patch, mask, group=None):
    """Quality mode: use LaMa for complex artwork when installed."""
    return _clean(patch, mask, group, allow_lama=True)


def clean_fast(patch, mask, group=None):
    """Fast mode: keep flat fills, but never load or run LaMa."""
    return _clean(patch, mask, group, allow_lama=False)


def clean_detail(patch, mask, group=None):
    """Opt-in native-resolution LaMa windows; may take longer on large regions."""
    return _clean(patch, mask, group, allow_lama=True, native=True)
