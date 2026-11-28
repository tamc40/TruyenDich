"""Verify suspect 180-degree predictions against recognition, without rewriting text."""
import re

ENGLISH_REVISION = 'angle-partial-vocabulary-v4-latin-consensus'
KOREAN_REVISION = 'hangul-angle-evidence-v1'
_COMMON = set("i a the you your we our they their he his she her it its this that these those is are was were am do does did can could will would should may might must not no yes to of on in at for with from by as and or so who please miss sir madam".split())


def lexical_quality(text, dictionary):
    tokens = re.findall(r"[A-Za-z0-9]+(?:'[A-Za-z]+)?", text)
    good = total = 0
    for token in tokens[:64]:
        if token.isdigit():
            continue
        word = token.lower(); weight = len(word); total += weight
        candidates = [word]
        if "'" in word: candidates.append(word.split("'", 1)[0])
        if word.endswith('ing') and len(word) > 5: candidates.extend([word[:-3], word[:-3]+'e'])
        if word.endswith('ed') and len(word) > 4: candidates.extend([word[:-2], word[:-1]])
        if word.endswith('s') and len(word) > 3: candidates.append(word[:-1])
        if word.isalpha() or "'" in word:
            if any(candidate in _COMMON or dictionary.exact(candidate, 'en') for candidate in candidates):good += weight
    return good / max(1, total)


def mixed_digit_noise(text):
    """Digit substitutions inside words; plain quantities aren't evidence."""
    words=re.findall(r'[A-Za-z0-9]+',text)
    mixed=[word for word in words if any(c.isdigit() for c in word) and sum(c.isalpha() for c in word)>=2]
    return sum(c.isdigit() for word in mixed for c in word)/max(1,sum(len(word) for word in words))


def prefer_alternative(selected, alternative, dictionary):
    sq, aq=lexical_quality(selected[0],dictionary),lexical_quality(alternative[0],dictionary)
    sc, ac=float(selected[1]),float(alternative[1])
    lexical=aq>=.5 and aq-sq>=.25 and ac>=.58 and ac>=sc-.18
    confidence=ac-sc>=.2 and ac>=.8 and aq>=sq
    # A bilingual dictionary is incomplete (even SINGLE may be absent).
    # Partial lexical support plus disappearance of digit-like garbage can
    # outweigh a modest recognition-score advantage for the reversed glyphs.
    partial=(aq>=.25 and aq-sq>=.2 and ac>=.65 and ac>=sc-.12 and
             mixed_digit_noise(selected[0])>=.3 and mixed_digit_noise(alternative[0])==0 and
             sum(c.isalpha() for c in alternative[0])>=6)
    return lexical or confidence or partial


class EnglishAngleGuard:
    def __init__(self, classifier, recognizer):
        self.classifier = classifier; self.recognizer = recognizer
        self.corrections = 0

    def __getattr__(self, name):return getattr(self.classifier, name)

    def __call__(self, originals):
        images, labels, elapsed = self.classifier(originals)
        turned = [i for i, (angle, confidence) in enumerate(labels) if angle == '180' and confidence > self.classifier.cls_thresh]
        if not turned:return images, labels, elapsed
        # The classifier copies its input before rotating; originals retain
        # their detected direction. Probe only predicted flips, in one batch.
        probes = [image for i in turned for image in (originals[i], images[i])]
        results, seconds = self.recognizer(probes)
        from dictionary import Dictionary
        dictionary = Dictionary()
        try:
            for position, i in enumerate(turned):
                upright, rotated = results[2*position:2*position+2]
                if prefer_alternative(rotated,upright,dictionary):
                    images[i] = originals[i]; labels[i] = ['0', float(upright[1])]; self.corrections += 1
        finally:dictionary.close()
        return images, labels, elapsed + seconds


def korean_ocr_outdated(stats, language=None):
    """Saved Korean pages need explicit re-reading after an angle guard update."""
    return ('ocr_seconds' in stats and (stats.get('source_language') or language) == 'ko'
            and stats.get('korean_revision') != KOREAN_REVISION)


