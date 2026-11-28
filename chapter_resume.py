"""Verify saved outputs without upgrading OCR, vocabulary or model revisions."""
from data import chapter_file, digest_file, load_groups, validate_image
from PIL import Image


def verified_size(path,known_hash):
    if not known_hash:return validate_image(path)
    if digest_file(path)!=known_hash:raise ValueError('Saved image changed')
    # A matching digest identifies the image already validated at save time.
    # Read its header instead of decoding hundreds of complete cached pages.
    with Image.open(path) as image:
        if image.width<1 or image.height<1 or image.width*image.height>65_000_000:raise ValueError('Invalid image dimensions')
        return image.size


def saved_output(folder, page):
    try:
        # Most remaining pages have only an original. Avoid hashing them while
        # checking which existing translations can be skipped.
        if not page.get('use_original'):
            if not page.get('details') or not page.get('translated'):return None
            details=chapter_file(folder,page['details']);target=chapter_file(folder,page['translated'])
            if not details.is_file() or not target.is_file():return None
        source = chapter_file(folder, page['source'])
        size = verified_size(source,page.get('source_hash'))
        if page.get('use_original'):
            return 'original'
        if verified_size(target,page.get('translation_hash')) != size:
            return None
        if page.get('revision') and digest_file(details) != page['revision']:
            return None
        load_groups(details)
        # A failed attempt must retry; a manually saved usable output wins.
        if page.get('state') == 'error' and not page.get('manual'):
            return None
        return 'translated'
    except (KeyError, OSError, ValueError, TypeError):
        return None
