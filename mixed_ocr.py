"""One text detector, shared script recognizers, and a language per text line."""
import time
import re
import unicodedata
from language_detection import LATIN, script_counts, infer_source_language

REVISION = 'mixed-script-region-index-v4-latin-consensus'


def latin_tokens(text):
    """Ignore case and punctuation styling, retaining every word, digit and accent."""
    text=unicodedata.normalize('NFKC',text).casefold().replace('’',"'").replace('‘',"'")
    return re.findall(r"[^\W_]+(?:'[^\W_]+)*",text)


def latin_confirmation(chosen,text,confidence,code,guard_pending=False):
    # Scores from the Western and English recognizers have different scales.
    # Agreement on all source tokens is corroboration even when the English
    # model assigns 0.74 to text that the Western model scores at 0.99.
    return (code in LATIN and chosen['model_language'] in LATIN and not guard_pending
            and chosen['confidence']>=.8 and confidence>=.7
            and bool(latin_tokens(text)) and latin_tokens(text)==latin_tokens(chosen['selected']))


class OriginalOrientation:
    def __call__(self, images):
        # An angle selected using the chapter's language can invert another
        # script. Each recognizer below checks orientation using its own model.
        return images, [('0', 1.) for _ in images], 0.


class MixedRecognizer:
    def __init__(self, language, classifier, recognizer, factory, shared):
        self.language = language
        self.factory = factory
        self.shared = shared
        self.shared.setdefault(language, (classifier, recognizer))
        self.decisions = []

    def _model(self, language):
        if language not in self.shared:
            engine = self.factory(language)
            self.shared[language] = engine.text_cls, engine.text_rec
        return self.shared[language]

    @staticmethod
    def _valid(text, confidence, language):
        counts = script_counts(text)
        native = counts['hangul'] + counts['kana'] + counts['han']
        if language in LATIN:
            return counts['latin'] >= 2 and native == 0 and confidence >= .5
        if language == 'ko':
            return counts['hangul'] >= 1 and counts['hangul'] >= native * .7 and confidence >= .72
        if language == 'ja':
            return counts['kana'] + counts['han'] >= 1 and counts['hangul'] == 0 and confidence >= .72
        return counts['han'] >= 1 and counts['hangul'] == 0 and confidence >= .72

    def __call__(self, images, return_word_box=False):
        started = time.perf_counter()
        # Detection is performed once. Only the much smaller line recognizers
        # are compared; their ONNX sessions are reused across pages/windows.
        self.timings={}
        candidates = [[] for _ in images]
        han_evidence=set()
        def probe(code,indices,orient=False):
            if not indices:return
            began=time.perf_counter()
            classifier, recognizer = self._model(code)
            # Cross-script probes use plain recognition. Expensive vocabulary,
            # orientation and weak-glyph guards run only on the chosen script.
            raw=getattr(recognizer,'primary',getattr(recognizer,'recognizer',recognizer))
            crops=[images[i] for i in indices]
            if orient:crops,_,_=classifier(crops)
            values, _ = (recognizer if orient else raw)(crops)
            self.timings[code]=round(time.perf_counter()-began,3)
            for index,value in zip(indices,values):
                text, confidence = str(value[0]), float(value[1])
                counts=script_counts(text)
                if code in ('zh','zt') and not orient and 1<=counts['han']<=12 and not counts['hangul'] and not counts['kana'] and not counts['latin'] and confidence>=.35:
                    han_evidence.add(index)
                if not self._valid(text, confidence, code):continue
                native=counts['hangul']+counts['kana']+counts['han']
                ratio=images[index].shape[1]/max(1,images[index].shape[0])
                if code not in LATIN and ratio>8 and native<ratio*.4:
                    # A long detected row reduced to a few native glyphs is
                    # incomplete evidence, even when their mean score is high.
                    # It must not steal an inverted Latin row from its guard.
                    continue
                if code=='ja' and not counts['kana'] and self.language!='ja' and any(x['model_language'] in ('zh','zt') for x in candidates[index]):
                    # Han-only words cannot establish Japanese. Prefer the
                    # Chinese evidence unless kana or an explicit Japanese hint
                    # identifies this script; otherwise one Chinese bubble can
                    # be split between Chinese and a spurious Japanese reading.
                    continue
                score=confidence + (.015 if code==self.language else 0.)
                if code=='ja' and not counts['kana'] and self.language!='ja':score-=.07
                if code in LATIN and counts['latin']<3:score-=.06
                reading=getattr(recognizer,'metadata',lambda *args:{})(text,confidence) if orient else {}
                if not isinstance(reading,dict):reading={}
                if code in ('zh','zt') and orient and not reading.get('ambiguous') and not reading.get('weak_glyph') and reading.get('minimum_glyph',0)>=.9:
                    # Ellipsis confidence can depress the full-line mean while
                    # every Han glyph is clear. Rank by that guarded evidence.
                    score=max(score,reading['minimum_glyph'])
                candidates[index].append({'selected':text,'confidence':confidence,
                    'score':score,'model_language':code,
                    **({'guarded_code':code,'reading':reading,
                        'unresolved':getattr(recognizer,'is_unresolved',lambda *args:False)(text,confidence)} if orient else {})})
        # The Latin model retains accents for all six Western languages. The
        # English comic safeguards can still refine an English winning line.
        primary=self.language if self.language in LATIN[1:] else 'es'
        probe(primary,list(range(len(images))))
        probe('ko',list(range(len(images))))
        # Scores from different script models are not calibrated. A confident
        # wrong Latin/Hangul read must not prevent testing Chinese or Japanese.
        # These are small line crops; the expensive page detector still runs
        # once and all four recognition sessions are reused.
        probe('zt' if self.language=='zt' else 'zh',list(range(len(images))))
        probe('ja',list(range(len(images))))
        # A short kana guess can hide a weak Chinese reading before its glyph
        # guard gets a chance to run. Re-check only those ambiguous small crops,
        # not clear Latin/Korean paragraphs or established Japanese text.
        han_retry=[]
        if self.language!='ja':
            for i in han_evidence:
                if not candidates[i]:continue
                chosen=max(candidates[i],key=lambda x:x['score']);counts=script_counts(chosen['selected'])
                if chosen['model_language']=='ja' and counts['han'] and counts['kana']<=2 and images[i].shape[1]<=images[i].shape[0]*14:
                    han_retry.append(i)
        probe('zt' if self.language=='zt' else 'zh',han_retry,orient=True)
        unread=[i for i,items in enumerate(candidates) if not items or max(x['confidence'] for x in items)<.8]
        # Physically inverted text may produce no usable coarse reading. Give
        # those crops the existing script-aware orientation checks before they
        # are filtered, without re-running the page detector.
        probe(primary,unread,orient=True)
        probe('ko',unread,orient=True)
        probe('zt' if self.language=='zt' else 'zh',unread,orient=True)
        probe('ja',unread,orient=True)
        # Apply existing orientation/OCR quality safeguards only to each winning
        # script, batching those crops together and preserving original indices.
        winners={}
        for i,items in enumerate(candidates):
            if items:
                chosen=max(items,key=lambda x:x['score'])
                hint=(self.language if self.language in LATIN else 'en') if chosen['model_language'] in LATIN else chosen['model_language']
                language=infer_source_language(chosen['selected'],hint)
                code='en' if language=='en' and chosen['model_language'] in LATIN else chosen['model_language']
                winners.setdefault(code,[]).append(i)
        for code,indices in winners.items():
            # A guarded Han recovery has already checked orientation and both
            # visual variants. Preserve its evidence instead of doing it twice.
            guarded=[i for i in indices if max(candidates[i],key=lambda x:x['score']).get('guarded_code')==code and code in ('zh','zt')]
            for i in guarded:
                chosen=max(candidates[i],key=lambda x:x['score'])
                chosen['language']=infer_source_language(chosen['selected'],code)
            indices=[i for i in indices if i not in guarded]
            if not indices:continue
            classifier,recognizer=self._model(code)
            rotated,_,_=classifier([images[i] for i in indices])
            values,_=recognizer(rotated)
            decisions=list(getattr(recognizer,'decisions',[]))
            for position,(i,value) in enumerate(zip(indices,values)):
                chosen=max(candidates[i],key=lambda x:x['score'])
                text,confidence=str(value[0]),float(value[1])
                pending=getattr(recognizer,'is_unresolved',lambda *args:False)(text,confidence)
                confirmed=latin_confirmation(chosen,text,confidence,code,pending)
                valid=self._valid(text,confidence,code) and (confidence>=chosen['confidence']-.03 or confirmed)
                if valid and not confirmed:
                    chosen.update(selected=text,confidence=confidence)
                meta=(decisions[position] if len(decisions)==len(values) and decisions[position].get('selected')==chosen['selected']
                      else next((d for d in decisions if d.get('selected')==chosen['selected'] and abs(d.get('confidence',0)-chosen['confidence'])<.01),{}))
                hint=(self.language if self.language in LATIN else 'en') if code in LATIN else code
                if code in LATIN:
                    meta={'method':'latin-token-consensus' if confirmed else 'script-guard',
                          'coarse_model':chosen['model_language'],'guard_model':code,
                          'guard_confidence':confidence,'token_consensus':confirmed,
                          'reason':'guard_reported_uncertain' if pending else 'guard_disagreement' if not valid else ''}
                chosen.update(language=infer_source_language(chosen['selected'],hint),reading=meta,
                    unresolved=not valid or pending)
        results = []
        self.decisions = []
        for index,values in enumerate(candidates):
            if not values:
                results.append(('', 0.));self.decisions.append({'selected':'','confidence':0.,'unresolved':True,'batch_index':index});continue
            chosen = max(values, key=lambda item: item['score'])
            chosen.setdefault('language',infer_source_language(chosen['selected'],chosen['model_language']))
            chosen['batch_index']=index;self.decisions.append(chosen)
            results.append((chosen['selected'], chosen['confidence']))
        return results, time.perf_counter() - started

    def metadata(self, text, confidence):
        return next((item for item in self.decisions if item['selected'] == text
            and abs(item['confidence'] - float(confidence)) < .01), {})


def attach(engine, language, factory, shared):
    engine.text_rec = MixedRecognizer(language, engine.text_cls, engine.text_rec, factory, shared)
    engine.text_cls = OriginalOrientation()
    return engine
