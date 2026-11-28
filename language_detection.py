"""Use OCR script and page evidence rather than a site's edition label."""
from functools import lru_cache
import re
import unicodedata

LANGUAGE_REVISION='mixed-regions-ledger-v10-local-evidence'
LATIN=('en','es','fr','de','it','pt')
SUPPORTED=(*LATIN,'zh','zt','ja','ko')
LANGUAGE_NAMES={'en':'tiếng Anh','es':'tiếng Tây Ban Nha','fr':'tiếng Pháp','de':'tiếng Đức','it':'tiếng Ý','pt':'tiếng Bồ Đào Nha','zh':'tiếng Trung giản thể',
                'zt':'tiếng Trung phồn thể','ja':'tiếng Nhật','ko':'tiếng Hàn'}
_SPANISH=set('usted ustedes tengo tienes tiene tenemos tienen estoy estas estan quiero quieres quiere puedo puedes puede debemos debes debo hacer hace hacen decir dice diga digo pero porque ahora aqui alli donde cuando entonces nosotros vosotros nuestro nuestra sus eres somos son eres gracias hola adios llave puerta mirar mira mucho mucha muchos tambien siempre nunca nada nadie algo alguien todos todas ese esa esto esta estos estas eso estas bien bueno buena buenos buenas'.split())
_ENGLISH=set('the you your yours she her they their we our his this that these those is are was were am does did can could will would should shall must please with from about into have has been here there thanks hello key door river waiting wait'.split())
_SPANISH.update(('sentir','placer','necesito','quiero','puedes','deberia','estoy','tengo'))


@lru_cache(maxsize=1)
def _detector():
    from lingua import Language,LanguageDetectorBuilder
    return LanguageDetectorBuilder.from_languages(Language.ENGLISH,Language.SPANISH,Language.PORTUGUESE,
        Language.FRENCH,Language.ITALIAN,Language.GERMAN,Language.DUTCH,Language.POLISH,Language.TURKISH).build()


def script_counts(text):
    return {'latin':sum(c.isalpha() and 'LATIN' in unicodedata.name(c,'') for c in text),
            'hangul':sum('\uac00'<=c<='\ud7af' or '\u3130'<=c<='\u318f' for c in text),
            'kana':sum('\u3040'<=c<='\u30ff' for c in text),
            'han':sum('\u3400'<=c<='\u9fff' for c in text)}


def latin_script_page(lines,hint):
    """Require useful text; a logo/name on a native CJK page is not a switch."""
    if hint in LATIN:return True
    counts=script_counts(' '.join(str(line.get('text','')) for line in lines))
    native=counts['hangul']+counts['kana']+counts['han']
    return counts['latin']>=40 and native<=2 and counts['latin']>=8*max(1,native)


def detect_latin_language(text,hint='en'):
    fallback=hint if hint in LATIN else 'en'
    text=unicodedata.normalize('NFKC',str(text))[:8000]
    words=re.findall(r"[^\W\d_]+",text.lower(),flags=re.UNICODE)
    result={'language':fallback,'confident':False,'reason':'short-or-ambiguous','confidence':0.0}
    if len(words)<3 or script_counts(text)['latin']<15:return result
    values=_detector().compute_language_confidence_values(text)
    codes={'ENGLISH':'en','SPANISH':'es','PORTUGUESE':'pt','FRENCH':'fr','ITALIAN':'it','GERMAN':'de','DUTCH':'nl','POLISH':'pl','TURKISH':'tr'}
    scores={codes[item.language.name]:float(item.value) for item in values}
    ranked=sorted(scores,key=scores.get,reverse=True);top=ranked[0]
    es_words=set(words)&_SPANISH;en_words=set(words)&_ENGLISH
    # Independent common Spanish word evidence can resolve short OCR phrases
    # whose n-grams overlap Romance languages. Repetition does not add votes.
    if len(es_words)>=3 and len(es_words)>=len(en_words)+2 and scores['es']>=.2:
        return {'language':'es','confident':True,'reason':'spanish-words-and-model','confidence':round(scores['es'],4)}
    margin=scores[top]-scores[ranked[1]]
    if top in LATIN and scores[top]>=.55 and margin>=.15:
        return {'language':top,'confident':True,'reason':'page-language-model','confidence':round(scores[top],4)}
    if top not in LATIN and scores[top]>=.7 and margin>=.25:
        return {**result,'reason':'unsupported-latin-language','unsupported':top,'confidence':round(scores[top],4)}
    possible=[code for code in ranked if code in LATIN and scores[code]>=.2 and scores[ranked[0]]-scores[code]<=.18]
    return {**result,'confidence':round(scores.get(fallback,0),4),'candidates':possible}


def infer_source_language(text,hint='en',neighbors=()):
    """A short ambiguous dialogue inherits its page's confirmed language."""
    counts=script_counts(str(text))
    if counts['hangul'] and counts['hangul']>=counts['kana']+counts['han']:return 'ko'
    if counts['kana']:return 'ja'
    if counts['han'] and counts['han']>=counts['latin']:
        return hint if hint in ('zh','zt','ja') else 'zh'
    if hint not in LATIN:
        # A full Latin clause can identify itself on a CJK page. Names alone
        # still retain the edition hint; no spelling substitutions are made.
        if not counts['hangul'] and not counts['kana'] and not counts['han'] and counts['latin']>=15:
            local=detect_latin_language(text,'en')
            if local.get('confident'):return local['language']
        if not latin_script_page([{'text':' '.join([text,*neighbors])}],hint):return hint
        hint='en'
    result=detect_latin_language(text,hint)
    if result['confident']:return result['language']
    if neighbors:
        context=detect_latin_language(' '.join([text,*neighbors]),hint)
        if context['confident']:return context['language']
    return hint


def translation_case(text,language,protected=()):
    """Normalize all-caps Spanish dialogue only for MT; keep raw OCR unchanged."""
    if language!='es' or not text.isupper() or len(re.findall(r'[^\W\d_]+',text))<3:return text
    normalized=text.capitalize()
    for name in protected:
        if isinstance(name,str) and name.strip():
            normalized=re.sub(r'(?<!\w)'+re.escape(name.strip())+r'(?!\w)',lambda match:name.strip(),normalized,flags=re.I)
    return normalized
