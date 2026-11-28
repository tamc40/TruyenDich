"""Reuse detected crops for conservative simplified/traditional OCR selection."""
import logging
import re
import unicodedata
import time
import os
from difflib import SequenceMatcher

CJK_REVISION = 'cjk-region-consensus-v13-expanded-columns'

def comparison_text(text,normalizer):
    """Compare letters, not punctuation typography; never alter source text."""
    text=unicodedata.normalize('NFKC',normalizer.convert(text)).casefold()
    return ''.join(c for c in text if not c.isspace() and not unicodedata.category(c).startswith('P'))

def native_count(text):
    return len(re.findall(r'[\u3400-\u9fff]', text))

def comparable(first, second):
    a,b=native_count(first),native_count(second)
    return b>=max(1,a*.8) and (a<3 or b<=a*1.7)

def minimum_glyph(value):
    if len(value)<3 or not isinstance(value[2],list) or len(value[2])<5:return 1.
    scores=value[2][4]
    return min((float(s) for c,s in zip(value[0],scores) if '\u3400'<=c<='\u9fff'),default=1.)

class ChineseRecognitionGuard:
    """Confidence is a heuristic. Preserve both readings when they disagree."""
    def __init__(self,primary,alternate_factory,rescue_factory=None):
        self.primary=primary;self.alternate_factory=alternate_factory;self.alternate=None
        self.rescue_factory=rescue_factory;self.rescue=None;self.rescue_failed=False
        self.probes=0;self.corrections=0
        self.decisions=[];self.failed=False;self.normalizer=None
    def __getattr__(self,name):return getattr(self.primary,name)
    def metadata(self,text,confidence):
        return next((item for item in self.decisions if item['selected']==text and abs(item['confidence']-float(confidence))<.01),{})
    def repair_disagreement(self,image,first,second,enhance=False):
        """Two detailed views confirm a complete visual transcription.

        A tightly detected row can omit edge glyphs in both mobile reads. A
        third recognizer may recover them only with stronger two-view evidence,
        bounded coverage gain and preservation of the mobile reads' shared
        anchors. No dictionary or generated characters supply the repair.
        """
        import cv2
        import numpy as np
        model=self.rescue_model()
        if model is None:return None,0.
        from opencc import OpenCC
        if self.normalizer is None:self.normalizer=OpenCC('t2s')
        norm=lambda text:comparison_text(text,self.normalizer)
        border=np.concatenate((image[0],image[-1],image[:,0],image[:,-1]))
        color=tuple(int(x) for x in np.median(border,axis=0))
        padded=cv2.copyMakeBorder(image,4,4,8,8,cv2.BORDER_CONSTANT,value=color)
        values,seconds=model([image,padded],True)
        self.last_disagreement={'views':[],'accepted':False,'new_visual_reading':False}
        existing=(norm(first[0]),norm(second[0]));counts=(native_count(first[0]),native_count(second[0]))
        def confirm(values,names):
            self.last_disagreement['views'].extend({'name':name,'text':v[0],'confidence':float(v[1]),'minimum_glyph':minimum_glyph(v)} for name,v in zip(names,values))
            if len(values)!=2:return None
            a,b=values
            if norm(a[0])!=norm(b[0]) or not norm(a[0]):return None
            if any(float(v[1])<.94 or minimum_glyph(v)<.85 for v in values):return None
            winner=max(values,key=minimum_glyph);new=norm(a[0]);count=native_count(winner[0])
            is_new=new not in existing
            if is_new:
                # Both strong visual reads must preserve shared anchors and
                # recover at most two glyphs missed near a crop edge.
                if any(float(v[1])<.97 or minimum_glyph(v)<.92 for v in values):return None
                # Do not require preserving a mobile model's false insertion.
                if not min(counts)<=count<=max(counts)+2:return None
                if max(SequenceMatcher(None,old,new).ratio() for old in existing)<.85:return None
                common=''.join(existing[0][m.a:m.a+m.size] for m in SequenceMatcher(None,*existing).get_matching_blocks())
                anchors=iter(new)
                if not common or any(not any(c==char for c in anchors) for char in common):return None
            elif count<max(counts):return None
            self.last_disagreement.update(accepted=True,new_visual_reading=is_new,confirmed_views=names)
            return winner
        winner=confirm(values,['native','padded'])
        if winner is not None or not enhance:return winner,seconds
        # Only the explicit row repair escalates. The source artwork is never
        # replaced by these analysis pixels. Both additional views must pass
        # the same anchor, glyph-confidence and coverage checks above.
        gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
        enlarged=cv2.resize(image,None,fx=2,fy=2,interpolation=cv2.INTER_CUBIC)
        inverse=cv2.cvtColor(255-gray,cv2.COLOR_GRAY2BGR)
        values,elapsed=model([enlarged,inverse],True);seconds+=elapsed
        return confirm(values,['enlarged-2x','inverted-gray']),seconds
    def rescue_model(self):
        if self.rescue_factory is None or self.rescue_failed:return None
        try:
            if self.rescue is None:self.rescue=self.rescue_factory()
        except (OSError,RuntimeError,ValueError):
            self.rescue_failed=True
            logging.warning('Detailed Chinese OCR unavailable; retaining guarded reads.',exc_info=True)
        return self.rescue
    def repair_glyph(self,image,value):
        """Two local reads must agree, keep coverage and preserve known anchors."""
        import cv2
        import numpy as np
        text,score=value[:2]
        if float(score)<.9 or native_count(text)<5 or len(value)<3 or len(value[2])<5:return None,0.
        info=value[2];scores=info[4]
        if len(scores)!=len(text) or not isinstance(info[2],(list,tuple)):return None,0.
        weak=[j for j,(char,conf) in enumerate(zip(text,scores)) if native_count(char) and float(conf)<.8]
        if len(weak)!=1:return None,0.
        index=weak[0]
        columns=[x for word in info[2] for x in word]
        if len(columns)!=len(text) or not info[0] or not np.isfinite(columns).all() or any(a>b for a,b in zip(columns,columns[1:])):return None,0.
        a,b=max(0,index-2),min(len(text),index+3)
        # Short crops can silently omit the uncertain glyph. Retain its two
        # neighbours on each side and require an exact character count below.
        left=int((columns[a-1]+columns[a])/2/info[0]*image.shape[1]) if a else 0
        right=int((columns[b-1]+columns[b])/2/info[0]*image.shape[1]) if b<len(text) else image.shape[1]
        crop=image[:,max(0,left):min(image.shape[1],right)]
        if not crop.size or crop.shape[1]>crop.shape[0]*8:return None,0.
        model=self.rescue_model()
        if model is None:return None,0.
        gray=cv2.cvtColor(crop,cv2.COLOR_BGR2GRAY)
        from opencc import OpenCC
        if self.normalizer is None:self.normalizer=OpenCC('t2s')
        normal=lambda char:comparison_text(char,self.normalizer)
        def evidence(v):
            if len(v)<3 or len(v[2])<5 or len(v[2][4])!=len(v[0]) or float(v[1])<.94 or minimum_glyph(v)<.8:return None
            if len(v[0])==b-a:
                if not native_count(v[0][index-a]):return None
                if any(normal(char)!=normal(text[a+j]) for j,char in enumerate(v[0]) if a+j!=index):return None
                return {'value':v,'insert':None}
            if len(v[0])!=b-a+1:return None
            # Mobile OCR can omit one glyph between two correctly read ones.
            # Recover it only when the CTC positions leave a real two-glyph gap
            # and all original letters remain unchanged in both detailed reads.
            for k,char in enumerate(v[0]):
                position=a+k
                if not native_count(char) or not 0<position<len(columns):continue
                if (columns[position]-columns[position-1])/info[0]*image.shape[1]<image.shape[0]*1.5:continue
                if normal(v[0][:k]+v[0][k+1:])==normal(text[a:b]):return {'value':v,'insert':position}
            return None
        seconds=0.;valid=[]
        for white in (False,True):
            masks=[gray>threshold if white else gray<threshold for threshold in ((200,225) if white else (65,90))]
            probes=[cv2.copyMakeBorder(cv2.cvtColor(np.where(mask,0,255).astype(np.uint8),cv2.COLOR_GRAY2BGR),
                                      2,2,4,4,cv2.BORDER_CONSTANT,value=(255,255,255)) for mask in masks]
            values,elapsed=model(probes,True);seconds+=elapsed
            valid.extend(item for v in values if (item:=evidence(v)) is not None)
            if len({normal(item['value'][0]) for item in valid})>1:return None,seconds
            for first in valid:
                matching=[item for item in valid if item['insert']==first['insert'] and normal(item['value'][0])==normal(first['value'][0])]
                if len(matching)<2:continue
                winner=max(matching,key=lambda item:minimum_glyph(item['value']));v=winner['value']
                updated=text[:a]+v[0]+text[b:];new_scores=list(scores[:a])+list(v[2][4])+list(scores[b:])
                new_columns=list(columns)
                if winner['insert'] is not None:
                    position=winner['insert'];new_columns.insert(position,(columns[position-1]+columns[position])/2)
                updated_info=[info[0],[[c] for c in updated],[[x] for x in new_columns],['cn']*len(updated),new_scores]
                return (updated,float(np.mean(new_scores)),updated_info),seconds
        return None,seconds
    def repair_short(self,image,value,anchor_value=None):
        """Recover short lines without treating uncertain punctuation as letters.

        Require agreement on native text, preserve coverage and confident old
        anchors. Repeated interjections can contain more than two Han glyphs.
        """
        import cv2
        import numpy as np
        old_count=native_count(value[0])
        if old_count>12 or image.shape[1]>image.shape[0]*(5 if old_count<=2 else 14):return None,0.
        model=self.rescue_model()
        if model is None:return None,0.
        border=np.concatenate((image[0],image[-1],image[:,0],image[:,-1]));color=tuple(int(v) for v in np.median(border,axis=0))
        padded=cv2.copyMakeBorder(image,4,4,8,8,cv2.BORDER_CONSTANT,value=color)
        values,seconds=model([image,padded],True)
        if len(values)!=2:return None,seconds
        from opencc import OpenCC
        if self.normalizer is None:self.normalizer=OpenCC('t2s')
        readings=[]
        for v in values:
            n=native_count(v[0])
            if not max(1,old_count)<=n<=(2 if old_count<=2 else 12) or len(v)<3 or len(v[2])<5 or len(v[2][4])!=len(v[0]):return None,seconds
            if any(not native_count(c) and not c.isspace() and not unicodedata.category(c).startswith('P') for c in v[0]):return None,seconds
            readings.append((minimum_glyph(v),float(np.mean([float(s) for c,s in zip(v[0],v[2][4]) if native_count(c)]))))
        if comparison_text(values[0][0],self.normalizer)!=comparison_text(values[1][0],self.normalizer):return None,seconds
        n=native_count(values[0][0]);floor=.9 if n==1 else .85
        strong=all(low>=floor for low,_ in readings)
        # A third matching reading from the existing mobile model can confirm
        # one borderline probe, but cannot justify changing a weak glyph.
        stable=(old_count>=3 and comparison_text(value[0],self.normalizer)==comparison_text(values[0][0],self.normalizer)
                and minimum_glyph(value)>=.65 and max(low for low,_ in readings)>=.94
                and min(low for low,_ in readings)>=.65 and min(mean for _,mean in readings)>=.85)
        if not strong and not stable:return None,seconds
        if old_count and len(value)>2 and len(value[2])>=5 and len(value[2][4])==len(value[0]):
            old=[(comparison_text(c,self.normalizer),float(s)) for c,s in zip(value[0],value[2][4]) if native_count(c)]
            new=[comparison_text(c,self.normalizer) for c in values[0][0] if native_count(c)]
            other=[]
            if anchor_value is not None and len(anchor_value)>2 and len(anchor_value[2])>=5 and len(anchor_value[2][4])==len(anchor_value[0]):
                other=[(comparison_text(c,self.normalizer),float(s)) for c,s in zip(anchor_value[0],anchor_value[2][4]) if native_count(c)]
            if len(old)==len(new):
                if any(score>=.9 and char!=new[i] and not (len(other)==len(new) and other[i][0]==new[i] and other[i][1]>=.85)
                       for i,(char,score) in enumerate(old)):return None,seconds
            else:
                # Do not erase or reorder well-read characters when recovering
                # glyphs omitted by the first model.
                anchors=iter(new)
                if any(not any(candidate==char for candidate in anchors) for char,score in old if score>=.9):return None,seconds
        best=0 if readings[0][0]>=floor else max(range(2),key=lambda i:readings[i]);winner=values[best];confidence=readings[best][1]
        if confidence<.9:return None,seconds
        return (winner[0],confidence,winner[2]),seconds
    def __call__(self,images,*args,**kwargs):
        if (args and args[0]) or kwargs.get('return_word_box'):return self.primary(images,*args,**kwargs)
        full,elapsed=self.primary(images,True);result=[value[:2] for value in full]
        self.decisions=[{'selected':value[0],'confidence':float(value[1]),'compared':False,
                         'minimum_glyph':minimum_glyph(value),'weak_glyph':minimum_glyph(value)<.8} for value in full]
        if self.failed:return result,elapsed
        # Script can change between pages. Reuse both recognizers, not a guessed
        # model preference from a different page; never repeat the detector.
        indices=list(range(len(result)))
        if not indices:return result,elapsed
        try:
            if self.alternate is None:self.alternate=self.alternate_factory()
            alternative,seconds=self.alternate([images[i] for i in indices],True);elapsed+=seconds;self.probes+=len(indices)
        except (OSError,RuntimeError,ValueError):
            logging.warning('Alternate Chinese OCR unavailable; retaining primary reads.',exc_info=True)
            self.failed=True;return result,elapsed
        result=list(result);selected_full=list(full);selected_models=[self.primary]*len(full)
        for i,candidate in zip(indices,alternative):
            current=result[i];text,score=current;other_text,other_score=candidate[:2]
            n=native_count(text)
            # Compare coverage with the crop aspect for horizontal CJK glyphs.
            # High mean confidence can conceal completely skipped characters.
            expected=images[i].shape[1]/max(1,images[i].shape[0])
            length_gain=(native_count(other_text)>=n+2 and float(other_score)>=.94 and float(other_score)>=float(score)-.065
                         and abs(native_count(other_text)-expected)+.5<abs(n-expected))
            # A high sentence mean can hide one badly recognized glyph. The
            # alternate must have comparable coverage and stronger glyph evidence.
            glyph_gain=(minimum_glyph(full[i])<.8 and native_count(other_text)>=n and minimum_glyph(candidate)>=minimum_glyph(full[i])+.18
                        and float(other_score)>=max(.86,float(score)-.025))
            if comparable(text,other_text) and (length_gain or glyph_gain or (float(other_score)>=.86 and float(other_score)>=float(score)+.045)):
                result[i]=candidate[:2];selected_full[i]=candidate;selected_models[i]=self.alternate;self.corrections+=1
        # Recover weak glyphs hidden by a high sentence mean. Padding the same
        # crop provides visual evidence; no language rule substitutes a letter.
        import cv2
        import numpy as np
        suspects=[i for i in indices if minimum_glyph(selected_full[i])<.88]
        for model in (self.primary,self.alternate):
            positions=[i for i in suspects if selected_models[i] is model]
            if not positions:continue
            padded=[]
            for i in positions:
                im=images[i];border=np.concatenate((im[0],im[-1],im[:,0],im[:,-1]));color=tuple(int(v) for v in np.median(border,axis=0))
                padded.append(cv2.copyMakeBorder(im,4,4,8,8,cv2.BORDER_CONSTANT,value=color))
            retry,seconds=model(padded,True);elapsed+=seconds
            for i,candidate in zip(positions,retry):
                if comparable(result[i][0],candidate[0]) and native_count(candidate[0])>=native_count(result[i][0]) and float(candidate[1])>=max(.86,float(result[i][1])-.035) and minimum_glyph(candidate)>=minimum_glyph(selected_full[i])+.08:
                    result[i]=candidate[:2];selected_full[i]=candidate;self.corrections+=1
        # Borderline glyphs can pass only after identical readings from two
        # enlarged visual crops. Severe ambiguity remains blocked.
        stable=set()
        for model in (self.primary,self.alternate):
            positions=[i for i in suspects if selected_models[i] is model and .75<=minimum_glyph(selected_full[i])<.8 and float(result[i][1])>=.95 and native_count(result[i][0])>=3]
            if not positions:continue
            votes={i:0 for i in positions}
            for scale in (1.5,2):
                retry,seconds=model([cv2.resize(images[i],None,fx=scale,fy=scale,interpolation=cv2.INTER_CUBIC) for i in positions],True);elapsed+=seconds
                for i,candidate in zip(positions,retry):
                    if candidate[0]==result[i][0] and float(candidate[1])>=.93 and minimum_glyph(candidate)>=.6:votes[i]+=1
            stable.update(i for i,count in votes.items() if count==2)
        rescued={};verified=set();attempted=set()
        from opencc import OpenCC
        if self.normalizer is None:self.normalizer=OpenCC('t2s')
        other_by_index=dict(zip(indices,alternative))
        def disagrees(i):
            if i not in other_by_index:return False
            text,score=full[i][:2];other_text,other_score=other_by_index[i][:2]
            a,b=comparison_text(text,self.normalizer),comparison_text(other_text,self.normalizer)
            enough=min(native_count(a),native_count(b))>=3
            severe=min(float(score),float(other_score))>=.86 and abs(float(score)-float(other_score))<.035 and SequenceMatcher(None,a,b).ratio()<.7
            # One confident wrong character is still a real disagreement. A
            # small whole-line confidence advantage must not erase the other
            # reading; two detailed visual views must confirm the candidate.
            # Script variants and punctuation compare identically.
            strong=min(float(score),float(other_score))>=.92 and abs(float(score)-float(other_score))<.08 and a!=b
            return enough and (severe or strong)
        deadline=time.monotonic()+max(0.,min(30.,float(os.environ.get('TRUYENDICH_CJK_RECHECK_SECONDS','10'))))
        ambiguous_indices=[i for i in indices if disagrees(i)]
        for i in ambiguous_indices:
            if time.monotonic()>=deadline:break
            attempted.add(i)
            try:candidate,seconds=self.repair_disagreement(images[i],full[i],other_by_index[i]);elapsed+=seconds
            except (OSError,RuntimeError,ValueError):candidate=None
            if candidate is not None:
                result[i]=candidate[:2];selected_full[i]=candidate;verified.add(i);self.corrections+=1
                rescued[i]={'disagreement_recheck':True,'detailed_consensus':dict(self.last_disagreement)}
        # Ordinary lines keep the mobile recognizers. Detailed probes share a
        # time budget; unattempted rows retain an explicit deferred flag.
        repairs=[i for i in indices if i not in verified and (minimum_glyph(selected_full[i])<.8 or float(result[i][1])<.8)]
        for i in repairs:
            if time.monotonic()>=deadline:break
            attempted.add(i)
            short=native_count(result[i][0])<=12 and images[i].shape[1]<=images[i].shape[0]*(5 if native_count(result[i][0])<=2 else 14)
            try:
                if short:
                    other=full[i] if result[i][0]!=full[i][0] else dict(zip(indices,alternative)).get(i)
                    candidate,seconds=self.repair_short(images[i],selected_full[i],anchor_value=other)
                else:candidate,seconds=self.repair_glyph(images[i],selected_full[i])
                elapsed+=seconds
            except (OSError,RuntimeError,ValueError):
                self.rescue_failed=True
                logging.warning('Detailed Chinese OCR probe failed; retaining source evidence.',exc_info=True)
                continue
            if candidate is not None:
                rescued[i]={'raw_confidence':float(sum(candidate[2][4])/len(candidate[2][4])),
                            'local_glyph_recheck':not short,'short_glyph_recheck':short}
                result[i]=candidate[:2];selected_full[i]=candidate;self.corrections+=1
        self.decisions=[];needs_detail=set(ambiguous_indices+repairs)
        for i,(selected,confidence) in enumerate(result):
            candidate=other_by_index.get(i,full[i])
            text,score=full[i][:2];other_text,other_score=candidate[:2]
            from opencc import OpenCC
            if self.normalizer is None:self.normalizer=OpenCC('t2s')
            a,b=comparison_text(text,self.normalizer),comparison_text(other_text,self.normalizer)
            ambiguous=i not in verified and disagrees(i)
            self.decisions.append({'selected':selected,'confidence':float(confidence),'other':text if selected!=text else other_text,
                                   'other_confidence':float(score if selected!=text else other_score),'compared':i in other_by_index,'alternate_selected':selected!=text,'ambiguous':ambiguous,
                                   'minimum_glyph':minimum_glyph(selected_full[i]),'weak_glyph':minimum_glyph(selected_full[i])<.8,'stable_recheck':i in stable and not ambiguous,
                                   'detail_deferred':i in needs_detail and i not in attempted,'batch_index':i,**rescued.get(i,{})})
        return result,elapsed

