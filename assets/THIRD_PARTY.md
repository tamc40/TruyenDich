# Third-party attribution

OCR: RapidOCR and PaddleOCR, Apache License 2.0.
https://github.com/RapidAI/RapidOCR
https://github.com/PaddlePaddle/PaddleOCR

Latin recognition: RapidAI PP-OCRv5 Latin mobile ONNX, unchanged official weights.
https://github.com/RapidAI/RapidOCR/blob/main/python/rapidocr/default_models.yaml
Language detection: Lingua 2.1.1, Apache License 2.0; see licenses/lingua.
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

Optional detailed Chinese recognition: RapidAI PP-OCRv5 server ONNX,
version-pinned v3.9.2, PaddleOCR / RapidOCR, Apache License 2.0.
https://github.com/RapidAI/RapidOCR
https://github.com/PaddlePaddle/PaddleOCR
The immutable model is downloaded and SHA-256 verified by models.py.

Dictionary sources: Vietnamese Wiktionary (nine languages), CC-CEDICT
Chinese-English references, English Wiktionary Korean entries via Kaikki.
Derived dictionary: CC BY-SA 4.0; see dictionary/ATTRIBUTION.md,
dictionary/CC-BY-SA-4.0.txt and dictionary/manifest.json for sources and hashes.
English definitions are supplementary references, not Vietnamese translations.
