"""Offline comic OCR, Vietnamese translation and local chapter storage."""
from __future__ import annotations

import copy

import functools
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont
from data import atomic_json, atomic_image, load_groups, load_manifest


from sources import Cancelled, AccessError, new_session, parse_chapter, fetch_chapter, download_image

RENDER_REVISION = 'masked-cleanup-stroke-layout-v6'


def assets_path() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS) / "assets"
    adjacent = Path(__file__).resolve().parent / "assets"
    return adjacent if adjacent.exists() else Path(__file__).resolve().parents[1] / "assets"


def storage_path() -> Path:
    override = os.environ.get("TRUYENDICH_DATA")
    if override:
        return Path(override).resolve()
    # Resolve junctions before writes. The compatibility path on C can point to
    # G; creating a new chapter through that alias may return WinError 183.
    return (Path(os.environ.get("LOCALAPPDATA", str(Path.cwd()))) / "TruyenDich" / "chapters").resolve()


def check_cancel(cancel: threading.Event):
    if cancel.is_set():
        raise Cancelled()


def save_json(path: Path, data):
    atomic_json(path,data)


def rect_of(points):
    return [int(min(p[0] for p in points)), int(min(p[1] for p in points)), int(max(p[0] for p in points)), int(max(p[1] for p in points))]


def overlap_ratio(a, b):
    area = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return area / max(1, min((a[2]-a[0])*(a[3]-a[1]), (b[2]-b[0])*(b[3]-b[1])))


class TranslationModel:
    def __init__(self, pair):
        import ctranslate2
        import sentencepiece
        self.pair = pair
        model_root = next((assets_path() / "translation").glob(f"translate-{pair}-*/model/model.bin"), None)
        if model_root is None:
            raise FileNotFoundError(f"Thiếu mô hình dịch {pair}. Hãy cài lại bản đầy đủ.")
        package=model_root.parent.parent
        metadata=json.loads((package/'metadata.json').read_text(encoding='utf-8'))
        if (package/'sentencepiece.model').exists():
            self.tokenizer=sentencepiece.SentencePieceProcessor(model_file=str(package/'sentencepiece.model'))
        elif (package/'bpe.model').exists():
            from translation_tokenizer import BPETokenizer
            self.tokenizer=BPETokenizer(package/'bpe.model',metadata['from_code'],metadata['to_code'])
        else:raise FileNotFoundError(f'Thiếu tokenizer cho mô hình {pair}.')
        self.translator = ctranslate2.Translator(str(model_root.parent), device="cpu", compute_type="int8", inter_threads=1, intra_threads=2)
        self.target_prefix = metadata.get("target_prefix", "")

    def translate(self, text):
        return self.translate_many([text])[0]

    def translate_many(self, texts, cancel=None):
        """Batch independent sentences without changing their source order."""
        tokens, owners = [], []
        for index, text in enumerate(texts):
            for sentence in re.split(r"(?<=[.!?。！？])\s+", text):
                if sentence:
                    tokens.append(self.tokenizer.encode(sentence, out_type=str));owners.append(index)
        outputs = [[] for _ in texts]
        for start in range(0, len(tokens), 24):
            if cancel is not None:check_cancel(cancel)
            batch = tokens[start:start+24]
            output_limit=min(1024,max(192,round(max(len(x) for x in batch)*2.5)+32))
            kwargs = {"beam_size": 4, "replace_unknowns": True, "length_penalty": .2, "max_decoding_length": output_limit}
            if self.target_prefix:kwargs["target_prefix"] = [[self.target_prefix]] * len(batch)
            results = self.translator.translate_batch(batch, **kwargs)
            if len(results) != len(batch):raise RuntimeError("Bộ dịch CPU trả thiếu câu; hãy thử lại trang.")
            if any(len(result.hypotheses[0])>=output_limit for result in results):raise RuntimeError('Bộ dịch CPU hết ngân sách trước khi dịch đủ câu; giữ bản cũ và xem lại đoạn dài.')
            for owner, result in zip(owners[start:start+24], results):
                output = self.tokenizer.decode(result.hypotheses[0]).replace("▁", " ").replace("_", " ").strip()
                if self.target_prefix and output.startswith(self.target_prefix):output = output[len(self.target_prefix):].strip()
                outputs[owner].append(output)
        return [re.sub(r"\s+", " ", " ".join(parts)).strip() for parts in outputs]


