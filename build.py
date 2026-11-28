"""Build a portable folder, with models installed once. Python 3.12 Windows x64."""
import hashlib
import importlib.metadata
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import urllib.request
import requests
import zipfile

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"


def fetch(url,path,expected=None):
    path.parent.mkdir(parents=True,exist_ok=True)
    if not path.exists():
        partial=path.with_name(path.name+'.part')
        with requests.get(url,stream=True,timeout=(15,90)) as response:
            response.raise_for_status()
            with partial.open("wb") as output:
                for chunk in response.iter_content(1024*1024):
                    if chunk:output.write(chunk)
        partial.replace(path)
    if expected and hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
        raise ValueError(f"Checksum mismatch: {path}")


def prepare_assets():
    ASSETS.mkdir(parents=True,exist_ok=True)
    fetch("https://raw.githubusercontent.com/notofonts/noto-fonts/main/hinted/ttf/NotoSans/NotoSans-Regular.ttf",ASSETS/"NotoSans-Regular.ttf")
    fetch("https://raw.githubusercontent.com/notofonts/noto-fonts/main/LICENSE",ASSETS/"OFL.txt")
    fetch("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv4/rec/en_PP-OCRv4_rec_mobile.onnx",ASSETS/"en_rec.onnx","e8770c967605983d1570cdf5352041dfb68fa0c21664f49f47b155abd3e0e318")
    for name, digest in (("japan_PP-OCRv4_rec_mobile", "e1075a67dba758ecfc7ebc78a10ae61c95ac8fb66a9c86fab5541e33f085cb7a"), ("chinese_cht_PP-OCRv3_rec_mobile", "779656d044ce388045e02ea9244724616194e63928606436cdfc6dc3c9528cc6")):
        fetch(f"https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv4/rec/{name}.onnx", ASSETS/(name+".onnx"), digest)
    fetch("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/rec/korean_PP-OCRv5_rec_mobile.onnx",ASSETS/"korean_PP-OCRv5_rec_mobile.onnx","cd6e2ea50f6943ca7271eb8c56a877a5a90720b7047fe9c41a2e541a25773c9b")
    fetch("https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/rec/latin_PP-OCRv5_rec_mobile.onnx",ASSETS/"latin_PP-OCRv5_rec_mobile.onnx","b20bd37c168a570f583afbc8cd7925603890efbcdc000a59e22c269d160b5f5a")
    for package_name in ("translate-en_vi-1_9", "translate-zh_en-1_9", "translate-ja_en-1_1", "translate-ko_en-1_1", "translate-es_en-1_9", "translate-fr_en-1_9", "translate-de_en-1_3", "translate-it_en-1_0", "translate-pt_en-1_9"):
        if (ASSETS/"translation"/package_name/"model/model.bin").exists():
            continue
        archive=ROOT/"build-assets"/(package_name+".argosmodel")
        package_url=f"https://argos-net.com/v1/{package_name}.argosmodel" if package_name.startswith(('translate-es','translate-fr','translate-de','translate-it','translate-pt')) else f"https://data.argosopentech.com/argospm/v1/{package_name}.argosmodel"
        checksums={'translate-ko_en-1_1':'6da8f3db6ca40f42b1875570a1c06856f6e17c7ef62845d85de217ba548c1471','translate-es_en-1_9':'c54df2b62fceaf54a3ce5d97db6bf56efd7940063329f6778f4212d2acb370d4',
                   'translate-fr_en-1_9':'3b3052fee6bb1e8e8e632a26a723eb2a2c7710dfe73ba61ffd9b83e85d4f14c1','translate-de_en-1_3':'becc2b0011f8249fcb89be9ecb75ba0d876b1fab93c28ee6ff0420936897d637',
                   'translate-it_en-1_0':'d2dd23b8b702f612b8127f07c7a0391f5f2a8b93344e6ddc9dd93c81824e85cb','translate-pt_en-1_9':'ae76df6f650895c16f2b582065014fab496755ca846ecb19fae81d51f332a38e'}
        fetch(package_url,archive,checksums.get(package_name))
        with zipfile.ZipFile(archive) as package:
            for item in package.infolist():
                relative=PurePosixPath(item.filename)
                if ".." in relative.parts or relative.is_absolute():
                    raise ValueError("Unsafe path in model archive")
                if "model" in relative.parts or relative.name in ("sentencepiece.model","bpe.model","metadata.json","README.md","LICENSE"):
                    package.extract(item,ASSETS/"translation")
            extracted = ASSETS/"translation"/PurePosixPath(package.infolist()[0].filename).parts[0]
            destination = ASSETS/"translation"/package_name
            if extracted != destination:
                extracted.rename(destination)
    licenses=ASSETS/"licenses"
    licenses.mkdir(exist_ok=True)
    for distribution in importlib.metadata.distributions():
        name=distribution.metadata.get("Name","dependency")
        for file in distribution.files or []:
            lower=str(file).lower()
            if (".dist-info/" in lower or ".egg-info/" in lower) and any(word in lower for word in ("license","copying","notice")):
                original=Path(distribution.locate_file(file))
                if original.is_file():
                    dest=licenses/name/Path(*PurePosixPath(str(file)).parts[1:])
                    dest.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(original,dest)
    fetch("https://raw.githubusercontent.com/python/cpython/3.12/LICENSE",licenses/"Python-LICENSE.txt")
    fetch("https://raw.githubusercontent.com/PaddlePaddle/PaddleOCR/main/LICENSE",licenses/"PaddleOCR-APACHE-2.0.txt")
    fetch("https://raw.githubusercontent.com/argosopentech/argos-translate/master/LICENSE",licenses/"Argos-MIT.txt")
    (ASSETS/"THIRD_PARTY.md").write_text('''# Third-party attribution

OCR: RapidOCR and PaddleOCR, Apache License 2.0.
https://github.com/RapidAI/RapidOCR
https://github.com/PaddlePaddle/PaddleOCR

Latin OCR: official RapidAI Latin PP-OCRv5 mobile recognizer, Apache License 2.0.
Language detection: Lingua Python, Apache License 2.0.
https://github.com/pemistahl/lingua-py
Spanish BPE preprocessing: sacremoses (MIT) and subword-nmt (MIT).
https://github.com/hplt-project/sacremoses
https://github.com/rsennrich/subword-nmt

Chinese word boundaries for dictionary references: jieba 0.42.1, MIT;
see licenses/jieba. This only segments source text for lookup; it does not rewrite OCR.
https://github.com/fxsjy/jieba

Translation packages: Argos English–Vietnamese 1.9, Chinese–English 1.9,
Japanese–English 1.1, Korean–English 1.1, Spanish–English 1.9, French–English 1.9,
German–English 1.3, Italian–English 1.0 and Portuguese–English 1.9.
All non-English CPU routes use an English pivot. GPU routes translate directly to Vietnamese.
Argos package binaries are distributed under MIT/CC0, per maintainer clarification:
https://github.com/argosopentech/argos-translate/issues/533
See licenses/Argos-MIT.txt. Package README files retain corpus attribution.
English–Vietnamese, Chinese–English and Spanish–English are derived from OPUS-MT:
Authors: Jörg Tiedemann and Santhosh Thottingal.
Original work: OPUS-MT — Building open translation services for the World,
Proceedings of EAMT 2020, Lisbon, Portugal.
Original OPUS-MT model license: Creative Commons Attribution 4.0 International.
https://creativecommons.org/licenses/by/4.0/
https://github.com/argosopentech/argospm-index
https://github.com/Helsinki-NLP/Opus-MT
The model is used with CTranslate2 CPU quantization. No weights were retrained.

GPU translation: Tencent Hy-MT2-1.8B GGUF Q6_K, Apache License 2.0;
see gpu/Hy-MT2-LICENSE.txt and gpu/Hy-MT2-README.md.
https://huggingface.co/tencent/Hy-MT2-1.8B-GGUF
The model weights are bundled unchanged. llama.cpp runs them locally with Vulkan.

Noto Sans: Noto Project Authors, SIL Open Font License 1.1; see OFL.txt.
https://github.com/notofonts/noto-fonts

Dependency license texts are preserved in licenses/.
''',encoding="utf-8")
    from PIL import Image, ImageDraw
    icon=Image.new("RGBA",(256,256),"#142238")
    draw=ImageDraw.Draw(icon)
    draw.rounded_rectangle((30,35,226,221),radius=40,fill="#55c4a8")
    draw.polygon([(61,77),(119,85),(119,180),(61,171)],fill="#122536")
    draw.polygon([(132,85),(196,77),(196,171),(132,180)],fill="#122536")
    for yy in (103,125,147):
        draw.line((73,yy,106,yy+5),fill="#e6f3ee",width=5)
        draw.line((145,yy+5,183,yy),fill="#e6f3ee",width=5)
    icon.save(ASSETS/"icon.ico",sizes=[(16,16),(32,32),(48,48),(64,64),(128,128),(256,256)])


def build(destination=None):
    prepare_assets()
    destination=Path(destination).resolve() if destination else ROOT/"dist"
    command=[sys.executable,"-m","PyInstaller","--noconfirm","--distpath",str(destination),"--workpath",str(ROOT/"build"),str(ROOT/"TruyenDich.spec")]
    subprocess.run(command,cwd=ROOT,check=True)


if __name__=="__main__":
    build(sys.argv[1] if len(sys.argv)>1 else None)
