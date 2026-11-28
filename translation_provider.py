"""Replaceable text-engine boundary. Stable IDs are independent of UI array positions."""
from dataclasses import dataclass
import hashlib
import json

REVISION='local-provider-v1'

@dataclass(frozen=True)
class Capabilities:
    languages:tuple
    structured_output:bool=False
    multimodal:bool=False
    context:bool=False
    cancellation:bool=True
    max_batch:int=1

def requests_for(sources,language,ids=()):
    requests=[{'region_id':ids[i] if i<len(ids) else hashlib.sha256(f'{i}:{source}'.encode()).hexdigest()[:24],
               'source':source,'source_hash':hashlib.sha256(source.encode()).hexdigest(),'language':language} for i,source in enumerate(sources)]
    if len({item['region_id'] for item in requests})!=len(requests):raise ValueError('Yêu cầu có mã vùng trùng nhau.')
    return requests

def validate_results(requests,records):
    """Order may vary; missing/duplicate/foreign IDs cannot shift translations."""
    if not isinstance(records,list) or len(records)!=len(requests):raise ValueError('Bộ dịch trả thiếu hoặc thừa vùng.')
    expected={item['region_id']:item for item in requests};found={}
    for record in records:
        if not isinstance(record,dict) or record.get('region_id') not in expected or record['region_id'] in found:raise ValueError('Bộ dịch trả mã vùng lạ hoặc trùng.')
        request=expected[record['region_id']]
        if record.get('source_hash')!=request['source_hash']:raise ValueError('Bản dịch thuộc nguồn chữ cũ.')
        text=record.get('text')
        if text is not None and (not isinstance(text,str) or not text.strip()):raise ValueError('Bộ dịch trả nội dung không hợp lệ.')
        found[record['region_id']]=text
    return [found[item['region_id']] for item in requests]

class LocalTextProvider:
    """Existing GPU runs one target per request; CPU maps its ordered local batch.

    Neither engine promises JSON from the model itself. The adapter associates
    each single target/result before validating the public result contract.
    """
    def __init__(self,translate,capabilities):self.translate=translate;self.capabilities=capabilities
    def run(self,requests,cancel,**kwargs):
        if any(item['language'] not in self.capabilities.languages for item in requests):raise ValueError('Engine không hỗ trợ ngôn ngữ này.')
        outputs=self.translate([item['source'] for item in requests],cancel,**kwargs)
        if not isinstance(outputs,list) or len(outputs)!=len(requests):raise ValueError('Engine trả sai số ô thoại.')
        records=[{'region_id':item['region_id'],'source_hash':item['source_hash'],'text':text,'status':'failed' if text is None else 'translated'} for item,text in zip(requests,outputs)]
        validate_results(requests,records)
        return records
