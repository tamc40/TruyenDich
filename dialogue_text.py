"""Conservative OCR repairs: preserve letters and keep the original for review."""
import re

# Split only glued function words plus a real dictionary word. A whole known
# word, a mixed-case name and an unknown fragment are left for the translator.
_BOUNDARIES = tuple(sorted(set('you your we our they their he his she her it its this that these those am is are was were have has had do does did can could will would should may might must not to of on in at for with from by as and or so who one'.split()), key=lambda word: (-len(word), word)))
_MODALS = set('can could will would should may might must'.split())
_TLD = r'(?:com|net|org|vip|cc|io|vn|edu|gov|info|app|dev|adult)\b'


def _known(dictionary, word):
    if dictionary is None:
        return False
    try:
        return bool(dictionary.exact(word, 'en'))
    except (OSError, ValueError):
        return False


def _modal_following(dictionary, word):
    if word.casefold() in ('not','you','we','they','he','she'):
        return True
    if dictionary is None or word.casefold() in ('am','is','are','was','were'):
        return False
    return any(sense.get('pos')=='verb' for entry in dictionary.exact(word,'en') for sense in entry.get('senses',[]))


def normalise_ocr_dialogue(text, language, dictionary=None, protected=()):
    if language != 'en':
        return text
    names={word.casefold() for name in protected if isinstance(name,str) for word in re.findall(r'[A-Za-z]+',name)}
    def first_person(match):
        token=re.match(r'[A-Za-z]+',text[match.start():]).group()
        return match.group() if token.casefold() in names else 'I '
    text = re.sub(r"\bI(?=(?:need|want|have|will|can|got|know|think|don't|won't|am|just|was|do|did|feel|love|hate|hope|see|hear)\b)", first_person, text, flags=re.I)
    text = re.sub(r"\b(don't|didn't|can't|won't)(?=you\b)", r'\1 ', text, flags=re.I)

    def join_word(match):
        first, second = match.groups()
        if _known(dictionary, first + second):
            return first + second
        if _known(dictionary, first + '-' + second):
            return first + '-' + second
        return match.group()
    text = re.sub(r'\b([A-Za-z]{2,})-\s+([A-Za-z]{2,})\b', join_word, text)

    def split_word(match):
        token = match.group()
        in_address=re.match(r'\.'+_TLD,text[match.end():],re.I) or (match.start()>0 and text[match.start()-1] in '@/')
        if len(token)>64 or in_address or token.casefold() in names or not (token.islower() or token.isupper()) or _known(dictionary, token):
            return token
        lower = token.lower()
        candidates = []
        for boundary in _BOUNDARIES:
            if lower.startswith(boundary) and len(lower) > len(boundary) + 1:
                rest = token[len(boundary):]
                modal_ok=boundary not in _MODALS or _modal_following(dictionary,rest)
                if modal_ok and _known(dictionary, rest):
                    candidates.append((token[:len(boundary)], rest))
            if lower.endswith(boundary) and len(lower) > len(boundary) + 1:
                rest = token[:-len(boundary)]
                if _known(dictionary, rest):
                    candidates.append((rest, token[-len(boundary):]))
        candidates = list(dict.fromkeys(candidates))
        candidates = [pair for pair in candidates if not (pair[0].casefold() in _MODALS and pair[1].casefold() in ('am','is','are','was','were'))]
        # More than one plausible split is ambiguous; preserve the OCR.
        return ' '.join(candidates[0]) if len(candidates) == 1 else token
    text = re.sub(r'\b[A-Za-z]{5,}\b', split_word, text)
    # Missing spaces after punctuation are common in narrow comic balloons.
    # Avoid web addresses, e-mail, decimals and file extensions.
    text = re.sub(r'([!?;,])(?=[A-Za-z])', r'\1 ', text)
    def period(match):
        if text[max(0,match.start()-3):match.start()].casefold()=='www' or re.match(_TLD,text[match.end():],re.I):
            return '.'
        return '. '
    text = re.sub(r'(?<=[A-Za-z])\.(?=[A-Z][a-z])', period, text)
    return re.sub(r'\s+', ' ', text).strip()


def join_ocr_lines(lines, language, dictionary=None, protected=()):
    source = ' '.join(line['text'] for line in lines)
    if language != 'en':
        return re.sub(r'(?<=[\u3040-\u30ff\u3400-\u9fff])\s+(?=[\u3040-\u30ff\u3400-\u9fff])', '', source)
    return normalise_ocr_dialogue(source, language, dictionary, protected)
