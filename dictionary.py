"""Bounded offline bilingual sense lookup; references never force substitutions."""
from collections import OrderedDict
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
import threading

REFERENCE_REVISION='word-boundaries-v2'
_chinese_tokenizer=None
_chinese_converter=None
_tokenizer_lock=threading.Lock()

@lru_cache(maxsize=256)
def chinese_boundaries(text):
    """Word spans for reference lookup only; OCR and translation text stay intact."""
    global _chinese_tokenizer,_chinese_converter
    with _tokenizer_lock:
        if _chinese_tokenizer is None:
            import jieba
            from opencc import OpenCC
            from core import storage_path
            cache_dir=storage_path().parent/'dictionary-cache';cache_dir.mkdir(parents=True,exist_ok=True)
            _chinese_tokenizer=jieba.Tokenizer();_chinese_tokenizer.tmp_dir=str(cache_dir)
            _chinese_converter=OpenCC('t2s')
        simplified=_chinese_converter.convert(text)
        # Positions always refer to the original normalized source. Conversion
        # with a different length cannot be used to constrain those positions.
        analysis=simplified if len(simplified)==len(text) else text
        tokens=list(_chinese_tokenizer.tokenize(analysis))
    starts={start for _,start,_ in tokens};ends={end for _,_,end in tokens}
    for word,start,end in tokens:
        # A negative prefix may be attached to an adjective by segmentation;
        # allow its lexical base, without joining across the next word's middle.
        if len(word)>1 and word[0] in '不没沒无無':starts.add(start+1)
    return starts,ends

LANGUAGES={'en':'Anh–Việt','zh':'Trung–Việt','zt':'Trung–Việt','ja':'Nhật–Việt','ko':'Hàn–Việt',
           'es':'Tây Ban Nha–Việt','fr':'Pháp–Việt','de':'Đức–Việt','it':'Ý–Việt','pt':'Bồ Đào Nha–Việt'}
LATIN_LANGUAGES={'en','es','fr','de','it','pt'}
FUNCTION_WORDS={
    'en':set('i me my mine myself you your yours yourself yourselves we us our ours ourselves he him his himself she her hers herself they them their theirs themselves it its itself a an the and or so to of on in at for with from by as into about over under up down out not please can could may might will would should shall do did does be am is are was were been being'.split()),
    'zh':set('你 妳 您 我 俺 他 她 它 我们 我們 你们 你們 妳們 您們 他们 他們 她们 她們 它们 它們 你的 妳的 您的 我的 他的 她的 它的 的 已经 已經 好几 好幾 几个 幾個 一众 一眾 这位 這位 如今 更是 其他 这 這 那 谁 誰 自己 不 非 也 给 給 了 着 著 都 还 還 别 別 有'.split()),
    'ja':set('あなた あなたたち あたし わたし わたくし 私 僕 ぼく 俺 おれ 君 きみ お前 おまえ 彼 彼女 我々 私たち 僕たち'.split()),
    'ko':set('나 너 저 제가 나는 너는 저는 우리 우리는 당신 당신은 그는 그녀는 그들 그들은 이것 그것 저것 이 그 가 을 를 은 는 에 의 도 와 과 하고'.split())}
VI_CONTEXT_STOPWORDS=set('của các một và hoặc là thì được trong với cho từ theo người những này đó như trên dưới khi đang đã sẽ có không cái các làm bởi thành ra đi đến mà xem rất hơn sự chỗ việc nơi'.split())
VI_RELATION_WORDS=set('anh em chị trai gái mẹ cha bố ba cô cậu chú bác dì ông bà thầy nữ nam'.split())
FUNCTION_WORDS.update({
    'es':set('yo tú tu usted él ella nosotros vosotros ellos ellas mi su el la los las un una y o de en a por para no'.split()),
    'fr':set('je tu vous il elle nous ils elles mon ton son le la les un une et ou de du des en à pour pas'.split()),
    'de':set('ich du sie er es wir ihr mein dein der die das ein eine und oder in zu von für nicht'.split()),
    'it':set('io tu lei lui noi voi loro mio tuo suo il lo la i gli le un una e o di in per non'.split()),
    'pt':set('eu tu você ele ela nós vocês eles elas meu seu o a os as um uma e ou de em para não'.split())})