def alternate_recognizer(language,options):
    # Same installed library configuration as RapidOCR; only the Rec model changes.
    from rapidocr_onnxruntime.main import DEFAULT_CFG_PATH
    from rapidocr_onnxruntime.utils import read_yaml,update_model_path,UpdateParameters
    from rapidocr_onnxruntime.ch_ppocr_rec import TextRecognizer
    from core import assets_path
    config=update_model_path(read_yaml(DEFAULT_CFG_PATH))
    values=dict(options)
    if language=='zh':values['rec_model_path']=str(assets_path()/'chinese_cht_PP-OCRv3_rec_mobile.onnx')
    else:values.pop('rec_model_path',None)
    config=UpdateParameters()(config,**values)
    return TextRecognizer(config['Rec'])

def detailed_recognizer(options):
    import models
    if not models.installed('chinese_detail'):return None
    from rapidocr_onnxruntime.main import DEFAULT_CFG_PATH
    from rapidocr_onnxruntime.utils import read_yaml,update_model_path,UpdateParameters
    from rapidocr_onnxruntime.ch_ppocr_rec import TextRecognizer
    values={**options,'rec_model_path':str(models.model_path('chinese_detail'))}
    config=UpdateParameters()(update_model_path(read_yaml(DEFAULT_CFG_PATH)),**values)
    return TextRecognizer(config['Rec'])