def ocr_options(language):
    try:threads = int(os.environ.get("TRUYENDICH_OCR_THREADS", "0"))
    except ValueError:threads = 0
    if not 1 <= threads <= 16:
        threads = max(2, min(4, (os.cpu_count() or 4)//3))
    options = {"intra_op_num_threads": threads, "inter_op_num_threads": 1, "det_limit_side_len": 1280}
    model = {"en": "en_rec.onnx", **dict.fromkeys(('es','fr','de','it','pt'), "latin_PP-OCRv5_rec_mobile.onnx"), "zt": "chinese_cht_PP-OCRv3_rec_mobile.onnx", "ja": "japan_PP-OCRv4_rec_mobile.onnx", "ko": "korean_PP-OCRv5_rec_mobile.onnx"}.get(language)
    if model:
        options["rec_model_path"] = str(assets_path() / model)
    return options


def make_ocr(language, options):
    from rapidocr_onnxruntime import RapidOCR
    engine = RapidOCR(**options)
    if language == 'en':
        from ocr_orientation import EnglishAngleGuard, EnglishRecognitionGuard
        engine.text_cls = EnglishAngleGuard(engine.text_cls, engine.text_rec)
        engine.text_rec = EnglishRecognitionGuard(engine.text_rec)
    elif language == 'ko':
        from ocr_orientation import KoreanAngleGuard,KoreanRecognitionGuard
        engine.text_cls = KoreanAngleGuard(engine.text_cls, engine.text_rec)
        engine.text_rec = KoreanRecognitionGuard(engine.text_rec)
    elif language in ('zh','zt'):
        from cjk_ocr import ChineseRecognitionGuard,alternate_recognizer,detailed_recognizer
        engine.text_rec=ChineseRecognitionGuard(engine.text_rec,lambda:alternate_recognizer(language,options),lambda:detailed_recognizer(options))
    return engine


def clearly_english_ocr(lines,language):
    """Correct a CJK reader choice only when a page is overwhelmingly Latin."""
    if language=='en':return False
    text=' '.join(str(line.get('text','')) for line in lines)
    latin=sum(char.isascii() and char.isalpha() for char in text)
    if language=='ko':native=sum('\uac00'<=char<='\ud7af' for char in text)
    elif language=='ja':native=sum('\u3040'<=char<='\u30ff' or '\u3400'<=char<='\u9fff' for char in text)
    else:native=sum('\u3400'<=char<='\u9fff' for char in text)
    return latin>=80 and native<=2 and latin>=8*max(1,native)


class OfflineEngine:
    def __init__(self, language="en", gpu_configuration=None, on_gpu_request=None):
        from rapidocr_onnxruntime import RapidOCR
        from language_detection import SUPPORTED
        if language not in SUPPORTED:
            raise ValueError("Ngôn ngữ chưa được hỗ trợ.")
        self.language = language
        try:requested_threads = int(os.environ.get("TRUYENDICH_OCR_THREADS", "0"))
        except ValueError:requested_threads = 0
        threads = requested_threads
        if not 1 <= threads <= 16:
            threads = max(2, min(4, (os.cpu_count() or 4)//3))
        # Korean region OCR uses small crops; two ONNX threads were faster on
        # this Windows CPU. Keep the full-page setting and explicit override.
        self.region_ocr_threads = requested_threads if 1 <= requested_threads <= 16 else min(2, threads) if language == "ko" else threads
        options = {"intra_op_num_threads": threads, "inter_op_num_threads": 1, "det_limit_side_len": 1280}
        model = {"en": "en_rec.onnx", **dict.fromkeys(('es','fr','de','it','pt'), "latin_PP-OCRv5_rec_mobile.onnx"), "zt": "chinese_cht_PP-OCRv3_rec_mobile.onnx", "ja": "japan_PP-OCRv4_rec_mobile.onnx", "ko": "korean_PP-OCRv5_rec_mobile.onnx"}.get(language)
        if model:
            options["rec_model_path"] = str(assets_path() / model)
        self.ocr = make_ocr(language, options)
        self.ocr_options = options
        self.ocr_regions = None
        self.ocr_english = None
        self.ocr_english_regions = None
        self.ocr_latin = None
        self.ocr_latin_regions = None
        self.ocr_compact = make_ocr(language,{**options,"det_limit_side_len":736}) if language == "ko" else None
        self._mixed_models = {}
        self._mixed_attached = set()
        self.to_vietnamese = None
        self.pivot = None
        self.cpu_pivots = {}
        self.gpu = None
        self.gpu_english = None
        self.gpu_overrides = {}
        self._on_gpu_request = on_gpu_request
        self.gpu_failure = None
        self.stats = {}
        self.reader_until=None;self.performance_profile=None;self.reader_wait_seconds=0.
        self.page_context = []
        self._ocr_lock = threading.Lock()
        self._prefetch = {}
        self._prefetch_lock = threading.Lock()
        self._prefetch_cancel = threading.Event()
        self._pool = None
        if gpu_configuration:
            from gpu_runtime import GPUTranslator
            self.gpu = GPUTranslator(gpu_configuration,language,storage_path().parent/'gpu-translations.sqlite3')
            self.gpu.on_request=on_gpu_request
        else:self._init_cpu()
        self.simplify = None
        if language in ("zh", "zt"):
            from opencc import OpenCC
            self.simplify = OpenCC("t2s")
        self.cache = OrderedDict()

    def _init_cpu(self,language=None):
        language=language or self.language
        if self.to_vietnamese is None:
            self.to_vietnamese=TranslationModel("en_vi")
        pair={"ja":"ja_en","zh":"zh_en","zt":"zh_en","ko":"ko_en",**{lang:lang+'_en' for lang in ('es','fr','de','it','pt')}}.get(language)
        if not hasattr(self,'cpu_pivots'):self.cpu_pivots={}
        if pair and pair not in self.cpu_pivots:self.cpu_pivots[pair]=TranslationModel(pair)
        pivot=self.cpu_pivots.get(pair)
        if language==self.language:self.pivot=pivot
        return pivot

    def close(self):
        self._prefetch_cancel.set()
        if self._pool:self._pool.shutdown(wait=False, cancel_futures=True)
        if self.gpu:self.gpu.close()
        for translator in self.gpu_overrides.values():translator.close()

    def recognise(self, image: Image.Image, cancel: threading.Event, boxes=None, language=None, scale=1):
        """OCR whole-page tiles, or only the given (left, top, right, bottom) regions."""
        language=language or self.language
        from language_detection import LATIN
        if language not in (self.language,*LATIN):raise ValueError('OCR language override is unsupported.')
        lines = []
        if boxes is None:
            tile_height, step = 1600, 1400
            windows = []
            for top in range(0, image.height, step):
                windows.append((0, top, image.width, min(image.height, top+tile_height)))
                if top + tile_height >= image.height:
                    break
            if language in LATIN and language!='en' and self.language not in LATIN[1:]:
                if getattr(self,'ocr_latin',None) is None:self.ocr_latin=make_ocr('es',ocr_options('es'))
                engine,compact=self.ocr_latin,None
            elif language=='en' and self.language!='en':
                if self.ocr_english is None:
                    from rapidocr_onnxruntime import RapidOCR
                    self.ocr_english=make_ocr('en', ocr_options('en'))
                engine,compact=self.ocr_english,None
            else:engine, compact = self.ocr, self.ocr_compact
        else:
            windows = boxes
            if language in LATIN and language!='en' and self.language not in LATIN[1:]:
                if getattr(self,'ocr_latin_regions',None) is None:self.ocr_latin_regions=make_ocr('es',{**ocr_options('es'),'det_limit_side_len':960,'det_limit_type':'max'})
                engine,compact=self.ocr_latin_regions,None
            elif language=='en' and self.language!='en':
                if self.ocr_english_regions is None:
                    from rapidocr_onnxruntime import RapidOCR
                    self.ocr_english_regions=make_ocr('en', {**ocr_options('en'),"det_limit_side_len":960,"det_limit_type":"max"})
                engine,compact=self.ocr_english_regions,None
            else:
                if self.ocr_regions is None:
                    from rapidocr_onnxruntime import RapidOCR
                    # Small crops are read at native size; the page engine would
                    # upscale every crop to 1280 px on its short side.
                    self.ocr_regions = make_ocr(language, {**self.ocr_options, "intra_op_num_threads": self.region_ocr_threads, "det_limit_side_len": 960, "det_limit_type": "max"})
                engine, compact = self.ocr_regions, None
        from mixed_ocr import attach
        from rapidocr_onnxruntime import RapidOCR
        # Share the line recognizers between page/region OCR. No second text
        # detection pass is needed for a different language in the same image.
        if not hasattr(self,'_mixed_models'):self._mixed_models={};self._mixed_attached=set()
        if isinstance(engine,RapidOCR) and id(engine) not in self._mixed_attached:
            attach(engine,language,lambda code:make_ocr(code,ocr_options(code)),self._mixed_models)
            self._mixed_attached.add(id(engine))
        compact=None
        for left, top, right, bottom in windows:
            check_cancel(cancel)
            tile = image.crop((left, top, right, bottom))
            if scale!=1:
                enlarged=tile.resize((tile.width*scale,tile.height*scale),Image.Resampling.BICUBIC)
                tile.close();tile=enlarged
            pixels=np.asarray(tile)[:, :, ::-1].copy()
            result, _ = engine(pixels)
            reading_decisions=getattr(engine.text_rec,'decisions',[])
            reading_decisions=list(reading_decisions) if isinstance(reading_decisions,list) else []
            if language in ('ja','zh','zt'):
                from cjk_ocr import recover_japanese_columns
                result=recover_japanese_columns(tile,result,engine,language)
            if compact:
                other, _ = compact(pixels)
                def korean_coverage(items):
                    return sum(sum('\uac00'<=char<='\ud7af' for char in text)*float(confidence) for _,text,confidence in items or [])
                if korean_coverage(other)>korean_coverage(result):result=other
            # Re-reading one weak column mutates the recognizer's last batch.
            # Preserve the original decisions for the other columns in this tile.
            used_decisions=set()
            for points, text, confidence in result or []:
                match=next((i for i,item in enumerate(reading_decisions) if i not in used_decisions and item['selected']==text and abs(item['confidence']-float(confidence))<.01),None)
                metadata=reading_decisions[match] if match is not None else {}
                if match is not None:used_decisions.add(match)
                column_reads=getattr(engine,'column_reads',[])
                if isinstance(column_reads,list):
                    metadata=next((item for item in column_reads if item['selected']==text and item['rect']==rect_of(points)),metadata)
                line_language=metadata.get('language',language)
                rect = rect_of(points)
                vertical = line_language in ("zh", "zt", "ja") and rect[3]-rect[1] > 1.8*(rect[2]-rect[0])
                if vertical and confidence < .78:
                    candidate = self._vertical_text(tile, rect, engine=engine)
                    # A fallback must improve recognition without dropping most glyphs.
                    if candidate and candidate[1]>=max(.75,float(confidence)+.06) and len(candidate[0])>=len(text)*.75:
                        text, confidence = candidate
                        metadata=getattr(engine.text_rec,'metadata',lambda *args:{})(text,confidence)
                elif line_language == "ko" and confidence < .75:
                    # The detector sometimes crops the first Hangul glyph too
                    # tightly. Re-read that box with surrounding white margin.
                    pad=max(8,(rect[3]-rect[1])//5)
                    crop=tile.crop((max(0,rect[0]-pad),max(0,rect[1]-pad),min(tile.width,rect[2]+pad),min(tile.height,rect[3]+pad)))
                    candidates,_=engine.text_rec([np.asarray(crop)[:, :, ::-1].copy()])
                    if candidates and candidates[0][1]>confidence:text,confidence=candidates[0]
                if confidence < (.58 if line_language == "en" else .5) or not re.search(r"[A-Za-z]{2}|[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", text):
                    continue
                if line_language == "en" and sum(c.isascii() for c in text) / max(1, len(text)) < .8:
                    continue
                shifted = [[float(p[0])/scale+left, float(p[1])/scale+top] for p in points]
                rect = rect_of(shifted)
                if any(overlap_ratio(rect, line["rect"]) > .6 for line in lines):
                    continue
                line={"points": shifted, "rect": rect, "text": text, "confidence": float(confidence), "vertical": vertical,'language':line_language}
                pending_columns=getattr(engine,'column_pending',[])
                pending=next((item for item in pending_columns if overlap_ratio(rect_of(points),item['rect'])>.7),None) if isinstance(pending_columns,list) else None
                if pending:line.update(ocr_unresolved=True,ocr_coverage_reason=pending['reason'])
                if metadata.get('unresolved'):line['ocr_unresolved']=True
                if line_language in LATIN and isinstance(metadata.get('reading'),dict) and metadata['reading']:
                    line['ocr_reading']=metadata['reading']
                if line_language in ('zh','zt','ja'):
                    if confidence<.7 or (len(re.findall(r'[\u3040-\u30ff\u3400-\u9fff]',text))==1 and confidence<.86):line['ocr_unresolved']=True
                    reading=metadata.get('reading',metadata)
                    if isinstance(reading,dict) and reading:
                        line['ocr_reading']=reading
                        if reading.get('ambiguous') or (reading.get('weak_glyph') and not reading.get('stable_recheck')):line['ocr_unresolved']=True
                        elif reading.get('weak_glyph'):line['ocr_verified_borderline']=True
                lines.append(line)
            tile.close()
        return sorted(lines, key=lambda item: (item["rect"][1], item["rect"][0]))

    def _vertical_text(self, tile, rect, engine=None):
        from cjk_ocr import vertical_strip
        strip=vertical_strip(tile,rect)
        if strip is None:return None
        result, _ = (engine or self.ocr).text_rec([np.asarray(strip)[:, :, ::-1].copy()])
        return result[0] if result else None

    def reread_uncertain_lines(self,image,lines,cancel,budget=15.,direct_first=False):
        """Retry only doubtful rows, retaining complete source anchors."""
        from cjk_ocr import comparison_text
        from opencc import OpenCC
        norm=OpenCC('t2s');began=time.monotonic();attempts=0
        def native_consensus(old,window):
            if old.get('language') not in ('zh','zt'):return False
            try:
                rec=self.ocr_regions.text_rec if self.ocr_regions is not None else self.ocr.text_rec
                guard=rec._model(old['language'])[1] if hasattr(rec,'_model') else rec
                if not hasattr(guard,'repair_disagreement'):return False
                tile=image.crop(window);pixels=np.asarray(tile)[:,:,::-1].copy();tile.close()
                reading=old.get('ocr_reading') or {}
                value,_=guard.repair_disagreement(pixels,(old['text'],old['confidence']),
                    (reading.get('other',old['text']),reading.get('other_confidence',old['confidence'])),enhance=True)
                if value is None:return False
                from cjk_ocr import minimum_glyph
                old['ocr_before_retry']={'text':old['text'],'reading':reading,'confidence':old['confidence'],'rect':list(old['rect'])}
                from cjk_ocr import native_count
                if native_count(value[0])>native_count(old['text']):
                    # Recovered edge glyphs must also be inside the renderer's
                    # cleanup box. Vertical extent remains the detected row.
                    left,top,right,bottom=old['rect'];old['rect']=[window[0],top,window[2],bottom]
                    old['points']=[[window[0],top],[window[2],top],[window[2],bottom],[window[0],bottom]]
                old.update(text=value[0],confidence=float(value[1]),ocr_retry='native-row-two-view-consensus',
                    ocr_reading={'disagreement_recheck':True,'ambiguous':False,'weak_glyph':False,'minimum_glyph':minimum_glyph(value),
                                 'detailed_consensus':dict(guard.last_disagreement),'repair_window':list(window)})
                old.pop('ocr_unresolved',None);old.pop('ocr_retry_deferred',None)
                return True
            except (OSError,RuntimeError,ValueError):return False
        for old in list(lines):
            if not old.get('ocr_unresolved'):continue
            if time.monotonic()-began>=budget:
                old['ocr_retry_deferred']=True;continue
            window=reread_window(image,old,lines)
            attempts+=1
            check_cancel(cancel)
            if direct_first and native_consensus(old,window):continue
            if time.monotonic()-began>=budget:
                old['ocr_retry_deferred']=True;continue
            values=self.recognise(image,cancel,[window],scale=2)
            valid=[]
            for candidate in values:
                if candidate.get('ocr_unresolved') or candidate.get('language')!=old.get('language') or overlap_ratio(candidate['rect'],old['rect'])<.7:continue
                same=comparison_text(candidate['text'],norm)==comparison_text(old['text'],norm)
                reading=candidate.get('ocr_reading') or {}
                verified=reading.get('disagreement_recheck') or reading.get('local_glyph_recheck') or reading.get('short_glyph_recheck')
                if same or verified:valid.append(candidate)
            # One row must not be replaced by a fragment or two overlapping guesses.
            if len(valid)==1:
                candidate=valid[0];old['ocr_before_retry']={'text':old['text'],'reading':old.get('ocr_reading'),'confidence':old['confidence']}
                old.update(text=candidate['text'],confidence=candidate['confidence'],ocr_reading=candidate.get('ocr_reading',{}),ocr_retry='padded-2x')
                old.pop('ocr_unresolved',None);old.pop('ocr_retry_deferred',None)
            elif not direct_first and time.monotonic()-began<budget:native_consensus(old,window)
        return attempts

    def text_coverage_regions(self,image,regions,cancel):
        """A text detector complements balloon proposals without doing page MT."""
        if not regions:return regions,True
        found=list(regions);seen=0
        if getattr(self,'ocr_regions',None) is None:
            self.ocr_regions=make_ocr(self.language,{**self.ocr_options,'det_limit_side_len':960,'det_limit_type':'max','intra_op_num_threads':getattr(self,'region_ocr_threads',2)})
        tile_height=max(image.width,round(image.width*1.5));step=max(1,round(tile_height*.85));top=0
        while True:
            check_cancel(cancel);bottom=min(image.height,top+tile_height)
            tile=image.crop((0,top,image.width,bottom));scale=min(1.,960/max(tile.size))
            if scale<1:
                smaller=tile.resize((max(1,round(tile.width*scale)),max(1,round(tile.height*scale))),Image.Resampling.BICUBIC);tile.close();tile=smaller
            boxes,_=self.ocr_regions.text_det(np.asarray(tile)[:,:,::-1].copy()) if getattr(self,'ocr_regions',None) is not None else self.ocr.text_det(np.asarray(tile)[:,:,::-1].copy())
            tile.close()
            for points in boxes if boxes is not None else []:
                box=rect_of([[float(p[0])/scale,float(p[1])/scale+top] for p in points]);seen+=1
                if box[2]-box[0]<8 or box[3]-box[1]<6:continue
                if any(overlap_ratio(box,r['box'])>.7 for r in found if r['cls'] in (1,2)):continue
                found.append({'cls':2,'box':box,'score':.65,'proposal':'page-text-detector'})
            if bottom==image.height:break
            top+=step
        # Newly found caption rows need one paragraph identity, not one region
        # per detected line. Existing balloon/text proposals stay separate.
        combined=[r for r in found if r.get('proposal')!='page-text-detector']
        paragraphs=[]
        for region in sorted((r for r in found if r.get('proposal')=='page-text-detector'),key=lambda r:(r['box'][1],r['box'][0])):
            x1,y1,x2,y2=region['box'];height=y2-y1;match=None
            for previous in paragraphs:
                a,b,c,d=previous['box'];row=min(previous['row_height'],height)
                xover=max(0,min(x2,c)-max(x1,a))/max(1,min(x2-x1,c-a))
                if xover>=.5 and -row*.4<=y1-d<=row*1.5 and .55<=height/previous['row_height']<=1.8:
                    match=previous;break
            if match:match['box']=[min(match['box'][0],x1),match['box'][1],max(match['box'][2],x2),max(match['box'][3],y2)]
            else:paragraphs.append({**region,'row_height':height})
        return combined+paragraphs,True

    def translate(self, text: str) -> str:
        return self.translate_many_cpu([text])[0]

    def translate_many_cpu(self, texts, cancel=None, language=None):
        """Translate uncached dialogues together, preserving per-dialogue output."""
        language=language or self.language
        if language in ("zh", "zt") and getattr(self,"simplify",None) is None:
            from opencc import OpenCC
            self.simplify=OpenCC("t2s")
        pivot=self._init_cpu(language)
        results = [None] * len(texts);missing = {};pending = []
        for index, text in enumerate(texts):
            normalised = re.sub(r"\s+", " ", text).strip()
            if language == "ko":
                # Korean OCR may omit a space after sentence punctuation.
                normalised = re.sub(r"([.!?。！？])(?=[\uac00-\ud7af])", r"\1 ", normalised)
            if language == "en" and normalised.isupper():normalised = normalised.capitalize()
            if language=='es':
                from language_detection import translation_case
                normalised=translation_case(normalised,language)
            key=(language,normalised)
            if key in self.cache:
                self.cache.move_to_end(key);results[index] = self.cache[key]
            else:
                if key not in missing:missing[key] = [];pending.append(key)
                missing[key].append(index)
        if pending:
            if cancel is not None:check_cancel(cancel)
            sources = [self.simplify.convert(text) if language in ("zh", "zt") else text for _,text in pending]
            english = pivot.translate_many(sources,cancel) if pivot else sources
            translated = self.to_vietnamese.translate_many(english,cancel)
            for key, output in zip(pending,translated):
                self.cache[key] = output
                for index in missing[key]:results[index] = output
            while len(self.cache)>5000:self.cache.popitem(last=False)
        return results

    supports_prefetch = True
    supports_analysis_cache = True
    supports_region_resume = True
    supports_retranslation = True
    def _yield_reader(self,cancel):
        from runtime_policy import yield_reader
        self.reader_wait_seconds=getattr(self,'reader_wait_seconds',0.)+yield_reader(getattr(self,'reader_until',None),getattr(self,'performance_profile',None),cancel)

    def process(self, source: Path, target: Path, cancel: threading.Event, next_source=None, force_ocr=False,preserve_groups=None,resume_ocr=False,reuse_ocr=None):
        try:
            return self._process(source, target, cancel, next_source, force_ocr,preserve_groups,resume_ocr,reuse_ocr)
        except Cancelled:
            self.cancel_prefetch()
            raise

    def _process(self, source, target, cancel, next_source, force_ocr=False,preserve_groups=None,resume_ocr=False,reuse_ocr=None):
        from measurement import tick,span
        process_tick=tick();trace=[]
        process_started=time.perf_counter()
        self.reader_wait_seconds=0.;self._yield_reader(cancel)
        waited = time.perf_counter()
        analysed = None if resume_ocr or reuse_ocr is not None else self._take_prefetch(source, cancel, force_ocr=force_ocr)
        waited = round(time.perf_counter()-waited, 3)
        if reuse_ocr is not None:
            with Image.open(source) as opened:image=opened.convert('RGB')
            groups=copy.deepcopy(reuse_ocr)
            for g in groups:
                for key in ('preserved_translation','translation_rejected','unchanged_original','context_snapshot','translation_evidence'):
                    g.pop(key,None)
            analysed={'image':image,'groups':groups,'language':self.language,'timings':{'ocr_seconds':0.,'saved_ocr_reused':True}}
        elif analysed is None:
            analysed = self.analyse(Path(source), cancel, force_ocr=force_ocr,repair_only=True) if resume_ocr else self.analyse(Path(source), cancel, force_ocr=force_ocr)
        elif waited > .01:
            analysed["timings"]["prefetch_wait_seconds"] = waited
        prefetch = os.environ.get("TRUYENDICH_PREFETCH", "auto")
        if next_source and prefetch != "0" and (prefetch == "1" or (self.gpu and not self.gpu_failure)):
            # OCR of the following page overlaps GPU translation of this one;
            # with CPU translation both would compete for the same cores.
            self.prefetch(next_source,force_ocr=force_ocr)
        image, groups = analysed["image"], analysed["groups"]
        if analysed.get('prefetched') and 'raw_lines' in analysed:
            # Glossary may have changed after OCR was prefetched. Rebuild
            # source text from raw lines with the current protected terms.
            regroup_started=time.perf_counter();groups=group_multilingual_lines(image,analysed['raw_lines'],self.language,analysed.get('regions'))
            analysed['timings']['grouping_seconds']=round(time.perf_counter()-regroup_started,3)
        translation_language = analysed.get('language',self.language)
        from ocr_audit import label_groups,reconcile_identities
        from data import digest_file,chapter_file
        if not preserve_groups:
            try:
                manifest=load_manifest(Path(target).parent)
                old_page=next(p for p in manifest['pages'] if p.get('source')==Path(source).name)
                if old_page.get('details'):groups=reconcile_identities(groups,load_groups(chapter_file(Path(target).parent,old_page['details'])))
            except (OSError,ValueError,KeyError,StopIteration):pass
        label_groups(groups,digest_file(source))
        from story_terms import resolve
        try:
            manifest=load_manifest(Path(target).parent)
            terms,notes,story_id=resolve(Path(target).parent,manifest,frozen=True)
        except (OSError,ValueError):
            manifest={};terms=load_terms();notes=translation_notes() or {};story_id=None
        from reading_layout import order_groups,scenes
        groups=order_groups(groups,(manifest.get('translation_config') or {}).get('reading_direction','vertical'))
        scenes(groups,digest_file(source))
        if preserve_groups:
            from ocr_audit import retain_completed
            groups=retain_completed(groups,preserve_groups,terms)
            label_groups(groups,digest_file(source))
        if (analysed.get('language_evidence') or {}).get('unsupported'):
            for group in groups:group.update(ocr_unresolved=True,language_unsupported=analysed['language_evidence']['unsupported'])
        trace.extend(analysed.get('trace',[]));stage_tick=tick()
        # Rebuild the timeline from committed earlier pages. This also works
        # after restarting the app or jumping straight to a later page.
        chapter_title, self.page_context = chapter_translation_context(Path(target).parent, source=source)
        preferences = load_style()
        if chapter_title:notes = {**(notes or {}), "chapter_title": chapter_title}
        try:
            from context_store import packet
            folder=Path(target).parent
            manifest=load_manifest(folder)
            page_index=next((i for i,p in enumerate(manifest['pages']) if p.get('source')==Path(source).name),0)
            context_packet=packet(folder,page_index,groups,(manifest.get('translation_config') or {}).get('context_mode',preferences['context_mode']))
            notes={**(notes or {}),'context_packet':context_packet}
            if context_packet.get('scene_start',0)>page_index:self.page_context=[]
        except (OSError,ValueError,TypeError,KeyError):
            context_packet=None
        trace.append(span('context_preferences',stage_tick));stage_tick=tick()
        if preferences["sfx_keep"]:
            # Sound effects outside speech bubbles stay as drawn (editor can still translate them).
            for group in groups:
                if looks_like_sfx(group, group.get('language',translation_language)):
                    group["keep_original"] = True;group["sfx"] = True
        blocked=set()
        for index,group in enumerate(groups):
            if group.get('ocr_unresolved') and not group.get('manual'):
                # Keep the source pixels rather than inventing a translation
                # from unresolved OCR. A manual correction can translate it.
                group['low_confidence']=True;blocked.add(index)
        selected=[i for i in range(len(groups)) if i not in blocked and not groups[i].get('keep_original') and not groups[i].get('preserved_translation')]
        sources=[groups[i]['source'] for i in selected]
        if context_packet:notes={**(notes or {}),'dialogue_ids':[context_packet['group_ids'][i] for i in selected],
                                'reference_excluded':[j for j,i in enumerate(selected) if groups[i].get('context_exclude')]}
        from language_detection import infer_source_language
        batches={}
        for position,index in enumerate(selected):
            code=groups[index].get('language_override') or infer_source_language(groups[index]['source'],groups[index].get('language') or translation_language)
            groups[index]['language']=code
            from language_detection import script_counts,detect_latin_language,LATIN
            counts=script_counts(groups[index]['source'])
            local=detect_latin_language(groups[index]['source'],code) if code in LATIN else {}
            groups[index]['language_selection']={'language':code,'script_counts':counts,'reason':'reader_override' if groups[index].get('language_override') else local.get('reason','native_script'),
                                                  'candidates':local.get('candidates',[]),'edition_hint':self.language}
            batches.setdefault(code,[]).append(position)
        outputs=[None]*len(selected);partial=[];batch_stats=[];per_group={};snapshots={};evidence={};terms_by_language={}
        for code,positions in batches.items():
            check_cancel(cancel)
            local_terms=resolve(Path(target).parent,manifest,frozen=True,language=code)[0] if story_id else terms
            terms_by_language[code]=local_terms
            batch_notes=dict(notes or {})
            if context_packet:
                batch_notes['dialogue_ids']=[context_packet['group_ids'][selected[j]] for j in positions]
                batch_notes['reference_excluded']=[k for k,j in enumerate(positions) if groups[selected[j]].get('context_exclude')]
            values,stats,fallbacks=self._translate_language_batch([sources[j] for j in positions],code,cancel,local_terms,batch_notes,self.page_context)
            if len(values)!=len(positions):raise RuntimeError('Bộ dịch trả thiếu ô thoại; chưa lưu trang.')
            batch_stats.append(stats)
            for k,(position,value) in enumerate(zip(positions,values)):
                outputs[position]=value
                actual='cpu' if k in fallbacks else stats['backend']
                per_group[selected[position]]=(actual,'Argos / CTranslate2' if actual=='cpu' else stats['model'])
                snapshot=(stats.get('context_snapshots') or {}).get(str(k))
                if snapshot:snapshots[str(position)]=snapshot
                entry=(stats.get('translation_evidence') or {}).get(str(k))
                if entry:evidence[selected[position]]=entry
                if k in fallbacks:partial.append(position)
        self.stats=dict(batch_stats[0]) if batch_stats else {'backend':'gpu' if self.gpu else 'cpu','model':'Hy-MT2' if self.gpu else 'Argos / CTranslate2'}
        if len(batch_stats)>1:
            for key in ('translation_seconds','cache_hits','requests','prompt_tokens','generated_tokens','cpu_fallback_groups','cpu_fallback_seconds'):
                if any(key in item for item in batch_stats):self.stats[key]=sum(item.get(key,0) for item in batch_stats)
            self.stats['backend']='gpu' if any(item['backend']=='gpu' for item in batch_stats) else 'cpu'
            self.stats['language_batches']=[{'language':code,**{k:v for k,v in stats.items() if k not in ('context_snapshots','trace')}} for code,stats in zip(batches,batch_stats)]
        self.stats['context_snapshots']=snapshots
        self.stats['translation_config_revision']=(manifest.get('translation_config') or {}).get('revision','')
        self.stats['story_id']=story_id
        self.stats['source_languages']=list(dict.fromkeys(group.get('language',translation_language) for group in groups))
        self.stats['mixed_languages']=len(self.stats['source_languages'])>1
        self.stats['ocr_verified_groups']=sum(any(line.get('ocr_verified_borderline') for line in g.get('lines',[])) for g in groups)
        partial=[selected[i] for i in partial]
        expanded=[group.get('translation',group['source']) if group.get('preserved_translation') else group['source'] for group in groups]
        for index,output in zip(selected,outputs):expanded[index]=output
        outputs=expanded
        if blocked:self.stats['ocr_blocked_groups']=len(blocked)
        if 'en' in self.stats['source_languages']:
            from ocr_orientation import ENGLISH_REVISION
            self.stats['english_revision']=ENGLISH_REVISION
        self.stats['render_revision']=RENDER_REVISION
        from language_detection import LANGUAGE_REVISION
        from cjk_ocr import CJK_REVISION
        from ocr_audit import REVISION as AUDIT_REVISION
        self.stats.update(language_revision=LANGUAGE_REVISION,cjk_revision=CJK_REVISION,audit_revision=AUDIT_REVISION,source_language=translation_language)
        from translation_validation import SEMANTIC_REVISION
        self.stats['semantic_guard_revision']=SEMANTIC_REVISION
        if 'ko' in self.stats['source_languages']:
            from ocr_orientation import KOREAN_REVISION
            self.stats['korean_revision'] = KOREAN_REVISION
        if analysed.get('language_evidence'):self.stats['language_evidence']=analysed['language_evidence']
        if translation_language!=self.language:self.stats['language_corrected_from']=self.language
        trace.append(span('translation',stage_tick,backend=self.stats.get('backend'),cache_hits=self.stats.get('cache_hits',0)))
        for index, (group, output) in enumerate(zip(groups, outputs)):
            backend,model=per_group.get(index,(group.get('translation_backend','saved'),group.get('translation_model','Bản đã lưu')) if group.get('preserved_translation') else ('original','Ảnh gốc'))
            group.update(translation=output if isinstance(output,str) else '', translation_backend=backend, translation_model=model)
            if output is None and index in selected:group.update(translation_rejected='unusable_mt_result',low_confidence=True)
            if index in evidence:group['translation_evidence']=evidence[index]
            if index in selected:
                snapshot=(self.stats.get('context_snapshots') or {}).get(str(selected.index(index)))
                if snapshot:group['context_snapshot']=snapshot
            if preferences["font"] and not group.get('preserved_translation'):
                group["font"] = preferences["font"]
        for code,positions in batches.items():apply_terms([groups[selected[j]] for j in positions],terms_by_language[code])
        # GPU and CPU outputs share this final narrow semantic check. A CPU
        # fallback must not silently restore the very error rejected by GPU.
        from translation_validation import check_generated_translation
        for index in selected:
            group=groups[index]
            issue=check_generated_translation(group,group.get('language',translation_language),terms_by_language.get(group.get('language'),terms))
            if issue:
                self.stats['semantic_rejected_groups']=self.stats.get('semantic_rejected_groups',0)+1
        self.page_context = (self.page_context + [{'source': g['source'], 'vietnamese': g['translation']} for g in groups if g.get('source') and g.get('translation') and (not g.get('ocr_unresolved') or g.get('manual'))])[-6:]
        check_cancel(cancel)
        self._yield_reader(cancel)
        started = time.perf_counter()
        stage_tick=tick()
        rendered = render_translation(image, groups)
        check_cancel(cancel)
        trace.append(span('render_cleanup_draw',stage_tick));stage_tick=tick()
        for index,group in enumerate(groups):trace.extend({**entry,'dialogue':index} for entry in group.get('render_trace',[]))
        render_seconds=time.perf_counter()-started;started=time.perf_counter()
        atomic_image(rendered, target)
        rendered.close();image.close()
        trace.append(span('save',stage_tick));trace.append(span('page_wall',process_tick,width=analysed['image'].width,height=analysed['image'].height,dialogues=len(groups)))
        self.stats.update(analysed["timings"], prefetched=analysed.get("prefetched", False), render_seconds=round(render_seconds,3), save_seconds=round(time.perf_counter()-started,3), cleanup_mode=preferences["cleanup_mode"], process_seconds=round(time.perf_counter()-process_started,3), reader_wait_seconds=round(self.reader_wait_seconds,3), cleanup_seconds=round(sum(g.get('cleanup_seconds',0) for g in groups),3), text_layout_seconds=round(sum(g.get('draw_seconds',0) for g in groups),3), cleanup_cache_hits=sum(bool(g.get('cleanup_cache_hit')) for g in groups))
        self.stats['trace']=trace
        # Rendering sets unchanged_original and layout flags. Count success only
        # after those decisions, otherwise a rejected MT answer looks complete.
        from ocr_audit import ledger
        from data import digest_file
        audit=ledger(groups,analysed.get('regions'),digest_file(source),self.stats)
        self.stats['completion']=audit['summary'];self.stats['coverage_ledger']=audit
        return groups

    def _translate_language_batch(self,sources,translation_language,cancel,terms,notes,prior):
        outputs = None
        partial = []
        selected_gpu=self.gpu
        if self.gpu and translation_language!=self.language:
            if translation_language not in self.gpu_overrides:
                from gpu_runtime import GPUTranslator
                translator=GPUTranslator(self.gpu.configuration,translation_language,storage_path().parent/'gpu-translations.sqlite3')
                translator.on_request=self._on_gpu_request
                self.gpu_overrides[translation_language]=translator
                if translation_language=='en':self.gpu_english=translator
            selected_gpu=self.gpu_overrides[translation_language]
        if self.gpu and not self.gpu_failure:
            from gpu_runtime import GPUError
            try:
                from translation_provider import LocalTextProvider,Capabilities,requests_for,validate_results
                requests=requests_for(sources,translation_language,(notes or {}).get('dialogue_ids',[]))
                provider=LocalTextProvider(selected_gpu.translate_many,Capabilities((translation_language,),context=True))
                outputs=validate_results(requests,provider.run(requests,cancel,terms=terms,prior=prior,notes=notes))
                self.stats = dict(selected_gpu.last_stats)
            except GPUError as exc:
                self.gpu_failure = str(exc)
                outputs = None
        if outputs is None:
            cpu_started = time.perf_counter()
            from translation_provider import LocalTextProvider,Capabilities,requests_for,validate_results
            requests=requests_for(sources,translation_language,(notes or {}).get('dialogue_ids',[]))
            provider=LocalTextProvider(lambda texts,event:self.translate_many_cpu(texts,event,translation_language),Capabilities((translation_language,),max_batch=5000))
            outputs=validate_results(requests,provider.run(requests,cancel)) if sources else []
            self.stats = {'backend':'cpu','model':'Argos / CTranslate2','pivot':translation_language!='en','translation_seconds':round(time.perf_counter()-cpu_started,3)}
            if self.gpu_failure:self.stats['fallback_reason'] = self.gpu_failure
        elif any(output is None for output in outputs):
            # A single unusable model answer only moves that dialogue to CPU.
            cpu_started = time.perf_counter()
            partial = [index for index, output in enumerate(outputs) if output is None]
            replacements = self.translate_many_cpu([sources[index] for index in partial],cancel,translation_language)
            for index, replacement in zip(partial,replacements):outputs[index] = replacement
            self.stats['cpu_fallback_groups'] = len(partial)
            self.stats['cpu_fallback_seconds'] = round(time.perf_counter()-cpu_started, 3)
            self.stats['partial_fallback_reason'] = selected_gpu.last_stats.get('group_failure', 'GPU trả kết quả không dùng được cho một số ô.')
        return outputs,dict(self.stats),partial

    def analyse(self, source: Path, cancel, force_ocr=False,repair_only=False):
        """OCR and grouping only; safe to run ahead while another page translates."""
        from processing_cache import current,identity,key
        from data import digest_file
        import models
        from measurement import tick,span
        trace=[];stage_tick=tick()
        started = time.perf_counter()
        with Image.open(source) as opened:
            image = opened.convert("RGB")
        opened_seconds = time.perf_counter()-started;started = time.perf_counter()
        trace.append(span('image_open_decode',stage_tick));stage_tick=tick()
        model_files=[assets_path()/name for name in ('en_rec.onnx','latin_PP-OCRv5_rec_mobile.onnx','chinese_cht_PP-OCRv3_rec_mobile.onnx','japan_PP-OCRv4_rec_mobile.onnx','korean_PP-OCRv5_rec_mobile.onnx')]
        import rapidocr_onnxruntime
        from importlib.metadata import version
        model_files.extend(sorted((Path(rapidocr_onnxruntime.__file__).parent/'models').glob('*.onnx')))
        for name,spec in models.MODELS.items():
            if name in ('detector','manga_ocr','chinese_detail'):
                model_files.extend(models.model_path(name,item['name']) for item in spec['files'])
                model_files.append(models.models_root()/name/'verified.json')
        from ocr_orientation import ENGLISH_REVISION,KOREAN_REVISION
        from cjk_ocr import CJK_REVISION
        from mixed_ocr import REVISION as MIXED_REVISION
        from language_detection import LANGUAGE_REVISION,LATIN,latin_script_page,detect_latin_language
        from ocr_audit import REVISION as AUDIT_REVISION
        revisions=[LANGUAGE_REVISION,ENGLISH_REVISION,CJK_REVISION,MIXED_REVISION,AUDIT_REVISION]
        revisions.append(KOREAN_REVISION)
        cache_key=key('ocr-raw-v5-language',*revisions,digest_file(source),self.language,self.ocr_options,self.region_ocr_threads,version('rapidocr-onnxruntime'),identity(model_files),load_style()['full_scan'],os.environ.get('TRUYENDICH_DETECTOR','1'),os.environ.get('TRUYENDICH_MANGA_OCR','1'))
        cache=current();cached=None if force_ocr and not repair_only else cache.get_json(cache_key)
        cache_lookup_seconds=time.perf_counter()-started
        trace.append(span('ocr_cache_lookup',stage_tick,hit=cached is not None));stage_tick=tick()
        if isinstance(cached,dict) and cached.get('size')==list(image.size) and isinstance(cached.get('lines'),list) and isinstance(cached.get('language'),str):
            try:
                check_cancel(cancel);started=time.perf_counter();resume_seconds=0.;resumed=0;missing_retries=0
                if repair_only:
                    with self._ocr_lock:
                        retry_started=time.monotonic();resumed=self.reread_uncertain_lines(image,cached['lines'],cancel,budget=8.,direct_first=True)
                        for window in missing_ocr_windows(image,cached.get('regions'),cached['lines']):
                            if time.monotonic()-retry_started>=8:break
                            check_cancel(cancel);missing_retries+=1
                            for line in self.recognise(image,cancel,[window],scale=2):
                                if not any(overlap_ratio(line['rect'],old['rect'])>.6 for old in cached['lines']):cached['lines'].append(line)
                        cached['lines'].sort(key=lambda line:(line['rect'][1],line['rect'][0]))
                    resume_seconds=time.perf_counter()-started
                    cached['unread_text_regions']=len(missing_ocr_windows(image,cached.get('regions'),cached['lines']))
                    cache.put_json(cache_key,cached)
                    started=time.perf_counter()
                groups=group_multilingual_lines(image,cached['lines'],self.language,cached.get('regions'))
                if (cached.get('language_evidence') or {}).get('unsupported'):
                    for group in groups:group.update(ocr_unresolved=True,language_unsupported=cached['language_evidence']['unsupported'])
                trace.append(span('grouping',stage_tick))
                return {'image':image,'groups':groups,'raw_lines':cached['lines'],'regions':cached.get('regions'),'language':cached['language'],'language_evidence':cached.get('language_evidence'),'trace':trace,'timings':{'image_open_seconds':round(opened_seconds,3),'ocr_seconds':round(resume_seconds,3),'detect_seconds':0.,'grouping_seconds':round(time.perf_counter()-started,3),'ocr_cache_hit':True,'ocr_resume':repair_only,'ocr_line_retries':resumed,'ocr_coverage_retries':missing_retries,'ocr_cache_lookup_seconds':round(cache_lookup_seconds,3),'ocr_mode':cached.get('mode','cache'),'coverage_scan_complete':cached.get('coverage_scan_complete',False),'unread_text_regions':cached.get('unread_text_regions',0)}}
            except (KeyError,TypeError,ValueError):pass
        started=time.perf_counter()
        regions, windows = None, None
        cacheable = True
        if not load_style()["full_scan"] and os.environ.get("TRUYENDICH_DETECTOR", "1") != "0":
            import detector
            if detector.available():
                try:
                    regions = detector.detect(image, cancel=cancel)
                except Cancelled:
                    raise
                except Exception:
                    import logging
                    logging.exception("Bubble detector failed; scanning the whole page")
                    regions = None
                    cacheable = False
                windows = ocr_windows(image, regions) if regions else None
        coverage_scan_complete=False
        if regions:
            try:
                with self._ocr_lock:regions,coverage_scan_complete=self.text_coverage_regions(image,regions,cancel)
                windows=ocr_windows(image,regions)
            except Cancelled:raise
            except Exception:
                import logging
                logging.exception('Complementary text detection failed; retain pending coverage')
        detect_seconds = time.perf_counter()-started;started = time.perf_counter()
        trace.append(span('detect',stage_tick));stage_tick=tick()
        mode = "regions" if windows else "page"
        with self._ocr_lock:
            lines = self.recognise(image, cancel, windows)
            retry_started=time.monotonic();line_retries=self.reread_uncertain_lines(image,lines,cancel,budget=8.)
            if not regions:coverage_scan_complete=True
            retries=missing_ocr_windows(image,regions,lines)
            retry_count=0
            for window in retries:
                if time.monotonic()-retry_started>=8:break
                check_cancel(cancel);retry_count+=1
                recovered=self.recognise(image,cancel,[window],scale=2)
                for line in recovered:
                    if not any(overlap_ratio(line['rect'],old['rect'])>.6 for old in lines):lines.append(line)
                lines.sort(key=lambda item:(item['rect'][1],item['rect'][0]))
                mode+=' + coverage retry'
        if regions and os.environ.get('TRUYENDICH_MANGA_OCR','1')!='0':
            import mangaocr
            if mangaocr.available():
                japanese=[]
                for region in regions:
                    inside=[line for line in lines if overlap_ratio(line['rect'],region['box'])>.8]
                    if inside and all(line.get('language')=='ja' for line in inside):japanese.append(region)
                if japanese:
                    advanced=manga_lines(image,japanese,cancel)
                    if advanced:
                        # The detector can report both free-text and balloon
                        # text boxes over the same Japanese caption.
                        unique=[]
                        for line in advanced:
                            if not any(overlap_ratio(line['rect'],old['rect'])>.8 for old in unique):unique.append(line)
                        advanced=unique
                        covered=[line['rect'] for line in advanced]
                        lines=[line for line in lines if not any(overlap_ratio(line['rect'],box)>.8 for box in covered)]
                        lines.extend({**line,'language':'ja'} for line in advanced);mode+=' + Japanese manga OCR'
        unread_count=len(missing_ocr_windows(image,regions,lines))
        recognised_language=self.language
        evidence={'reason':'per-region-script-and-language'}
        ocr_seconds = time.perf_counter()-started;started = time.perf_counter()
        trace.append(span('ocr',stage_tick));stage_tick=tick()
        groups = group_multilingual_lines(image, lines, self.language, regions)
        if groups:recognised_language=max(dict.fromkeys(g['language'] for g in groups),key=lambda code:sum(len(g['source']) for g in groups if g['language']==code))
        if evidence and evidence.get('unsupported'):
            for group in groups:group.update(ocr_unresolved=True,language_unsupported=evidence['unsupported'])
        grouping_seconds=time.perf_counter()-started;check_cancel(cancel)
        trace.append(span('grouping',stage_tick))
        if cacheable:
            cache.put_json(cache_key,{'size':list(image.size),'lines':lines,'regions':regions,'language':recognised_language,'language_evidence':evidence,'mode':mode,'unread_text_regions':unread_count,'coverage_scan_complete':coverage_scan_complete})
        timings = {"image_open_seconds": round(opened_seconds,3), "ocr_seconds": round(ocr_seconds,3), "grouping_seconds": round(grouping_seconds,3), "ocr_mode": mode,'ocr_cache_hit':False,'ocr_cache_lookup_seconds':round(cache_lookup_seconds,3),'ocr_line_retries':line_retries,'coverage_scan_complete':coverage_scan_complete,'ocr_coverage_retries':retry_count,'ocr_coverage_deferred':len(retries)-retry_count,'unread_text_regions':unread_count}
        if regions is not None:
            timings.update(detect_seconds=round(detect_seconds,3), detected_regions=len(regions), ocr_windows=len(windows or []))
        return {"image": image, "groups": groups, 'raw_lines':lines,'regions':regions,"language":recognised_language, 'language_evidence':evidence,"timings": timings,'trace':trace}

    def prefetch(self, source, force_ocr=False):
        if getattr(self,'performance_profile',None) is not None and self.performance_profile.value==0 and time.monotonic()<self.reader_until.value:return False
        key = (str(Path(source).resolve()), bool(force_ocr))
        with self._prefetch_lock:
            if key in self._prefetch or self._prefetch_cancel.is_set():
                return False
            while len(self._prefetch) >= 2:
                self._prefetch.pop(next(iter(self._prefetch))).cancel()
            if self._pool is None:
                from concurrent.futures import ThreadPoolExecutor
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="TruyenDich-prefetch")
            self._prefetch[key] = self._pool.submit(self.analyse, Path(source), self._prefetch_cancel,force_ocr=force_ocr)
        return True

    def _take_prefetch(self, source, cancel, force_ocr=False):
        with self._prefetch_lock:
            future = self._prefetch.pop((str(Path(source).resolve()), bool(force_ocr)), None)
        if future is None:
            return None
        while not future.done():
            check_cancel(cancel)
            time.sleep(.02)
        try:
            value = future.result()
        except Exception:
            return None
        value["prefetched"] = True
        return value

    def cancel_prefetch(self):
        self._prefetch_cancel.set()
        with self._prefetch_lock:
            futures = list(self._prefetch.values());self._prefetch.clear()
        for future in futures:
            future.cancel()
        self._prefetch_cancel = threading.Event()


class CPUTranslator:
    """Argos / CTranslate2 only (no OCR), for re-translating single dialogues."""
    def __init__(self, language):
        self.language = language
        self.to_vietnamese = None
        self.pivot = None
        self.cpu_pivots = {}
        self.cache = OrderedDict()
        if language in ("zh", "zt"):
            from opencc import OpenCC
            self.simplify = OpenCC("t2s")
    _init_cpu = OfflineEngine._init_cpu
    translate = OfflineEngine.translate
    translate_many_cpu = OfflineEngine.translate_many_cpu
    def close(self):
        pass


class RegionReader:
    """OCR of one user-drawn box (editor 'add bubble' / 're-read source')."""
    def __init__(self, language):
        from rapidocr_onnxruntime import RapidOCR
        self.language = language
        self.ocr_options = ocr_options(language)
        self.ocr = make_ocr(language, self.ocr_options)
        self.ocr_compact = None
        self.ocr_regions = make_ocr(language, {**self.ocr_options, "intra_op_num_threads": min(2, self.ocr_options["intra_op_num_threads"]), "det_limit_side_len": 960, "det_limit_type": "max"})
    recognise = OfflineEngine.recognise
    _vertical_text = OfflineEngine._vertical_text

    def read(self, image, box):
        """Return (source text, lines in page coordinates) for box=[x1,y1,x2,y2]."""
        x1, y1, x2, y2 = (int(round(v)) for v in box)
        x1, y1, x2, y2 = max(0, x1), max(0, y1), min(image.width, x2), min(image.height, y2)
        if x2-x1 < 6 or y2-y1 < 6:
            raise ValueError("Vùng chọn quá nhỏ.")
        lines = reading_order(self.recognise(image, threading.Event(), [(x1, y1, x2, y2)]))
        if lines and all(line.get('language')=='ja' for line in lines) and os.environ.get('TRUYENDICH_MANGA_OCR','1')!='0':
            import mangaocr
            if mangaocr.available():
                advanced=manga_lines(image,[{'cls':1,'box':[x1,y1,x2,y2],'score':.9}],threading.Event())
                if advanced:lines=[{**line,'language':'ja'} for line in advanced]
        source = " ".join(line["text"] for line in lines)
        if self.language != "en":
            source = re.sub(r"(?<=[\u3040-\u30ff\u3400-\u9fff])\s+(?=[\u3040-\u30ff\u3400-\u9fff])", "", source)
        return source, lines

    def close(self):
        pass


GLOSSARY_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")


def glossary_dir():
    return storage_path().parent/"glossaries"


def _read_terms(path):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(value, dict) and isinstance(value.get("terms"), dict):
        value = value["terms"]
    return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(value, dict) else {}


def load_terms(glossary=None):
    """Common glossary plus the series glossary chosen in Settings (series wins on conflicts)."""
    terms = _read_terms(storage_path().parent/"glossary.json")
    if glossary is None:
        glossary = load_style().get("glossary", "")
    if glossary and GLOSSARY_ID.fullmatch(glossary):
        terms.update(_read_terms(glossary_dir()/(glossary + ".json")))
    return terms


def load_characters(glossary=None):
    """Character / pronoun notes of the chosen series glossary ("Jinwoo: nam, xưng tôi…")."""
    if glossary is None:
        glossary = load_style().get("glossary", "")
    if not glossary or not GLOSSARY_ID.fullmatch(glossary):
        return []
    try:
        value = json.loads((glossary_dir()/(glossary + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = value.get("characters") if isinstance(value, dict) else None
    return [str(item)[:200] for item in items if isinstance(item, str) and item.strip()][:30] if isinstance(items, list) else []


def load_story_context(glossary=None):
    """Reader-written series background for sense disambiguation, never a command."""
    if glossary is None:
        glossary = load_style().get("glossary", "")
    if not glossary or not GLOSSARY_ID.fullmatch(glossary):
        return ""
    try:
        value = json.loads((glossary_dir()/(glossary + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    context = value.get("context") if isinstance(value, dict) else None
    return context.strip()[:800] if isinstance(context, str) else ""


def translation_notes(glossary=None):
    """Notes for the GPU translator: style, relationships and series background."""
    style = load_style()["style"]
    notes = {}
    if style:
        notes["style"] = STYLES[style]
    characters = load_characters(glossary)
    if characters:
        notes["characters"] = characters
    context = load_story_context(glossary)
    if context:
        notes["story_context"] = context
    return notes or None


def chapter_translation_context(folder, *, source=None, index=None, limit=6):
    """Read only dialogue committed before this page; never leak later pages."""
    try:
        folder = Path(folder)
        manifest = load_manifest(folder)
        pages = manifest.get("pages", [])
        if index is None:
            name = Path(source).name if source is not None else None
            index = next((i for i, page in enumerate(pages) if page.get("source") == name), 0)
        title = manifest.get("title", "")
        title = title[:160] if isinstance(title, str) else ""
        from context_store import settings
        context_config=settings(folder)
        scene_start=context_config.get('scene_start',0) if context_config.get('mode')!='off' else 0
        if type(scene_start) is not int:scene_start=0
        recent = []
        for page in reversed(pages[max(0, index-12,scene_start):max(0, index)]):
            if page.get('state') not in (None,'done'):continue
            details = page.get("details")
            if not details:
                continue
            try:
                if page.get('revision'):
                    from data import digest_file
                    if digest_file(folder/details)!=page['revision']:continue
                groups = load_groups(folder / details)
            except (OSError, ValueError, TypeError):
                continue
            for group in reversed(groups):
                if page.get('use_original') or group.get('context_exclude'):continue
                source_text = group.get("source")
                translated = group.get("translation")
                if isinstance(source_text, str) and source_text.strip() and isinstance(translated, str) and translated.strip() and not group.get("keep_original") and (not group.get('ocr_unresolved') or group.get('manual')):
                    recent.append({"source": source_text, "vietnamese": translated})
                    if len(recent) >= limit:
                        return title, list(reversed(recent))
        return title, list(reversed(recent))
    except (OSError, ValueError, TypeError):
        return "", []


def terms_csv(text):
    """Parse 'source,vietnamese[,note]' rows (header optional, ; or tab also accepted)."""
    import csv, io
    sample = text[:2000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    terms = {}
    for row in csv.reader(io.StringIO(text), dialect):
        if len(row) < 2 or not row[0].strip() or not row[1].strip():
            continue
        if row[0].strip().lower() in ("source", "goc", "gốc", "chữ gốc", "original"):
            continue
        terms[row[0].strip()[:200]] = row[1].strip()[:200]
    return terms


STYLES = {
    "literal": "Stay close to the original wording and sentence structure while remaining grammatical Vietnamese.",
    "wuxia": "Wuxia/xianxia register: Sino-Vietnamese terms and pronouns (ta, ngươi, huynh, đệ, tỷ, muội, sư phụ, tiền bối) where they fit the relationship.",
}


def load_style():
    """Reader preferences for new pages: default font file and translation style."""
    try:
        value = json.loads((storage_path().parent/"translation-style.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    font = value.get("font") if isinstance(value.get("font"), str) and Path(value["font"]).name == value["font"] else ""
    style = value.get("style") if value.get("style") in STYLES else ""
    glossary = value.get("glossary") if isinstance(value.get("glossary"), str) and GLOSSARY_ID.fullmatch(value["glossary"]) else ""
    return {"font": font, "style": style, "full_scan": value.get("full_scan") is True, "prefetch": value.get("prefetch") is True, "glossary": glossary, "sfx_keep": value.get("sfx_keep") is True, "cleanup_mode": value['cleanup_mode'] if value.get('cleanup_mode') in ('fast','detail') else 'quality','performance':'throughput' if value.get('performance')=='throughput' else 'smooth',
            'context_mode':'auto' if value.get('context_mode')=='auto' else 'off'}


# Short onomatopoeia shapes per source language (BOOM!!, ドドド, 쾅, 砰).
SFX_SHAPES = {
    "en": re.compile(r"(?:[A-Z]{2,12}[!?.~…]*)(?:[\s-][A-Z]{2,12}[!?.~…]*)?"),
    "ja": re.compile(r"[\u3041-\u3096\u30a1-\u30faーッっ〜~!！?？…・]{1,8}"),
    "ko": re.compile(r"[\uac00-\ud7a3\u3131-\u318e~!！?？…]{1,5}"),
    "zh": re.compile(r"[\u4e00-\u9fff~!！?？…]{1,3}"),
}
SFX_SHAPES["zt"] = SFX_SHAPES["zh"]


def looks_like_sfx(group, language):
    """Heuristic: text outside any speech bubble that is short and shaped like a sound effect."""
    if group.get("bubble") or group.get("bubble_id"):
        return False
    text = re.sub(r"\s+", " ", str(group.get("source") or "")).strip()
    shape = SFX_SHAPES.get(language)
    return bool(shape and 0 < len(text) <= 16 and shape.fullmatch(text))


def apply_terms(groups, terms):
    for group in groups:
        source = group["source"].strip()
        exact = next((value for key, value in terms.items() if key.casefold() == source.casefold()), None)
        if exact is not None:
            group["translation"] = exact
            continue
        if not isinstance(group.get('translation'),str):continue
        for original, replacement in terms.items():
            pattern = re.escape(original)
            if re.fullmatch(r"[\w .'-]+", original, re.ASCII):
                pattern = r"\b"+pattern+r"\b"
            # Only names the model kept verbatim are replaced in the Vietnamese text.
            if re.search(pattern, source, re.I):
                group["translation"] = re.sub(pattern, lambda match: replacement, group["translation"], flags=re.I)


def reading_order(lines):
    if sum(bool(line.get("vertical")) for line in lines) > len(lines)/2:
        return sorted(lines, key=lambda line: (-line["rect"][0],line["rect"][1]))
    rows = []
    for line in sorted(lines, key=lambda line: (line["rect"][1]+line["rect"][3])/2):
        _, y1, _, y2 = line["rect"]
        centre, height = (y1+y2)/2, y2-y1
        row = next((row for row in rows if abs(row["centre"]-centre) <= min(row["height"],height)*.5), None)
        if row is None:
            row = {"centre": centre, "height": height, "lines": []}
            rows.append(row)
        row["lines"].append(line)
    return [line for row in rows for line in sorted(row["lines"], key=lambda line: line["rect"][0])]


def manga_lines(image, regions, cancel):
    """One recognised line per detected text block, read with manga-ocr."""
    import detector, mangaocr
    lines = []
    for region in regions:
        if region["cls"] not in (detector.TEXT_BUBBLE, detector.TEXT_FREE):
            continue
        check_cancel(cancel)
        x1, y1, x2, y2 = region["box"]
        pad = max(3, (x2-x1)//20)
        crop = image.crop((max(0, x1-pad), max(0, y1-pad), min(image.width, x2+pad), min(image.height, y2+pad)))
        text = mangaocr.read(crop)
        crop.close()
        if not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", text):
            continue
        points = [[float(x1), float(y1)], [float(x2), float(y1)], [float(x2), float(y2)], [float(x1), float(y2)]]
        # A block holds several columns/rows: estimate the glyph size from area per character.
        size = max(12, min(x2-x1, y2-y1, int(((x2-x1)*(y2-y1)/max(1, len(text)))**.5*.75)))
        lines.append({"points": points, "rect": [x1, y1, x2, y2], "text": text, "confidence": min(.99, region["score"]+.4), "vertical": y2-y1 > 1.2*(x2-x1), "size": size})
    return sorted(lines, key=lambda item: (item["rect"][1], item["rect"][0]))


def ocr_windows(image, regions):
    """OCR crops around detected text (plus bubbles without a text box), merged."""
    import detector
    texts = [r["box"] for r in regions if r["cls"] in (detector.TEXT_BUBBLE, detector.TEXT_FREE)]
    boxes = []
    for x1, y1, x2, y2 in texts:
        margin = max(10, int((y2-y1)*.15), int((x2-x1)*.08))
        boxes.append([x1-margin, y1-margin, x2+margin, y2+margin])
    for region in regions:
        if region["cls"] == detector.BUBBLE and not any(detector._contained(text, region["box"]) > .5 for text in texts):
            x1, y1, x2, y2 = region["box"]
            boxes.append([x1-6, y1-6, x2+6, y2+6])
    boxes = [[max(0, b[0]), max(0, b[1]), min(image.width, b[2]), min(image.height, b[3])] for b in boxes]
    boxes = [b for b in boxes if b[2]-b[0] >= 8 and b[3]-b[1] >= 8]
    merged = True
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i+1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    return sorted((tuple(b) for b in boxes), key=lambda b: (b[1], b[0]))


def reread_window(image,line,lines):
    """Allow one edge glyph while stopping at neighbouring detected rows."""
    x1,y1,x2,y2=line['rect'];height=max(1,y2-y1)
    vertical=line.get('vertical',False)
    hp=max(3,round(height*(.12 if vertical else .8)))
    vp=max(3,min(8,round(height*.12)))
    left,top,right,bottom=max(0,x1-hp),max(0,y1-vp),min(image.width,x2+hp),min(image.height,y2+vp)
    for other in lines:
        if other is line:continue
        a,b,c,d=other['rect']
        yover=max(0,min(y2,d)-max(y1,b))/max(1,min(height,d-b))
        xover=max(0,min(x2,c)-max(x1,a))/max(1,min(x2-x1,c-a))
        if yover>=.4:
            if c<=x1:left=max(left,round((c+x1)/2))
            elif a>=x2:right=min(right,round((x2+a)/2))
        if xover>=.4:
            if d<=y1:top=max(top,round((d+y1)/2))
            elif b>=y2:bottom=min(bottom,round((y2+b)/2))
    return (left,top,right,bottom)


def missing_ocr_windows(image,regions,lines):
    """Bounded coverage retries; unread bubbles are not 'no dialogue' pages."""
    import detector
    boxes=[]
    for region in regions or []:
        if region['cls'] not in (detector.TEXT_BUBBLE,detector.TEXT_FREE) or region.get('score',1)<.6:continue
        box=region['box']
        inside=[l for l in lines if overlap_ratio(l['rect'],box)>.5]
        partial=False
        if inside and all(not l.get('vertical') for l in inside):
            height=max(l['rect'][3] for l in inside)-min(l['rect'][1] for l in inside)
            row=float(np.median([l['rect'][3]-l['rect'][1] for l in inside]))
            partial=box[3]-box[1]>row*2.2 and height<(box[3]-box[1])*.65
        if inside and not partial:continue
        bubble,_=detector.region_for(box,regions)
        x1,y1,x2,y2=(bubble or region)['box']
        retry=(max(0,x1-6),max(0,y1-6),min(image.width,x2+6),min(image.height,y2+6))
        if retry not in boxes and retry[2]>retry[0] and retry[3]>retry[1]:boxes.append(retry)
    return boxes


def detected_bubble(rect, regions):
    """(group id, bubble box or None) from detector regions; ids are negative."""
    import detector
    bubble, text = detector.region_for(rect, regions)
    if bubble is not None:
        return -1-regions.index(bubble), list(bubble["box"])
    if text is not None:
        return -10001-regions.index(text), None
    return None


def horizontal_ocr_blocks(items, language):
    """Join nearby pieces of one row before assigning rows to paragraphs.

    OCR can split an italic row into individual words. Assigning each word to
    the first matching paragraph creates several overlapping translations.
    Wide gutters, different bubbles and upright CJK columns stay separate.
    """
    blocks = []
    for item in sorted(items, key=lambda row: (row['rect'][1], row['rect'][0])):
        x1, y1, x2, y2 = item['rect']
        matches = []
        if language in ('en','es','fr','de','it','pt','ko') and not item['lines'][0].get('vertical'):
            for block in blocks:
                if block['bubble_id'] != item['bubble_id']:
                    continue
                bx1, by1, bx2, by2 = block['rect']
                height = min(y2-y1, by2-by1)
                overlap = min(y2, by2)-max(y1, by1)
                gap = max(x1-bx2, bx1-x2, 0)
                if overlap >= height*.55 and gap <= height*1.25:
                    matches.append(block)
        if not matches:
            blocks.append(item)
        else:
            match = matches[0]
            match['lines'].extend(item['lines'])
            match['rect'] = [min(match['rect'][0], x1), min(match['rect'][1], y1),
                             max(match['rect'][2], x2), max(match['rect'][3], y2)]
            match['line_height'] = max(match['line_height'], item['line_height'])
            for other in matches[1:]:
                match['lines'].extend(other['lines'])
                match['rect'] = [min(match['rect'][0], other['rect'][0]), min(match['rect'][1], other['rect'][1]),
                                 max(match['rect'][2], other['rect'][2]), max(match['rect'][3], other['rect'][3])]
                match['line_height'] = max(match['line_height'], other['line_height'])
                blocks.remove(other)
    return sorted(blocks, key=lambda row: (row['rect'][1], row['rect'][0]))


def group_multilingual_lines(image, lines, hint='en', regions=None):
    from language_detection import LATIN, infer_source_language, detect_latin_language
    buckets={}
    for line in lines:
        language=line.get('language') or infer_source_language(line['text'],hint)
        family='latin' if language in LATIN else language
        buckets.setdefault(family,[]).append(line)
    groups=[]
    for family,values in buckets.items():
        language=(hint if hint in LATIN else 'en') if family=='latin' else family
        current=group_lines(image,values,language,regions)
        if family=='latin':
            separated=[]
            for group in current:
                rows=group['lines']
                evidence=[detect_latin_language(row['text'],language) for row in rows]
                confirmed={i:item['language'] for i,item in enumerate(evidence) if item.get('confident')}
                if not confirmed:
                    separated.append(group);continue
                assignments=[]
                for i,row in enumerate(rows):
                    closest=confirmed[min(confirmed,key=lambda j:(abs(j-i),j>i))]
                    possible=evidence[i].get('candidates',[])
                    code=confirmed.get(i) or closest
                    if i not in confirmed and possible and closest not in possible:
                        # Spanish/Portuguese may be ambiguous, while English
                        # is clearly implausible. Do not swallow that row into
                        # its English neighbour merely because both are Latin.
                        preferred=row.get('language',language)
                        code=preferred if preferred in possible else possible[0]
                    assignments.append(code)
                if len(set(assignments))<2:
                    separated.append(group);continue
                # Keep complete neighbouring rows together unless there is
                # affirmative evidence of a language change inside this bubble.
                # Short ambiguous rows inherit the closest confirmed row.
                runs=[]
                for i,row in enumerate(rows):
                    code=assignments[i]
                    if not runs or runs[-1][0]!=code:runs.append((code,[]))
                    runs[-1][1].append(row)
                for code,run in runs:separated.extend(group_lines(image,run,code,regions))
            current=separated
        for group in current:
            group_hint=group.get('language',language)
            group['language']=infer_source_language(group['source'],group_hint)
            if family=='latin':
                evidence=detect_latin_language(group['source'],group_hint)
                group['language_evidence']=evidence
                if evidence.get('unsupported'):
                    group.update(ocr_unresolved=True,language_unsupported=evidence['unsupported'])
        groups.extend(current)
    return sorted(groups,key=lambda group:(group['rect'][1],group['rect'][0]))


def group_lines(image: Image.Image, lines: list, language="en", regions=None) -> list:
    if not lines:
        return []
    # Connect letters inside pale speech bubbles while retaining their black outline.
    scale = min(1.0, 750 / image.width)
    # PIL resizes before NumPy conversion so tall pages do not allocate another
    # full-size array just to locate bubble backgrounds.
    scale=min(scale,4000/image.height)
    small=np.asarray(image.resize((max(1,round(image.width*scale)),max(1,round(image.height*scale))),Image.Resampling.BILINEAR))
    pale = (small.min(axis=2) > 218).astype(np.uint8) * 255
    closed = cv2.morphologyEx(pale, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    _, labels, stats, _ = cv2.connectedComponentsWithStats(closed)
    items = []
    for line in sorted(lines,key=lambda item:(item['rect'][1],item['rect'][0])):
        x1, y1, x2, y2 = line["rect"]
        detected = detected_bubble(line["rect"], regions) if regions else None
        if detected:
            bubble_id, bubble = detected
        else:
            yy1, yy2 = max(0, int(y1*scale)), min(labels.shape[0], int(y2*scale)+1)
            xx1, xx2 = max(0, int(x1*scale)), min(labels.shape[1], int(x2*scale)+1)
            sample = labels[yy1:yy2, xx1:xx2].ravel()
            nonzero = sample[sample > 0]
            bubble_id = int(np.bincount(nonzero).argmax()) if nonzero.size else None
            bubble = None
        if bubble_id and bubble_id > 0:
            sx, sy, sw, sh, area = stats[bubble_id]
            if sw / scale < image.width*.9 and sh / scale < 1200 and area / scale**2 > (x2-x1)*(y2-y1):
                bubble = [int(sx/scale), int(sy/scale), int((sx+sw)/scale), int((sy+sh)/scale)]
            else:
                bubble_id = None
        size = line.get("size") or (x2-x1 if line.get("vertical") else y2-y1)
        items.append({'lines': [line], 'rect': [x1,y1,x2,y2], 'bubble_id': bubble_id,
                      'bubble': bubble, 'line_height': size})
    groups = []
    for item in horizontal_ocr_blocks(items, language):
        x1, y1, x2, y2 = item['rect']
        bubble_id, bubble, size = item['bubble_id'], item['bubble'], item['line_height']
        match = None
        for group in groups:
            gx1, gy1, gx2, gy2 = group["rect"]
            same_bubble = bubble_id is not None and group["bubble_id"] == bubble_id
            vertical_gap = y1-gy2
            horizontally_near = min(gx2,x2)-max(gx1,x1) > .25*min(gx2-gx1,x2-x1)
            row_height = max(y2-y1, group['line_height'])
            fallback = bubble_id is None and group["bubble_id"] is None and -row_height*1.05 <= vertical_gap <= row_height*1.05 and horizontally_near
            # Pale connected backgrounds / detector boxes can enclose two
            # separate text columns. Do not interleave their English rows.
            separate_columns = language=='en' and not horizontally_near
            nearby_row = -row_height*1.05 <= vertical_gap <= row_height*1.25
            if (same_bubble and (nearby_row if language=='en' else vertical_gap < 250) and not separate_columns) or fallback:
                match = group
                break
        if match is None:
            match = {"lines": [], "rect": [x1,y1,x2,y2], "bubble_id": bubble_id, "bubble": bubble, "line_height": size, 'language': language}
            groups.append(match)
        match["lines"].extend(item['lines'])
        match["rect"] = [min(match["rect"][0],x1),min(match["rect"][1],y1),max(match["rect"][2],x2),max(match["rect"][3],y2)]
        match["line_height"] = max(match["line_height"], size)
    from dialogue_text import join_ocr_lines
    from dictionary import Dictionary
    dictionary=Dictionary() if language=='en' else None
    notes=translation_notes() or {}
    protected=[*load_terms(),*(name.split(':',1)[0] for name in notes.get('characters',[]) if isinstance(name,str))] if language=='en' else []
    try:
        for group in groups:
            group["lines"] = reading_order(group["lines"])
            raw_source = " ".join(line["text"] for line in group["lines"])
            group["source"] = join_ocr_lines(group['lines'],language,dictionary,protected)
            if any(line.get('ocr_unresolved') for line in group['lines']):
                group['ocr_unresolved']=True;group['low_confidence']=True
            if group['source']!=raw_source and language=='en':
                group['source_raw']=raw_source;group['ocr_repaired']=True
    finally:
        if dictionary:dictionary.close()
    return groups


def text_box(group, width, height):
    if group.get("area"):
        x1,y1,x2,y2=group["area"]
        return [max(0,int(x1)),max(0,int(y1)),min(width,int(x2)),min(height,int(y2))]
    x1,y1,x2,y2 = group["rect"]
    pad = max(6, int(group["line_height"]*.4))
    box = [max(0,x1-pad),max(0,y1-pad),min(width,x2+pad),min(height,y2+pad)]
    bubble = group.get("bubble")
    if bubble:
        # Use the text's centre, with some extra width and height within the bubble.
        box = [max(bubble[0]+5,box[0]-pad),max(bubble[1]+5,box[1]-pad),min(bubble[2]-5,box[2]+pad),min(bubble[3]-5,box[3]+pad)]
        if sum(bool(line.get('vertical')) for line in group.get('lines',[]))>len(group.get('lines',[]))/2:
            # Use the identified caption width; Vietnamese words need horizontal space.
            box[0]=max(0,int(bubble[0])+5);box[2]=min(width,int(bubble[2])-5)
    return box


def translation_boxes(groups, width, height):
    """Limit automatic padding at the gutter between independent text blocks.

    Actual text rectangles remain intact. Explicit editor areas are respected,
    and a kept-original block is an obstacle rather than a region to repaint.
    """
    boxes = [text_box(group, width, height) for group in groups]
    for index, group in enumerate(groups):
        if group.get('keep_original') or group.get('unchanged_original'):
            boxes[index] = [max(0, int(group['rect'][0])), max(0, int(group['rect'][1])),
                            min(width, int(group['rect'][2])), min(height, int(group['rect'][3]))]
    for i, first in enumerate(groups):
        for j in range(i+1, len(groups)):
            second = groups[j]
            a, b = boxes[i], boxes[j]
            if min(a[2],b[2]) <= max(a[0],b[0]) or min(a[3],b[3]) <= max(a[1],b[1]):
                continue
            ra, rb = first['rect'], second['rect']
            # Never cut through a source rectangle merely to hide an OCR error.
            if ra[2] <= rb[0] or rb[2] <= ra[0]:
                axis = 0
            elif ra[3] <= rb[1] or rb[3] <= ra[1]:
                axis = 1
            else:
                first['layout_conflict'] = second['layout_conflict'] = True
                continue
            left, right = (i,j) if ra[axis]+ra[axis+2] < rb[axis]+rb[axis+2] else (j,i)
            separator = round((groups[left]['rect'][axis+2]+groups[right]['rect'][axis])/2)
            for current, edge, value in ((left,axis+2,min(boxes[left][axis+2],separator)),
                                         (right,axis,max(boxes[right][axis],separator))):
                item = groups[current]
                if not item.get('area') and not item.get('keep_original') and not item.get('unchanged_original'):
                    boxes[current][edge] = value
            a, b = boxes[i], boxes[j]
            if min(a[2],b[2]) > max(a[0],b[0]) and min(a[3],b[3]) > max(a[1],b[1]):
                first['layout_conflict'] = second['layout_conflict'] = True
    return boxes


@functools.lru_cache(maxsize=512)
def load_font(name, size):
    path = assets_path() / "fonts" / name if isinstance(name, str) and name and Path(name).name == name else None
    if path is None or not path.is_file():
        path = assets_path() / "NotoSans-Regular.ttf"
    return ImageFont.truetype(str(path), size)


DEFAULT_DIALOGUE_FONT = "BeVietnamPro-SemiBold.ttf"


def fit_text(text, width, height, preferred, font_name=DEFAULT_DIALOGUE_FONT, *, return_overflow=False, stroke_width=0):
    """Fit measured Vietnamese ink, including accents, stroke and editor breaks."""
    text = unicodedata.normalize('NFC', text)
    stroke_width = max(0, int(stroke_width))
    available_width = max(1, width - 4)
    def fits(font, value):
        bounds = font.getbbox(value, stroke_width=stroke_width)
        return max(bounds[2] - bounds[0], font.getlength(value) + stroke_width * 2) <= available_width

    for size in range(max(9, preferred), 6, -1):
        font = load_font(font_name, size)
        wrapped = []
        for paragraph in text.split('\n') if text else []:
            line = ''
            for word in paragraph.split():
                candidate = f'{line} {word}'.strip()
                if fits(font, candidate):
                    line = candidate
                    continue
                if line:
                    wrapped.append(line)
                    line = ''
                if fits(font, word):
                    line = word
                    continue
                # A word that fits an empty row stays intact; split only if needed.
                for letter in word:
                    if line and not fits(font, line + letter):
                        wrapped.append(line)
                        line = letter
                    else:
                        line += letter
            wrapped.append(line)
        bounds = [font.getbbox(line or 'Ágy', stroke_width=stroke_width) for line in wrapped] or [font.getbbox('Ágy', stroke_width=stroke_width)]
        line_height = max(b[3] for b in bounds) - min(b[1] for b in bounds) + max(2, size // 6)
        if len(wrapped)*line_height <= height-4 and all(fits(font, line) for line in wrapped):
            value=(font, wrapped, line_height)
            return (*value,False) if return_overflow else value
    # Keep the full translation in JSON/editor, but show an explicit ellipsis if
    # even the minimum font does not fit. Never silently draw past the box.
    count=max(1,(height-4)//line_height)
    clipped=wrapped[:count]
    if clipped:
        last=clipped[-1]
        while last and not fits(font, last+"…"):last=last[:-1]
        clipped[-1]=last+"…"
    value=(font, clipped, line_height)
    return (*value,True) if return_overflow else value


def glyph_mask(group, box, dilate=None):
    x1, y1, x2, y2 = box
    mask = np.zeros((max(0, y2-y1), max(0, x2-x1)), np.uint8)
    if not mask.size:
        return mask
    for line in group["lines"]:
        points = np.array([[p[0]-x1, p[1]-y1] for p in line["points"]], np.int32)
        cv2.fillPoly(mask, [points], 255)
    source=group.get('source','')
    english=group.get('language')=='en' or (not group.get('language') and re.search('[A-Za-z]',source) and not re.search('[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]',source))
    if english:
        # Include the gaps within an OCR-fragmented row. A short word may fail
        # recognition completely; masking only the accepted polygons leaves it
        # behind. Row envelopes avoid wiping the curved bubble's corners.
        rows=[]
        for line in group['lines']:
            if line.get('vertical'):continue
            rect=line.get('rect') or rect_of(line['points']);height=rect[3]-rect[1]
            row=next((item for item in rows if min(item['rect'][3],rect[3])-max(item['rect'][1],rect[1]) >= .55*min(item['rect'][3]-item['rect'][1],height)),None)
            if row is None:rows.append({'rect':list(rect),'points':list(line['points']),'count':1})
            else:
                row['points'].extend(line['points']);row['count']+=1
                row['rect']=[min(row['rect'][0],rect[0]),min(row['rect'][1],rect[1]),max(row['rect'][2],rect[2]),max(row['rect'][3],rect[3])]
        for row in rows:
            if row['count']>1:
                points=np.array([[p[0]-x1,p[1]-y1] for p in row['points']],np.int32)
                cv2.fillConvexPoly(mask,cv2.convexHull(points),255)
    if dilate is None:
        # Slanted glyphs and antialiasing can extend beyond a tight OCR polygon.
        radius = max(1, min(6, round(group['line_height']*.08)))
        dilate = radius*2+1
    return cv2.dilate(mask, np.ones((dilate, dilate), np.uint8))


def telea_inpaint(patch, mask, group=None):
    return cv2.inpaint(patch, mask, 3, cv2.INPAINT_TELEA)


# Replaced at runtime by the optional LaMa cleaner (see inpaint.py). It receives
# an RGB uint8 patch and a uint8 mask and returns the cleaned RGB patch.
_INPAINTER = None


def set_inpainter(function):
    global _INPAINTER
    _INPAINTER = function


def _default_inpainter():
    if os.environ.get("TRUYENDICH_INPAINT", "1") == "0":
        return telea_inpaint
    try:
        import inpaint
        return {'fast':inpaint.clean_fast,'detail':inpaint.clean_detail}.get(load_style()['cleanup_mode'],inpaint.clean)
    except Exception:
        return telea_inpaint


def clean_glyphs(result, group, inpainter=None):
    """Remove the recognised source glyphs once, in the original text box."""
    width, height = result.size
    box = text_box({k: v for k, v in group.items() if k != "area"}, width, height)
    patch = np.asarray(result.crop(box)).copy()
    if not patch.size:
        return box
    mask = glyph_mask(group, box)
    if not mask.any():
        return box
    function = inpainter or _INPAINTER or _default_inpainter()
    try:
        from processing_cache import cleaned_patch
        cleaned = cleaned_patch(patch.copy(), mask, function, group)
        if not isinstance(cleaned, np.ndarray) or cleaned.shape != patch.shape or cleaned.dtype != np.uint8:
            raise ValueError('Inpainter returned an invalid patch')
    except Exception:
        import logging
        logging.exception("Inpainter failed; using TELEA")
        cleaned = telea_inpaint(patch, mask, group)
        group['cleaner'] = 'telea'
    # Enforce this boundary even for alternate/custom inpainters.
    patch[mask > 0] = cleaned[mask > 0]
    result.paste(Image.fromarray(patch), (box[0], box[1]))
    return box


def _colour(value, fallback):
    return value if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value) else fallback


def prepare_translation_canvas(image: Image.Image, groups: list, inpainter=None):
    """Finish source cleanup and flat fills before handing off text layouts."""
    result=image.convert("RGB").copy()
    inpainter = inpainter or _INPAINTER or _default_inpainter()
    active = []
    for index, group in enumerate(groups):
        group.pop('layout_conflict', None)
        group['cleanup_seconds'] = group['draw_seconds'] = 0.
        group['render_trace'] = []
        translation = unicodedata.normalize("NFC", group.get("translation", "")).strip()
        source = unicodedata.normalize('NFC', group.get('source', '')).strip()
        group['unchanged_original'] = bool(translation and not group.get('manual') and
                                          ' '.join(translation.split()).casefold() == ' '.join(source.split()).casefold())
        if not translation or group.get("keep_original") or group['unchanged_original'] or ((group.get('translation_rejected') or group.get('ocr_unresolved')) and not group.get('manual')):
            continue
        active.append((index, group, translation))
    boxes = translation_boxes(groups, image.width, image.height)
    # All source removal must finish before any Vietnamese text is drawn.
    # Otherwise a neighbouring group's cleanup erases the newly drawn letters.
    for _, group, _ in active:
        # Clear original glyphs before drawing, even when the manual region moved.
        tick=time.perf_counter();group.pop('cleaner',None);group.pop('complex_background',None);group.pop('cleanup_fallback',None)
        clean_glyphs(result, group, inpainter)
        cleanup_end=time.perf_counter();group['cleanup_seconds']=round(cleanup_end-tick,4)
        group['render_trace'].append({'stage':'cleanup','pid':os.getpid(),'start':tick,'end':cleanup_end,'cache_hit':bool(group.get('cleanup_cache_hit'))})
    layouts = []
    for index, group, translation in active:
        tick=time.perf_counter()
        x1,y1,x2,y2 = boxes[index]
        group["render_box"]=[x1,y1,x2,y2]
        if x2-x1 < 10 or y2-y1 < 10:
            continue
        if group.get('background') in ('#ffffff','#000000'):
            result.paste(group['background'],(x1,y1,x2,y2))
        patch = np.asarray(result.crop((x1,y1,x2,y2))).copy()
        border = np.concatenate((patch[0],patch[-1],patch[:,0],patch[:,-1]))
        # A pale border does not imply that the entire interior is blank. Source
        # removal already used its glyph mask; only an explicit editor fill may
        # repaint a whole rectangle.
        flat = border.min() > 215 and float(patch.astype(np.float32).std(axis=(0, 1)).max()) < 9
        font_name = group.get("font") if isinstance(group.get("font"), str) and group["font"] and Path(group["font"]).name == group["font"] else DEFAULT_DIALOGUE_FONT
        preferred=int(group.get('font_size') or group['line_height']*.88)
        if not group.get('font_size') and any(line.get('vertical') for line in group['lines']):
            preferred=min(preferred,max(12,int((x2-x1)/4.5)))
        dark = float(np.median(patch)) < 110
        fill = _colour(group.get("color"), "white" if dark else "#161b25")
        stroke_fill = "#202020" if dark else "#ffffff"
        stroke = group.get("stroke")
        if not isinstance(stroke, int) or not 0 <= stroke <= 8:
            # Text over artwork gets a light outline so it stays readable.
            stroke = 1 if dark else (0 if flat else max(2, preferred // 10))
            stroke = min(8, stroke)
        font, wrapped, step, overflow = fit_text(translation,x2-x1,y2-y1,preferred,font_name,return_overflow=True,stroke_width=stroke)
        group["overflow"]=overflow
        group["low_confidence"]=bool(group.get('low_confidence') or any(line.get("confidence",1)<.65 for line in group["lines"]))
        group["complex_background"]=group.get("cleaner")=="lama" or not flat
        align = group.get("align") if group.get("align") in ("left", "center", "right") else "center"
        layouts.append((group, (x1,y1,x2,y2), font, wrapped, step, fill, stroke_fill, stroke, align))
        group['draw_seconds'] = round(time.perf_counter()-tick,4)
        group['render_trace'].append({'stage':'text_layout','pid':os.getpid(),'start':tick,'end':time.perf_counter()})
    return result, layouts


def render_translation(image: Image.Image, groups: list, inpainter=None) -> Image.Image:
    result, layouts = prepare_translation_canvas(image, groups, inpainter)
    for group, box, font, wrapped, step, fill, stroke_fill, stroke, align in layouts:
        tick=time.perf_counter();x1,y1,x2,y2=box
        canvas = result.crop(box)
        draw = ImageDraw.Draw(canvas)
        y = max(2,(canvas.height-len(wrapped)*step)//2)
        top_bearing = min((font.getbbox(line or 'Ágy', stroke_width=stroke)[1] for line in wrapped), default=0)
        for line in wrapped:
            bounds = font.getbbox(line, stroke_width=stroke)
            length = bounds[2] - bounds[0]
            left = 2 if align == 'left' else max(2, canvas.width - length - 2) if align == 'right' else max(2, (canvas.width - length) / 2)
            x = left - bounds[0]
            draw.text((x,y-top_bearing),line,font=font,fill=fill,stroke_width=stroke,stroke_fill=stroke_fill)
            y += step
        result.paste(canvas,(x1,y1));canvas.close();group['draw_seconds']+=round(time.perf_counter()-tick,4)
        group['render_trace'].append({'stage':'text_draw','pid':os.getpid(),'start':tick,'end':time.perf_counter()})
    return result
