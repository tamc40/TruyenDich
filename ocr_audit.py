"""Stable region identities and truthful completion, independent of the renderer."""
import hashlib
import json
import copy
import re

REVISION='region-ledger-v2-persistent'
def identity(page,kind,rect):
    return hashlib.sha256(json.dumps([page,kind,[round(float(x),1) for x in rect]],separators=(',',':')).encode()).hexdigest()[:20]
def _valid_id(value):
    return isinstance(value,str) and bool(re.fullmatch(r'[a-f0-9]{20,32}',value))

def _iou(a,b):
    inter=max(0,min(a[2],b[2])-max(a[0],b[0]))*max(0,min(a[3],b[3])-max(a[1],b[1]))
    union=max(0,a[2]-a[0])*max(0,a[3]-a[1])+max(0,b[2]-b[0])*max(0,b[3]-b[1])-inter
    return inter/max(1,union)

def reconcile_identities(fresh,old):
    """Inherit IDs only for unambiguous one-to-one spatial matches."""
    result=copy.deepcopy(fresh)
    scores={i:sorted([(j,_iou(g['rect'],previous['rect'])) for j,previous in enumerate(old)
                     if _valid_id(previous.get('region_id'))],key=lambda item:-item[1])
            for i,g in enumerate(result)}
    for i,group in enumerate(result):
        matches=[(j,s) for j,s in scores[i] if s>=.35]
        if matches:group['previous_region_ids']=[old[j]['region_id'] for j,_ in matches]
        if not matches or matches[0][1]<.65:continue
        j,score=matches[0]
        rivals=sorted([(k,next((s for n,s in values if n==j),0)) for k,values in scores.items()],key=lambda item:-item[1])
        if rivals[0][0]!=i or (len(rivals)>1 and rivals[1][1]>.35):continue
        if len(matches)>1 and matches[1][1]>.35:continue
        group['region_id']=old[j]['region_id']
        if old[j].get('identity_page'):group['identity_page']=old[j]['identity_page']
        for line in group.get('lines',[]):
            if 'rect' not in line and line.get('points'):
                line['rect']=[min(p[0] for p in line['points']),min(p[1] for p in line['points']),max(p[0] for p in line['points']),max(p[1] for p in line['points'])]
            candidates=sorted([(p,_iou(line['rect'],p['rect'])) for p in old[j].get('lines',[]) if _valid_id(p.get('line_id'))],key=lambda item:-item[1])
            if candidates and candidates[0][1]>=.7 and (len(candidates)==1 or candidates[1][1]<.3):
                line['line_id']=candidates[0][0]['line_id']
    return result

def label_groups(groups,page):
    used=set();used_lines=set()
    for group in groups:
        same_page=group.get('identity_page',page)==page
        candidate=group.get('region_id') if same_page else None
        if not _valid_id(candidate) or candidate in used:candidate=identity(page,'region',group['rect'])
        if candidate in used:candidate=hashlib.sha256((candidate+str(len(used))).encode()).hexdigest()[:20]
        group['region_id']=candidate;group['identity_page']=page;used.add(candidate)
        for line in group.get('lines',[]):
            if 'rect' not in line and line.get('points'):
                line['rect']=[min(p[0] for p in line['points']),min(p[1] for p in line['points']),max(p[0] for p in line['points']),max(p[1] for p in line['points'])]
            candidate=line.get('line_id') if same_page else None
            if not _valid_id(candidate) or candidate in used_lines:candidate=identity(page,'line',line['rect'])
            if candidate in used_lines:candidate=hashlib.sha256((candidate+str(len(used_lines))).encode()).hexdigest()[:20]
            line['line_id']=candidate;used_lines.add(candidate)
        weak=[line['line_id'] for line in group.get('lines',[]) if line.get('ocr_unresolved')]
        if weak:group['unresolved_lines']=weak
        else:group.pop('unresolved_lines',None)
    return groups
