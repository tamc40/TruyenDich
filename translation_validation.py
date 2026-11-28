"""Sentence-preserving MT chunks; reject rather than silently cut a sentence."""
import re

SEMANTIC_REVISION='source-constraints-v1'

DOUBLE_NEGATION = r'(?:^|[，,。！？!?；;：:\s])((?:并非|並非|非|不是|并不是|並不是)\s*不\s*(?:愿意|願意|愿|願|想|知道|喜欢|喜歡|理解|同意))'

def modernise_double_negation(source,language):
    """Expand a classical outer negation, preserving both negation operators.

    Only this small grammatical construction is normalized. The original OCR
    stays in the page and diagnostic evidence; this is translation input.
    """
    if language not in ('zh','zt'):return source
    def replace(match):
        fragment=match.group(1)
        replacement=re.sub(r'^(?:并非|並非)', '并不是', fragment)
        replacement=re.sub(r'^非', '不是', replacement)
        return match.group()[:-len(fragment)]+replacement
    return re.sub(DOUBLE_NEGATION,replace,source)

def source_constraints(source,language,references=()):
    """Narrow, source-grounded grammar clues; not a general meaning verifier."""
    hints=[]
    if language in ('zh','zt'):
        for match in re.finditer(DOUBLE_NEGATION,source):
            fragment=match.group(1)
            hints.append({'kind':'double_negation','source_fragment':fragment,
                          'instruction':f'“{fragment}”包含外层否定和内层否定，必须保留双重否定的意义；不能省略外层否定。'})
        for ref in references:
            word=ref.get('word','')
            if not word:continue
            match=re.search(r'[不沒没]'+re.escape(word)+r'的(?:东西|東西|家伙|傢伙)',source)
            meanings=[m for s in ref.get('senses',[]) for m in s.get('meanings',[]) if isinstance(m,str)]
            figurative=next((m for m in meanings if '(fig.)' in m or 'figurative' in m),None)
            if match and figurative:
                hints.append({'kind':'figurative_insult','source_fragment':match.group(),
                              'instruction':f'“{match.group()}”在原文中是骂对方不看路、不留神周围的说法。不是命令，不是在说面子或体面。参考比喻义：{figurative[:170]}'})
    elif language=='ko' and re.search(r'(?<![가-힣])동생',source) and not re.search(r'남동생|여동생|남자|여자',source):
        hints.append({'kind':'unspecified_sibling_gender','source_fragment':'동생',
                      'instruction':'Term sense: 동생 = em (younger sibling; gender unspecified). Keep this term gender-neutral unless explicit confirmed context supplies gender.'})
    return hints[:4]


def semantic_issue(source,target,language,terms=None):
    """Reject clear violations in supported patterns, not every wrong meaning."""
    if not isinstance(target,str):return None
    terms=terms or {}
    if any(str(key).casefold()==source.casefold() for key in terms):return None
    hints=source_constraints(source,language)
    for hint in hints:
        if hint['kind']=='double_negation':
            source_fragment=hint['source_fragment']
            if source_fragment in target:return 'untranslated_negated_clause'
            predicates=('muốn' if re.search(r'愿|願|想',source_fragment) else 'biết' if '知道' in source_fragment
                        else 'thích' if re.search(r'喜欢|喜歡',source_fragment) else 'hiểu' if '理解' in source_fragment else 'đồng ý')
            # Only the corresponding first clause is checked. A later, valid
            # "không dám" must not mask the lost outer negation on wanting.
            clause=re.split(r'[,，.;!?。！？]|\bnhưng\b|\btuy nhiên\b',target,flags=re.I)[0]
            negative=re.search(r'\b(?:không|chẳng|chả)\s+(?:hề\s+)?'+predicates+r'\b',clause,re.I)
            outer=re.search(r'\b(?:không|chẳng|chả|đâu|nào)\s+(?:hẳn\s+)?phải\b|không có nghĩa',clause,re.I)
            if negative and not outer:return 'lost_outer_negation'
        elif hint['kind']=='unspecified_sibling_gender' and '동생' not in terms:
            if re.search(r'\bem\s+(?:trai|gái)\b',target,re.I):return 'invented_sibling_gender'
    return None

def check_generated_translation(group,language,terms=None):
    """Shared final check for new output, including CPU fallback/editor routes."""
    target=group.get('translation')
    issue=semantic_issue(group.get('source',''),target,language,terms)
    if not isinstance(target,str) or not target.strip():issue=issue or 'unusable_mt_result'
    if issue:
        group['rejected_translation']=target
        group.update(translation='',translation_rejected=issue,low_confidence=True)
    else:
        group.pop('translation_rejected',None);group.pop('rejected_translation',None)
    return issue

def sentence_chunks(text,count,budget=600):
    pieces=re.findall(r'.+?(?:[.!?。！？]+(?:[”’"\']|\s)*|$)',text,flags=re.S)
    if not pieces or ''.join(pieces)!=text:pieces=[text]
    chunks=[];current=''
    for piece in pieces:
        if count(piece)>budget:raise ValueError('Một câu vượt ngân sách dịch; cần chia câu trong Sửa thoại hoặc dùng CPU.')
        if current and count(current+piece)>budget:chunks.append(current);current=''
        current+=piece
    if current:chunks.append(current)
    if ''.join(chunks)!=text:raise ValueError('Phân đoạn không bảo toàn văn bản nguồn.')
    return chunks
def invalid_output(source,target):
    if not isinstance(target,str) or not target.strip():return 'empty'
    if re.search(r'\b(.{15,100}?)(?:\s+\1){3,}',target,re.I):return 'repetition'
    # A short untranslated exclamation/name is not conclusive; a substantial
    # unchanged source is. Semantic negation still needs human assessment.
    if len(re.sub(r'\W','',source))>=12 and source.strip().casefold()==target.strip().casefold():return 'unchanged_source'
    return None
