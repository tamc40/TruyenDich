"""Install pinned, checksum-verified official GPU assets; safe to resume."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import time
import zipfile
import requests

ROOT = Path(__file__).resolve().parent
GPU = ROOT / 'assets' / 'gpu'

def sha256(path):
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(4*1024*1024),b''):digest.update(chunk)
    return digest.hexdigest()

def download(url,path,digest=None,size=None):
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists() and (size is None or path.stat().st_size==size) and (digest is None or sha256(path)==digest):return
    part=path.with_name(path.name+'.part')
    for attempt in range(5):
        offset=part.stat().st_size if part.exists() else 0
        try:
            with requests.get(url,headers={'Range':f'bytes={offset}-'} if offset else {},stream=True,timeout=(30,90)) as response:
                response.raise_for_status()
                append=offset>0 and response.status_code==206
                if not append:offset=0
                last=time.monotonic()
                with part.open('ab' if append else 'wb') as stream:
                    for chunk in response.iter_content(1024*1024):
                        if not chunk:continue
                        stream.write(chunk);offset+=len(chunk)
                        if time.monotonic()-last>15:
                            print(json.dumps({'download':path.name,'bytes':offset,'total':size}),flush=True);last=time.monotonic()
            if size is not None and part.stat().st_size!=size:raise ValueError('Incomplete download')
            if digest and sha256(part)!=digest:
                part.unlink();raise ValueError('Checksum mismatch; retry from zero')
            part.replace(path);print(json.dumps({'verified':path.name,'bytes':path.stat().st_size}),flush=True);return
        except Exception as exc:
            print(json.dumps({'attempt':attempt+1,'error':str(exc)}),flush=True)
            if attempt==4:raise
            time.sleep(2)

def install():
    runtime=json.loads((GPU/'runtime-download.json').read_text(encoding='utf-8'))
    asset=runtime['assets'][0]
    archive=ROOT/'downloads'/asset['name']
    download(asset['browser_download_url'],archive,asset['digest'].split(':',1)[1],asset['size'])
    destination=GPU/'runtime';destination.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(archive) as package:
        for member in package.infolist():
            relative=PurePosixPath(member.filename)
            if relative.is_absolute() or '..' in relative.parts or ':' in member.filename:raise ValueError('Unsafe runtime archive')
            package.extract(member,destination)
    model_repo='tencent/Hy-MT2-1.8B-GGUF'
    model_commit='a0c709d9fac510f2c807aa3af52872340dc37a4a'
    model_file='Hy-MT2-1.8B-Q6_K.gguf'
    model_sha256='d98fe604dec1f28f58f80d7d560f7177e584d3b8e5835862687660e5ff97cb40'
    model_size=1474785120
    base=f'https://huggingface.co/{model_repo}/resolve/{model_commit}/'
    model_path=GPU/'models'/model_file
    download(base+model_file,model_path,model_sha256,model_size)
    with model_path.open('rb') as stream:
        if stream.read(4)!=b'GGUF':raise ValueError('Invalid model header')
    download(base+'LICENSE.txt',GPU/'Hy-MT2-LICENSE.txt')
    download(base+'README.md',GPU/'Hy-MT2-README.md')
    download('https://raw.githubusercontent.com/ggml-org/llama.cpp/b11146/LICENSE',GPU/'llama-LICENSE')
    executable=next(destination.rglob('llama-server.exe'))
    files={str(path.relative_to(GPU)).replace('\\','/'):sha256(path) for path in destination.rglob('*') if path.is_file()}
    manifest={'runtime_tag':runtime['tag'],'runtime_archive_sha256':asset['digest'].split(':',1)[1],'runtime_exe':str(executable.relative_to(GPU)).replace('\\','/'),'runtime_files':files,'model_repo':model_repo,'model_commit':model_commit,'model_file':'models/'+model_file,'model_sha256':model_sha256,'model_size':model_size,'label':'Hy-MT2-1.8B · Q6_K','thinking':False,'base_model':'tencent/Hy-MT2-1.8B'}
    (GPU/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    print(json.dumps({'installed':manifest['label'],'model_sha256':manifest['model_sha256']}),flush=True)

if __name__=='__main__':install()