def retain_completed(fresh,old,terms=None):
    """Repair only uncertain/untranslated areas; never replace manual regions."""
    from core import overlap_ratio
    from translation_validation import semantic_issue
    protected=[]
    for group in old:
        if group.get('manual') or group.get('keep_original') or (group.get('translation') and not group.get('ocr_unresolved') and not group.get('translation_rejected') and not group.get('unchanged_original') and group.get('translation_backend')!='original' and not semantic_issue(group['source'],group['translation'],group.get('language','en'),terms)):
            g=copy.deepcopy(group);g['preserved_translation']=True;protected.append(g)
    new=[]
    for group in reconcile_identities(fresh,old):
        obstacles=[g for g in protected if overlap_ratio(group['rect'],g['rect'])>.6]
        if not obstacles:new.append(group);continue
        # A new detector can merge a previously translated balloon with an
        # unread neighbour. Removing that entire merged group loses the neighbour.
        rows=[line for line in group.get('lines',[]) if not any(overlap_ratio(line['rect'],g['rect'])>.6 for g in obstacles)]
        if not rows:continue
        from core import reading_order
        from dialogue_text import join_ocr_lines
        repaired=copy.deepcopy(group);rows=reading_order(copy.deepcopy(rows))
        repaired.update(lines=rows,rect=[min(r['rect'][0] for r in rows),min(r['rect'][1] for r in rows),max(r['rect'][2] for r in rows),max(r['rect'][3] for r in rows)],
            source=join_ocr_lines(rows,group.get('language','en')),translation='',bubble=None,bubble_id=None)
        for key in ('area','source_raw','ocr_unresolved','low_confidence','region_id','unresolved_lines'):repaired.pop(key,None)
        if any(line.get('ocr_unresolved') for line in rows):repaired.update(ocr_unresolved=True,low_confidence=True)
        new.append(repaired)
    return sorted([*new,*protected],key=lambda g:(g['rect'][1],g['rect'][0]))
def summary(groups,stats=None):
    stats=stats or {};translated=kept=blocked=0
    for group in groups:
        if group.get('keep_original'):kept+=1
        elif ((group.get('ocr_unresolved') or group.get('translation_rejected')) and not group.get('manual')) or group.get('unchanged_original') or not (group.get('translation') or '').strip():blocked+=1
        elif group.get('translation_backend')=='original' and not group.get('manual'):blocked+=1
        else:translated+=1
    missing=int(stats.get('unread_text_regions',0) or 0)
    render_issues=sum(bool(g.get('overflow') or g.get('layout_conflict')) for g in groups if not g.get('keep_original'))
    return {'revision':REVISION,'detected':len(groups)+missing,'translated':translated,'kept':kept,'blocked':blocked,'render_issues':render_issues,
            'unread':missing,'pending':blocked+missing,'complete':not (blocked+missing) and (bool(groups) or bool(stats.get('coverage_scan_complete'))),
            'no_text_confirmed':not groups and not missing and bool(stats.get('coverage_scan_complete'))}
def ledger(groups,regions,page,stats=None):
    label_groups(groups,page);items=[]
    for group in groups:
        entry={'id':group['region_id'],'rect':group['rect'],'language':group.get('language'),'kind':group.get('kind','dialogue' if group.get('bubble') else 'narration'),
               'lines':[{'id':line['line_id'],'rect':line['rect'],'text':line['text'],'confidence':line.get('confidence'),
                         'reading':line.get('ocr_reading'),'unresolved':bool(line.get('ocr_unresolved'))} for line in group.get('lines',[])]}
        entry['status']='kept' if group.get('keep_original') else 'ocr_pending' if group.get('ocr_unresolved') and not group.get('manual') else 'translated' if group.get('translation') and not group.get('unchanged_original') else 'recognised'
        if group.get('translation_rejected') and not group.get('manual'):
            entry.update(status='translation_pending',reason=group['translation_rejected'])
        if group.get('unresolved_lines'):entry['reason']='unresolved_lines';entry['unresolved_lines']=group['unresolved_lines']
        entry['stages']={'ocr':'pending' if group.get('ocr_unresolved') and not group.get('manual') else 'done',
                         'translation':entry['status'],
                         'render':'pending' if group.get('overflow') or group.get('layout_conflict') else 'done'}
        items.append(entry)
    from core import overlap_ratio
    for region in regions or []:
        if region.get('cls') not in (1,2) or region.get('score',1)<.6:continue
        if any(overlap_ratio(region['box'],g['rect'])>.5 for g in groups):continue
        items.append({'id':identity(page,'missing',region['box']),'rect':region['box'],'status':'ocr_pending','reason':'no_recognised_line','lines':[]})
    return {'revision':REVISION,'page_hash':page,'regions':items,'summary':summary(groups,stats)}