def prefer_korean_orientation(selected, alternative):
    """Require stronger visual evidence and Hangul coverage before undoing a flip."""
    def coverage(text):
        native = sum('\uac00' <= c <= '\ud7a3' or '\u3131' <= c <= '\u318e' for c in text)
        return native, native / max(1, sum(c.isalpha() for c in text))
    selected_native, _ = coverage(str(selected[0]))
    native, fraction = coverage(str(alternative[0]))
    return (float(alternative[1]) >= .85 and float(alternative[1]) >= float(selected[1]) + .12
            and native >= max(2, selected_native * .75) and fraction >= .7)


class KoreanAngleGuard:
    """The generic classifier can invert upright Hangul and lose a complete row."""
    def __init__(self, classifier, recognizer):
        self.classifier = classifier; self.recognizer = recognizer
        self.corrections = 0; self.probes = 0

    def __getattr__(self, name):return getattr(self.classifier, name)

    def __call__(self, originals):
        images, labels, elapsed = self.classifier(originals)
        turned = [i for i, (angle, confidence) in enumerate(labels)
                  if angle == '180' and confidence > self.classifier.cls_thresh]
        if not turned:return images, labels, elapsed
        probes = [image for i in turned for image in (originals[i], images[i])]
        results, seconds = self.recognizer(probes)
        self.probes += len(turned)
        for position, i in enumerate(turned):
            upright, rotated = results[2*position:2*position+2]
            if prefer_korean_orientation(rotated, upright):
                images[i] = originals[i]; labels[i] = ['0', float(upright[1])]
                self.corrections += 1
        return images, labels, elapsed + seconds


class KoreanRecognitionGuard:
    """Recover weak Hangul reads when the classifier misses a real inversion."""
    def __init__(self, recognizer):
        self.recognizer=recognizer;self.corrections=0;self.probes=0

    def __getattr__(self, name):return getattr(self.recognizer, name)

    def __call__(self, images, *args, **kwargs):
        results,elapsed=self.recognizer(images,*args,**kwargs)
        if (args and args[0]) or kwargs.get('return_word_box'):return results,elapsed
        suspects=[i for i,value in enumerate(results) if float(value[1])<.8]
        if not suspects:return results,elapsed
        import numpy as np
        alternatives,seconds=self.recognizer([np.rot90(images[i],2).copy() for i in suspects])
        results=list(results);self.probes+=len(suspects)
        for i,alternative in zip(suspects,alternatives):
            if prefer_korean_orientation(results[i],alternative):
                results[i]=alternative;self.corrections+=1
        return results,elapsed+seconds


class EnglishRecognitionGuard:
    """Probe only weak, mixed-digit readings missed by the angle classifier."""
    def __init__(self,recognizer):
        self.recognizer=recognizer;self.corrections=0;self.unresolved=[]

    def __getattr__(self,name):return getattr(self.recognizer,name)

    def is_unresolved(self,text,confidence):
        return any(text==value[0] and abs(float(confidence)-float(value[1]))<.01 for value in self.unresolved)

    def __call__(self,images,*args,**kwargs):
        results,elapsed=self.recognizer(images,*args,**kwargs);self.unresolved=[]
        # Word-level coordinates need a geometric remap after rotation. The
        # application uses line boxes; leave optional word-box calls untouched.
        if (args and args[0]) or kwargs.get('return_word_box'):return results,elapsed
        suspects=[i for i,value in enumerate(results) if mixed_digit_noise(value[0])>=.3 and float(value[1])<.88]
        if not suspects:return results,elapsed
        import numpy as np
        alternatives,seconds=self.recognizer([np.rot90(images[i],2).copy() for i in suspects])
        from dictionary import Dictionary
        dictionary=Dictionary()
        results=list(results)
        try:
            for i,alternative in zip(suspects,alternatives):
                if prefer_alternative(results[i],alternative,dictionary):
                    results[i]=alternative;self.corrections+=1
                elif lexical_quality(results[i][0],dictionary)<.25:
                    self.unresolved.append(results[i])
        finally:dictionary.close()
        return results,elapsed+seconds
