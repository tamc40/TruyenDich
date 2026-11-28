"""Conservative XY ordering for text regions; uncertain layouts keep geometric order."""
import hashlib

VERSION='reading-layout-v1'

def order_groups(groups,direction='vertical'):
    if direction not in ('vertical','ltr','rtl'):direction='vertical'
    if direction=='vertical':return sorted(groups,key=lambda g:(g['rect'][1],g['rect'][0]))
    # Recursive whitespace cuts; do not join text, only order independent blocks.
    def split(items):
        if len(items)<2:return items
        for axis in (1,0):
            ordered=sorted(items,key=lambda g:g['rect'][axis]);edge=ordered[0]['rect'][axis+2]
            for i,item in enumerate(ordered[1:],1):
                if item['rect'][axis]-edge>max(10,min(item.get('line_height',20),ordered[i-1].get('line_height',20))*.6):
                    a,b=split(ordered[:i]),split(ordered[i:])
                    return b+a if axis==0 and direction=='rtl' else a+b
                edge=max(edge,item['rect'][axis+2])
        return sorted(items,key=lambda g:(g['rect'][1],-g['rect'][0] if direction=='rtl' else g['rect'][0]))
    return split(list(groups))

def scenes(groups,page_id,height=None):
    """Explicit scene markers or large gutters partition source references conservatively."""
    index=0;end=None
    for group in groups:
        top=group['rect'][1]
        gap=max(100,group.get('line_height',24)*6)
        if end is not None and (group.get('scene_break') or top-end>gap):index+=1
        group['scene_id']=hashlib.sha256(f'{page_id}:scene:{index}'.encode()).hexdigest()[:20]
        end=max(end or 0,group['rect'][3])
    return groups