def vertical_strip(tile,rect):
    """Segment by ink rows and real gaps, instead of guessing equal-height cells."""
    import cv2
    import numpy as np
    from PIL import Image
    left,top,right,bottom=map(int,rect)
    crop=tile.crop((max(0,left-1),max(0,top-1),min(tile.width,right+1),min(tile.height,bottom+1))).convert('RGB')
    if crop.width<4 or crop.height<crop.width*1.8:return None
    gray=cv2.cvtColor(np.asarray(crop),cv2.COLOR_RGB2GRAY)
    _,mask=cv2.threshold(gray,0,255,cv2.THRESH_BINARY_INV+cv2.THRESH_OTSU)
    if float(np.median(gray))<120:mask=255-mask
    rows=(np.count_nonzero(mask,axis=1)>=max(1,int(crop.width*.08))).astype(np.uint8)
    # Connect strokes within a glyph, but retain the gaps between vertically
    # spaced glyphs. A .4-width closing merged full Japanese columns into one
    # invalid band and silently left only the large Han fragments recognised.
    edges=np.diff(np.r_[0,rows.astype(np.int16),0]);starts=np.flatnonzero(edges==1);ends=np.flatnonzero(edges==-1)
    gaps=sorted(set(int(x) for x in starts[1:]-ends[:-1] if x>0))
    closing=max(2,int(crop.width*.18))
    if len(gaps)>1:
        jumps=[gaps[i+1]-gaps[i] for i in range(len(gaps)-1)]
        # A thin kana can contain a tiny stroke gap and a larger internal gap
        # (e.g. 1, 10), followed by the real character gaps (18+). Treat nearby
        # large jumps as one internal cluster rather than splitting the kana.
        largest=max(jumps)
        split=max(i for i,jump in enumerate(jumps) if jump>=largest*.8)
        if jumps[split]>=4:closing=max(closing,min(int(crop.width*.35),gaps[split]+2))
    rows=cv2.morphologyEx(rows[:,None],cv2.MORPH_CLOSE,np.ones((closing,1),np.uint8)).ravel()
    edges=np.diff(np.r_[0,rows.astype(np.int16),0]);starts=np.flatnonzero(edges==1);ends=np.flatnonzero(edges==-1)
    bands=[(int(a),int(b)) for a,b in zip(starts,ends) if b-a>=2]
    if not 2<=len(bands)<=60 or any(b-a>crop.width*1.7 for a,b in bands):return None
    cell=max(crop.width,max(b-a for a,b in bands))+4
    strip=Image.new('RGB',(cell*len(bands),cell),'white' if np.median(gray)>120 else 'black')
    for i,(a,b) in enumerate(bands):
        part=crop.crop((0,max(0,a-1),crop.width,min(crop.height,b+1)))
        strip.paste(part,(i*cell+(cell-part.width)//2,(cell-part.height)//2))
    return strip

def recover_japanese_columns(tile,result,engine,language='ja'):
    """Re-read aligned fragments together, including gaps the detector missed."""
    import numpy as np
    from core import rect_of
    columns=[];unclaimed=[];engine.column_pending=[];engine.column_reads=[]
    for item in sorted(result or [],key=lambda r:rect_of(r[0])[1]):
        rect=rect_of(item[0]);w,h=rect[2]-rect[0],rect[3]-rect[1]
        if h<w*.8 or w<6:unclaimed.append(item);continue
        match=None
        for col in columns:
            box=col['rect'];cw=box[2]-box[0];gap=rect[1]-box[3]
            if abs((rect[0]+rect[2]-box[0]-box[2])/2)<=max(w,cw)*.55 and gap<=max(w,cw)*3:
                if gap>0:
                    pixels=np.asarray(tile.crop((max(rect[0],box[0]),box[3],min(rect[2],box[2]),rect[1])))
                    if pixels.size and float(np.median(pixels))<180:continue
                match=col;break
        if match is None:columns.append({'rect':list(rect),'items':[item]})
        else:
            match['items'].append(item);match['rect']=[min(rect[0],match['rect'][0]),min(rect[1],match['rect'][1]),max(rect[2],match['rect'][2]),max(rect[3],match['rect'][3])]
    probes=[]
    for col in columns:
        box=col['rect'];w=box[2]-box[0]
        single=len(col['items'])==1
        if single and box[3]-box[1]<w*1.8:
            unclaimed.extend(col['items']);continue
        # Small end margins can recover an omitted first/last glyph. Restrict
        # this extension to pale caption backgrounds, never arbitrary artwork.
        box=[box[0],box[1],box[2],box[3]]
        for edge,delta in ((1,-int(w)),(3,int(w))):
            candidate=max(0,min(tile.height,box[edge]+delta))
            a,b=sorted((box[edge],candidate));p=np.asarray(tile.crop((box[0],a,box[2],b)))
            if p.size and np.median(p)>200:
                bad=np.flatnonzero(p[:,[0,-1]].mean(axis=(1,2))<180)
                if len(bad):candidate=a+int(bad[-1])+3 if edge==1 else a+int(bad[0])-2
                box[edge]=max(0,min(tile.height,candidate))
        strip=vertical_strip(tile,box)
        if strip is None:unclaimed.extend(col['items']);continue
        expected=strip.width//strip.height
        probes.append((col,box,np.asarray(strip)[:,:,::-1].copy(),expected))
    if probes:
        answers,_=engine.text_rec([p[2] for p in probes])
        decisions=getattr(engine.text_rec,'decisions',[])
        decisions=list(decisions) if isinstance(decisions,list) else []
        # Reformatting vertical columns can recover kana that a Han recognizer
        # confidently skipped. Require a second agreeing view and preserve the
        # original well-read Han anchors before accepting a replacement.
        import cv2
        values,_=engine.text_rec([cv2.copyMakeBorder(p[2],4,4,8,8,cv2.BORDER_CONSTANT,value=tuple(int(x) for x in np.median(p[2][[0,-1]],axis=(0,1)))) for p in probes])
        second_decisions=getattr(engine.text_rec,'decisions',[])
        second_decisions=list(second_decisions) if isinstance(second_decisions,list) else []
        from opencc import OpenCC
        norm=OpenCC('t2s')
        def glyphs(text):return sum(unicodedata.category(c)[0] in ('L','N') for c in text)
        for i,(col,box,_,expected) in enumerate(probes):
            text,confidence=answers[i] if i<len(answers) else ('',0.)
            previous=''.join(str(item[1]) for item in col['items']);old=np.mean([float(item[2]) for item in col['items']])
            other,score=values[i] if i<len(values) else ('',0.)
            anchors=iter(comparison_text(text,norm))
            # Han anchors remain useful when mobile OCR omitted the smaller
            # kana. Counting only Han here incorrectly rejected complete kana
            # sentences and marked them as missing several characters.
            # Separately detected fragments may join strokes from two kana
            # into one confident Han guess (two cropped こ can read as 二).
            # Complete-column two-view evidence can supersede those fragments;
            # retain anchors when replacing an existing whole-column read.
            known=''.join(c for c in comparison_text(previous,norm) if '\u3400'<=c<='\u9fff') if old>=.9 and len(col['items'])==1 else ''
            preserves=all(any(candidate==char for candidate in anchors) for char in known)
            accepted=min(confidence,score)>=.9 and confidence>=old-.035 and glyphs(text)>=expected and comparison_text(text,norm)==comparison_text(other,norm) and preserves
            if language in ('zh','zt'):
                first_meta=decisions[i] if i<len(decisions) else {}
                second_meta=second_decisions[i] if i<len(second_decisions) else {}
                accepted=accepted and min(first_meta.get('minimum_glyph',1.),second_meta.get('minimum_glyph',1.))>=.85
            if accepted:
                x1,y1,x2,y2=box;unclaimed.append(([[x1,y1],[x2,y1],[x2,y2],[x1,y2]],text,confidence))
                meta=decisions[i] if i<len(decisions) and decisions[i].get('selected')==text else {}
                engine.column_reads.append({'rect':box,'selected':text,'confidence':float(confidence),'language':meta.get('language',language),
                    'reading':{'vertical_consensus':True,'expected_glyphs':expected,'first':text,'second':other,'second_confidence':float(score)},'unresolved':False})
            else:
                unclaimed.extend(col['items'])
                engine.column_pending.append({'rect':box,'reason':'vertical_glyph_coverage' if expected>glyphs(previous) else 'vertical_recheck_disagreement'})
    return unclaimed