def normalise(text):return re.sub(r'\s+',' ',unicodedata.normalize('NFKC',text)).strip().casefold().replace('’',"'")

def vietnamese_words(text):
    return {word for word in re.findall(r'[^\W\d_]+',str(text).casefold()) if len(word)>=2 and word not in VI_CONTEXT_STOPWORDS}

def reference_meanings(reference):
    return [(sense['pos'],meaning) for sense in reference.get('senses',[]) for meaning in sense.get('meanings',[]) if isinstance(meaning,str)]

class Dictionary:
    def __init__(self,root=None):
        if root is None:
            from core import assets_path
            root=os.environ.get('TRUYENDICH_DICTIONARY') or assets_path()/'dictionary'
        self.root=Path(root);self.connection=None;self.cache=OrderedDict();self.warning=None
        self._status_signature=None;self._status_value=None
    def status(self):
        try:
            manifest_path=self.root/'manifest.json'
            database=self.root/'vi-dictionary.sqlite3'
            ms,ds=manifest_path.stat(),database.stat()
            signature=(ms.st_mtime_ns,ms.st_size,ds.st_mtime_ns,ds.st_size)
            if signature==self._status_signature and self._status_value is not None:return self._status_value
            # An immutable SQLite handle and word cache must not survive asset replacement.
            self.close();self.cache.clear()
            manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
            if manifest['schema']!=1 or database.stat().st_size!=manifest['database_bytes']:raise ValueError('Invalid dictionary assets')
            self._status_signature=signature
            self._status_value={'available':True,'name':manifest['name'],'counts':manifest['counts'],'headwords':manifest.get('headwords',manifest['counts']),
                                'vietnamese_headwords':manifest.get('vietnamese_headwords',manifest.get('headwords',manifest['counts'])),
                                'sources':manifest.get('sources',[]),'identity':manifest['database_sha256'],'source':manifest['source_index'],'license':manifest['license']}
            return self._status_value
        except (OSError,ValueError,KeyError,TypeError):
            self.close();self.cache.clear();self._status_signature=None;self._status_value=None
            return {'available':False,'name':'Chưa có từ điển tích hợp','counts':{},'identity':'none'}
    def _open(self):
        if self.connection is None:
            self.connection=sqlite3.connect((self.root/'vi-dictionary.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1',uri=True,timeout=.2)
    def _find(self,language,keys):
        found={};missing=[]
        for key in keys:
            pair=(language,key)
            if pair in self.cache:
                self.cache.move_to_end(pair)
                if self.cache[pair]:found[key]=self.cache[pair]
            else:missing.append(key)
        if missing:
            self._open()
            for start in range(0,len(missing),400):
                batch=missing[start:start+400]
                rows=self.connection.execute('SELECT term,data FROM entries WHERE language=? AND term IN ('+','.join('?' for _ in batch)+')',[language,*batch])
                values={term:json.loads(data) for term,data in rows}
                for key in batch:
                    value=values.get(key);self.cache[(language,key)]=value
                    if value:found[key]=value
            while len(self.cache)>3000:self.cache.popitem(last=False)
        return found
    def exact(self,word,language):
        if language not in LANGUAGES:raise ValueError('Ngôn ngữ từ điển không hợp lệ.')
        if not isinstance(word,str) or not word.strip() or len(word)>100:raise ValueError('Nhập từ hoặc cụm từ dưới 100 ký tự.')
        if not self.status()['available']:return []
        try:return self._find('zh' if language=='zt' else language,[normalise(word)]).get(normalise(word),[])
        except (OSError,sqlite3.Error,ValueError):self.warning='Từ điển bị lỗi; tiếp tục dịch bằng mô hình.';logging.exception('Dictionary lookup failed');return []
    def references(self,texts,language,limit=10,char_budget=1400):
        if language not in LANGUAGES or not self.status()['available']:return []
        candidates=[]
        for index,text in enumerate(texts):
            text=unicodedata.normalize('NFKC',text[:1200])
            if language in LATIN_LANGUAGES:
                words=list(re.finditer(r"[^\W\d_]+(?:['’][^\W\d_]+)?",text))
                for i,word in enumerate(words):
                    for count in range(1,min(5,len(words)-i)+1):
                        end=words[i+count-1]
                        if count>1 and any(not re.fullmatch(r'[\s-]+',text[words[j].end():words[j+1].start()]) for j in range(i,i+count-1)):break
                        candidates.append((normalise(text[word.start():end.end()]),index,word.start(),end.end()))
                    # Common inflections resolve to a real headword, never a guessed meaning.
                    key=normalise(word.group());stems=[]
                    if language=='en' and len(key)>4 and key.endswith('ies'):stems.append(key[:-3]+'y')
                    if len(key)>3 and key.endswith('s') and not key.endswith(('ss','us','is')):stems.append(key[:-1])
                    if language=='en' and len(key)>5 and key.endswith('ing'):stems.extend((key[:-3],key[:-3]+'e'))
                    if language=='en' and len(key)>4 and key.endswith('ed'):stems.extend((key[:-2],key[:-1]))
                    if language in ('es','pt') and len(key)>5 and key.endswith('es'):stems.append(key[:-2])
                    if language in ('fr','it') and "'" in key:stems.append(key.split("'",1)[1])
                    candidates.extend((stem,index,word.start(),word.end()) for stem in stems)
            elif language=='ko':
                # Korean particles attach to nouns, so include substrings within
                # each Hangul run; exact lookup still preserves the full headword.
                for run in re.finditer(r'[\uac00-\ud7af]+',text):
                    for start in range(run.start(),run.end()):
                        for length in range(2,min(12,run.end()-start)+1):
                            candidates.append((normalise(text[start:start+length]),index,start,start+length))
            else:
                boundaries=chinese_boundaries(text) if language in ('zh','zt') else None
                for run in re.finditer(r'[\u3040-\u30ff\u3400-\u9fff]+',text):
                    for start in range(run.start(),run.end()):
                        for length in range(1,min(12,run.end()-start)+1):
                            if boundaries and (start not in boundaries[0] or start+length not in boundaries[1]):continue
                            # A lone kana inside a conjugated word is not an independent noun.
                            if language=='ja' and length==1 and '\u3040'<=text[start]<='\u30ff':continue
                            candidates.append((normalise(text[start:start+length]),index,start,start+length))
            if len(candidates)>16000:break
        candidates=candidates[:16000];keys=list(dict.fromkeys(item[0] for item in candidates))
        try:found=self._find('zh' if language=='zt' else language,keys)
        except (OSError,sqlite3.Error,ValueError):self.warning='Từ điển bị lỗi; tiếp tục dịch bằng mô hình.';logging.exception('Dictionary references failed');return []
        chosen=[];used=set();covered=[]
        for key,index,start,end in sorted(candidates,key=lambda item:(-(item[3]-item[2]),item[1],item[2])):
            # Pronoun/function-word glosses do not determine speaker relationships or grammar.
            # Keep them in exact lookup, let the model infer their role from the sentence.
            if key in FUNCTION_WORDS.get('zh' if language=='zt' else language,set()):continue
            if key not in found or key in used or any(i==index and start<b and end>a for i,a,b in covered):continue
            by_pos={}
            direct=[entry for entry in found[key] if entry.get('gloss_language','vi')=='vi']
            selected_entries=direct or found[key]
            for entry in selected_entries:
                for sense in entry['senses']:
                    glosses=by_pos.setdefault(sense['pos'],[])
                    for meaning in sense['meanings']:
                        slim=meaning[:100]
                        if slim not in glosses:glosses.append(slim)
            record={'word':key,'gloss_language':selected_entries[0].get('gloss_language','vi'),
                    'senses':[{'pos':pos,'meanings':glosses} for pos,glosses in by_pos.items()]}
            if len(json.dumps([*chosen,record],ensure_ascii=False))>char_budget:continue
            chosen.append(record);used.add(key);covered.append((index,start,end))
            if len(chosen)>=limit:break
        return chosen
    def contextual_references(self,texts,language,prior=None,following=None,story_context='',limit=10,char_budget=1400):
        """Use bilingual clues from nearby lines to focus ambiguous senses.

        The shortlist is advisory: no sense is forced when the scene provides
        no evidence, and every output stays within a small prompt budget.
        """
        targets=self.references(texts,language,limit=max(20,limit),char_budget=10000)
        earlier=[item for item in (prior or [])[-3:] if isinstance(item,dict)]
        before=[item.get('source','') for item in earlier if isinstance(item.get('source'),str)]
        after=[item for item in (following or [])[:3] if isinstance(item,str)]
        neighbors=self.references([*before,*after],language,limit=12,char_budget=3000) if before or after else []
        support=vietnamese_words(story_context)
        for item in earlier:support.update(vietnamese_words(item.get('vietnamese','')))
        dominant={}
        for reference in [*targets,*neighbors]:
            meanings=reference_meanings(reference)
            if len(meanings)<=6:
                for _,meaning in meanings:support.update(vietnamese_words(meaning))
            elif reference['word'] not in FUNCTION_WORDS.get('zh' if language=='zt' else language,set()):
                # Repeated words across senses are often a reliable gloss
                # (e.g. "rút" for withdrew), unlike a single exotic sense.
                counts={}
                for _,meaning in meanings:
                    for word in vietnamese_words(meaning):counts[word]=counts.get(word,0)+1
                dominant[reference['word']]={word for word,count in counts.items() if count>=max(3,len(meanings)//2)}

        focused=[]
        for reference in targets:
            meanings=reference_meanings(reference)
            if len(meanings)>6:
                local_support=support|set().union(*(words for word,words in dominant.items() if word!=reference['word']))
                scored=[(len(vietnamese_words(meaning)&local_support),pos,meaning) for pos,meaning in meanings]
                if not any(score for score,_,_ in scored):continue
                selected=[(pos,meaning) for score,pos,meaning in sorted(scored,key=lambda item:-item[0]) if score][:2]
                if language=='en' and not any(pos=='noun' for pos,_ in selected):
                    noun_pattern=r'\b(?:the|a|an|this|that|my|your|his|her|our|their)\s+'+re.escape(reference['word'])+r'\b'
                    if any(re.search(noun_pattern,text,re.I) for text in texts):
                        bridge=set().union(*(vietnamese_words(meaning) for _,meaning in selected))
                        nouns=sorted(((len(vietnamese_words(meaning)&bridge),meaning) for pos,meaning in meanings if pos=='noun'),reverse=True)
                        if nouns and nouns[0][0]:selected=[('noun',nouns[0][1]),selected[0]]
            else:selected=meanings[:6]
            grouped=OrderedDict()
            for pos,meaning in selected:grouped.setdefault(pos,[]).append(meaning[:100])
            record={'word':reference['word'],'gloss_language':reference.get('gloss_language','vi'),
                    'senses':[{'pos':pos,'meanings':values} for pos,values in grouped.items()]}
            if len(json.dumps([*focused,record],ensure_ascii=False))>char_budget:continue
            focused.append(record)
            if len(focused)>=limit:break

        # Surrounding kinship terms and words that overlap an ambiguous sense
        # provide context even if they do not occur in the target bubble.
        ambiguous=set()
        for reference in focused:
            if next((len(reference_meanings(item)) for item in targets if item['word']==reference['word']),0)>6:
                for _,meaning in reference_meanings(reference):ambiguous.update(vietnamese_words(meaning))
        clues=[];clue_budget=500
        target_words={reference['word'] for reference in targets}
        for reference in neighbors:
            if reference['word'] in target_words:continue
            meanings=reference_meanings(reference)
            ranked=sorted(meanings,key=lambda item:-(len(vietnamese_words(item[1])&ambiguous)+2*bool(vietnamese_words(item[1])&VI_RELATION_WORDS)))
            chosen=[meaning[:90] for _,meaning in ranked[:2] if vietnamese_words(meaning)&(ambiguous|VI_RELATION_WORDS)]
            if not chosen:continue
            word=reference['word']
            where='before' if any(normalise(word) in normalise(text) for text in before) else 'after'
            record={'where':where,'word':word,'meanings':chosen}
            if len(json.dumps([*clues,record],ensure_ascii=False))>clue_budget:continue
            clues.append(record)
            if len(clues)>=4:break
        return focused,clues
    def close(self):
        if self.connection:self.connection.close();self.connection=None
