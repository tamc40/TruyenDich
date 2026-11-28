"""Build an attributed dictionary in a new directory, never replace a live DB."""
import argparse,collections,datetime,gzip,hashlib,json,re,sqlite3,unicodedata,shutil
from pathlib import Path
from urllib.parse import quote
import requests
ROOT=Path(__file__).resolve().parent
URL='https://kaikki.org/dictionary/downloads/vi/vi-extract.jsonl.gz'
CEDICT_URL='https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.txt.gz'
CODES={'en':'en','ja':'ja','zh':'zh','cmn':'zh','ko':'ko','es':'es','fr':'fr','de':'de','it':'it','pt':'pt'}
HEADERS=dict(zip(('Tiếng Anh','Tiếng Nhật','Tiếng Trung Quốc','Tiếng Quan Thoại','Tiếng Hàn','Tiếng Triều Tiên','Tiếng Tây Ban Nha','Tiếng Pháp','Tiếng Đức','Tiếng Ý','Tiếng Bồ Đào Nha'),('en','ja','zh','zh','ko','ko','es','fr','de','it','pt')))
def normalise(text):return re.sub(r'\s+',' ',unicodedata.normalize('NFKC',text)).strip().casefold().replace('’',"'")
def sha(path):
    result=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):result.update(block)
    return result.hexdigest()
def fetch(url,path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True);meta=path.with_suffix(path.suffix+'.json')
    if path.exists():
        if meta.exists():
            value=json.loads(meta.read_text(encoding='utf-8'))
            if value.get('sha256')!=sha(path):raise ValueError('Source checksum changed: '+str(path))
            return value
        return {'url':url,'sha256':sha(path),'downloaded_at':None,'cache_without_download_metadata':True}
    partial=path.with_suffix(path.suffix+'.part')
    with requests.get(url,stream=True,timeout=(15,90),headers={'Accept-Encoding':'identity'}) as response:
        response.raise_for_status()
        with partial.open('wb') as stream:
            for chunk in response.iter_content(1024*1024):
                if chunk:stream.write(chunk)
        if not response.headers.get('Content-Encoding') and response.headers.get('Content-Length') and partial.stat().st_size!=int(response.headers['Content-Length']):raise ValueError('Incomplete source')
        value={'url':url,'sha256':sha(partial),'downloaded_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
               'headers':{k:v for k,v in response.headers.items() if k.lower() in ('last-modified','etag','content-length')}}
    partial.replace(path);meta.write_text(json.dumps(value,indent=2),encoding='utf-8');return value
def useful_word(word,language):
    if not word or len(word)>100:return False
    pattern={'zh':r'[\u3400-\u9fff]'}.get(language,r'[^\W\d_]')
    return bool(re.search(pattern,word))
def run(destination=None,cache=None,source=None,cedict=False,stamp=None,korean_reference=False):
    destination=Path(destination or ROOT/'assets/dictionary').resolve();cache=Path(cache or ROOT/'downloads').resolve()
    stamp=stamp or datetime.date.today().isoformat().replace('-','')
    source=Path(source) if source else cache/('vi-extract-'+stamp+'.jsonl.gz')
    database=destination/'vi-dictionary.sqlite3';temporary=destination/'vi-dictionary.build.sqlite3'
    if temporary.exists() or database.exists():raise ValueError('Use a new staging directory; existing dictionaries are preserved.')
    source_meta=fetch(URL,source);sources=[{**source_meta,'edition':'viwiktionary','gloss_language':'vi','source_index':'https://kaikki.org/viwiktionary/','license':'CC-BY-SA-4.0'}]
    from opencc import OpenCC
    simplify=OpenCC('t2s');traditional=OpenCC('s2t')
    entries=collections.defaultdict(list);codes=collections.Counter();headwords=collections.defaultdict(set);direct=collections.defaultdict(set);dropped=collections.Counter();rows=0
    def add(language,word,senses,origin,gloss_language='vi',reading=None,variants=()):
        key=normalise(word)
        if not useful_word(key,language) or not senses:dropped[language]+=1;return
        headwords[language].add(key)
        if gloss_language=='vi':direct[language].add(key)
        keys={key,*(normalise(x) for x in variants if useful_word(normalise(x),language))}
        if language=='zh':keys.update((normalise(simplify.convert(word)),normalise(traditional.convert(word))))
        record={'word':word,'senses':senses,'source':origin,'gloss_language':gloss_language}
        if reading:record['reading']=reading
        for variant in keys:
            if record not in entries[(language,variant)]:entries[(language,variant)].append(record)
    with gzip.open(source,'rt',encoding='utf-8') as stream:
        for line in stream:
            item=json.loads(line);code=item.get('lang_code');codes[str(code)]+=1
            language=CODES.get(code) or HEADERS.get(item.get('lang'))
            if not language:continue
            word=item.get('word','');senses=[]
            for sense in item.get('senses',[]):
                glosses=[re.sub(r'\s+',' ',g).strip() for g in sense.get('glosses',[]) if isinstance(g,str) and g.strip()]
                if glosses:senses.append({'pos':item.get('pos','unknown'),'meanings':glosses,'tags':sense.get('tags',[]),'gloss_language':'vi'})
            if senses:rows+=1
            forms=[x.get('form','') for x in item.get('forms',[]) if isinstance(x,dict) and isinstance(x.get('form'),str)]
            add(language,word,senses,'https://vi.wiktionary.org/wiki/'+quote(word,safe=''),variants=forms)
    if cedict:
        file=cache/('cedict-'+stamp+'.txt.gz');metadata=fetch(CEDICT_URL,file)
        sources.append({**metadata,'edition':'CC-CEDICT','gloss_language':'en','source_index':'https://www.mdbg.net/chinese/dictionary?page=cc-cedict','license':'CC-BY-SA-4.0'})
        with gzip.open(file,'rt',encoding='utf-8') as stream:
            for line in stream:
                if line.startswith('#'):continue
                match=re.fullmatch(r'(\S+) (\S+) \[(.*?)\] /(.*)/\s*',line)
                if not match:continue
                trad,simp,pinyin,meaning=match.groups()
                meanings=[x.strip() for x in meaning.split('/') if x.strip() and not re.match(r'^(?:CL:|variant of |old variant of |see )',x)]
                if meanings:add('zh',simp,[{'pos':'unknown','meanings':meanings,'gloss_language':'en'}],'https://cc-cedict.org/',gloss_language='en',reading=pinyin,variants=(trad,))
    if korean_reference:
        url='https://kaikki.org/dictionary/Korean/kaikki.org-dictionary-Korean.jsonl'
        file=cache/('korean-en-'+stamp+'.jsonl');metadata=fetch(url,file)
        sources.append({**metadata,'edition':'enwiktionary/Korean','gloss_language':'en','source_index':'https://kaikki.org/dictionary/Korean/','license':'CC-BY-SA-4.0'})
        with file.open('r',encoding='utf-8') as stream:
            for line in stream:
                item=json.loads(line)
                if item.get('lang_code')!='ko' or item.get('pos') in ('romanization','character','syllable','punct','symbol'):continue
                word=item.get('word','');senses=[]
                for sense in item.get('senses',[]):
                    meanings=[g for g in sense.get('glosses',[]) if isinstance(g,str) and g.strip()]
                    if meanings:senses.append({'pos':item.get('pos','unknown'),'meanings':meanings,'gloss_language':'en','tags':sense.get('tags',[])})
                forms=[x.get('form','') for x in item.get('forms',[]) if isinstance(x,dict) and isinstance(x.get('form'),str)]
                add('ko',word,senses,'https://en.wiktionary.org/wiki/'+quote(word,safe=''),gloss_language='en',variants=forms)
    destination.mkdir(parents=True,exist_ok=True);counts=collections.Counter()
    license_file=ROOT/'assets/dictionary/CC-BY-SA-4.0.txt'
    if license_file.is_file() and license_file.resolve()!=(destination/license_file.name).resolve():shutil.copy2(license_file,destination/license_file.name)
    with sqlite3.connect(temporary) as connection:
        connection.execute('CREATE TABLE entries (language TEXT NOT NULL, term TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(language,term)) WITHOUT ROWID')
        for (language,key),value in sorted(entries.items()):
            value.sort(key=lambda item:item.get('gloss_language')!='vi')
            connection.execute('INSERT INTO entries VALUES (?,?,?)',(language,key,json.dumps(value,ensure_ascii=False)));counts[language]+=1
        if connection.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('Integrity check failed')
    connection.close()
    temporary.replace(database)
    metadata={'schema':1,'retrieval_revision':'dictionary-nine-languages-v2','name':'Wiktionary tiếng Việt'+(' + CC-CEDICT Trung–Anh' if cedict else '')+(' + Wiktionary Hàn–Anh' if korean_reference else ''),
        'edition':'viwiktionary','built_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'retrieved_at':source_meta['downloaded_at'],
        'source_url':URL,'source_index':'https://kaikki.org/viwiktionary/','compressed_source_sha256':source_meta['sha256'],
        'database_sha256':sha(database),'database_bytes':database.stat().st_size,'counts':dict(counts),'headwords':{k:len(v) for k,v in headwords.items()},
        'vietnamese_headwords':{k:len(v) for k,v in direct.items()},'source_records_with_glosses':rows,'raw_language_counts':dict(codes),'filtered_records':dict(dropped),'sources':sources,
        'license':'CC-BY-SA-4.0','license_url':'https://creativecommons.org/licenses/by-sa/4.0/',
        'changes':'Nine languages; original senses labelled by gloss language; variants/forms indexed; punctuation/reading-only keys filtered. No model weights changed.'}
    (destination/'manifest.json').write_text(json.dumps(metadata,ensure_ascii=False,indent=2),encoding='utf-8')
    (destination/'ATTRIBUTION.md').write_text('# Dictionary data\n\nWiktionary contributors, Vietnamese edition; extracted by Tatu Ylonen / Wiktextract and Kaikki.\nhttps://kaikki.org/viwiktionary/\nhttps://vi.wiktionary.org/\n\nDerived database: CC BY-SA 4.0. Original senses and sources retained.\nhttps://creativecommons.org/licenses/by-sa/4.0/\n'+('\nCC-CEDICT contributors / MDBG: Chinese-English references, CC BY-SA 4.0.\nhttps://www.mdbg.net/chinese/dictionary?page=cc-cedict\nhttps://cc-cedict.org/\nEnglish definitions are not Vietnamese dictionary translations.\n' if cedict else ''),encoding='utf-8')
    if korean_reference:
        with (destination/'ATTRIBUTION.md').open('a',encoding='utf-8') as handle:
            handle.write('\nWiktionary contributors, English edition, Korean entries; extracted by Tatu Ylonen / Wiktextract and Kaikki. CC BY-SA 4.0.\nhttps://kaikki.org/dictionary/Korean/\nhttps://en.wiktionary.org/\nKorean definitions in English are supplementary references, not Korean-Vietnamese translations.\n')
    print(json.dumps({'database':str(database),'headwords':metadata['headwords'],'vietnamese_headwords':metadata['vietnamese_headwords']},ensure_ascii=True));return metadata
if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--destination');parser.add_argument('--cache');parser.add_argument('--source');parser.add_argument('--cedict',action='store_true');parser.add_argument('--stamp');parser.add_argument('--korean-reference',action='store_true')
    run(**vars(parser.parse_args()))
