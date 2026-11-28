"""Optional AI models: registry, integrity check and resumable download.

Only model weight files are downloaded; all integration code in this
application is original. Each file is pinned by size and SHA-256 (or the git
blob id for small non-LFS files) so a corrupted or substituted download is
never loaded.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import threading

MODELS = {
    "chinese_detail": {
        "label": "Đọc lại chữ Trung khó (PP-OCRv5)",
        "description": "Đối chiếu chữ nhỏ và chữ viền khó đọc bằng vùng chữ ngắn. Chỉ chạy khi OCR thường chưa chắc chắn.",
        "license": "Apache-2.0 · PaddleOCR / RapidAI",
        "files": [{"name": "ch_PP-OCRv5_rec_server.onnx", "url": "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/onnx/PP-OCRv5/rec/ch_PP-OCRv5_rec_server.onnx",
                   "size": 84577022, "sha256": "e09385400eaaaef34ceff54aeb7c4f0f1fe014c27fa8b9905d4709b65746562a"}],
    },
    "detector": {
        "label": "Nhận diện ô thoại (AI)",
        "description": "Tìm bong bóng thoại và vùng chữ chính xác hơn, kể cả ô màu, ô tối, khung tường thuật.",
        "license": "Apache-2.0 · ogkalu/comic-text-and-bubble-detector",
        "files": [{"name": "comic-detector-v4s-int8.onnx", "url": "https://huggingface.co/ogkalu/comic-text-and-bubble-detector/resolve/main/detector-v4-s_int8.onnx",
                   "size": 11120765, "sha256": "5fe9e4f576e49d4e7e8b0e029d6d3cdc252abd4694113e1cae120e62c931ea79"}],
    },
    "inpaint": {
        "label": "Xoá chữ thông minh (LaMa)",
        "description": "Vẽ lại nền khi chữ nằm trên hình vẽ phức tạp, thay cho vết nhoè.",
        "license": "Apache-2.0 / MIT · mayocream/lama-manga-onnx (AnimeMangaInpainting)",
        "files": [{"name": "lama-manga.onnx", "url": "https://huggingface.co/mayocream/lama-manga-onnx/resolve/main/lama-manga.onnx",
                   "size": 207482644, "sha256": "4512adab295ee5a5e02ccd1bdf8d45dccbac88309d9cff1532ffd5de876f02a4"}],
    },
    "manga_ocr": {
        "label": "Đọc chữ Nhật cho manga (manga-ocr)",
        "description": "Đọc chữ Nhật dọc/viết tay trong manga chính xác hơn.",
        "license": "Apache-2.0 (kha-white/manga-ocr, jzhang533/manga-ocr-base-2025) · bản ONNX l0wgear",
        "files": [
            {"name": "encoder_model.onnx", "url": "https://huggingface.co/l0wgear/manga-ocr-2025-onnx/resolve/main/encoder_model.onnx",
             "size": 22356885, "sha256": "f87668ae0f62d6f032dac6b213e8c0fea84cd15895ac8cab624cc9a2f49d4a27"},
            {"name": "decoder_model.onnx", "url": "https://huggingface.co/l0wgear/manga-ocr-2025-onnx/resolve/main/decoder_model.onnx",
             "size": 118053454, "sha256": "6b1fb216d542c4b2a4fa5b9d7ae3522081eb85fb959d2cecd28055af956a8a5e"},
            {"name": "vocab.txt", "url": "https://huggingface.co/l0wgear/manga-ocr-2025-onnx/resolve/main/vocab.txt",
             "size": 24072, "git_sha1": "c2bd4e463e91d61f0c6e9a0cdaa221a50384c4dc"},
        ],
    },
}


def models_root():
    from core import assets_path
    import sys
    override = os.environ.get("TRUYENDICH_MODELS")
    if override:
        return Path(override)
    if getattr(sys, "frozen", False):
        # The bundled program folder may be read-only; downloads go to the user profile.
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "TruyenDich" / "models"
    return assets_path() / "models"


def model_path(model, name=None):
    spec = MODELS[model]
    return models_root() / model / (name or spec["files"][0]["name"])


def _verified_marker(model):
    return models_root() / model / "verified.json"


def installed(model):
    """Cheap check (sizes + marker written after a full hash check)."""
    spec = MODELS[model]
    try:
        marker = json.loads(_verified_marker(model).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    for item in spec["files"]:
        path = model_path(model, item["name"])
        if not path.is_file() or path.stat().st_size != item["size"] or marker.get(item["name"]) != path.stat().st_mtime_ns:
            return False
    return True


def status():
    result = {}
    for key, spec in MODELS.items():
        result[key] = {"label": spec["label"], "description": spec["description"], "license": spec["license"],
                       "installed": installed(key), "size_mb": round(sum(f["size"] for f in spec["files"]) / 1e6)}
    return result


def _digest(path, item):
    if item.get("sha256"):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        return digest.hexdigest() == item["sha256"]
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == item["git_sha1"]


def download(model, progress=None, cancel=None):
    """Download and verify every file of a model; resumes partial downloads."""
    import requests
    spec = MODELS[model]
    folder = models_root() / model
    folder.mkdir(parents=True, exist_ok=True)
    total = sum(f["size"] for f in spec["files"])
    done = 0
    marker = {}
    with requests.Session() as session:
        session.trust_env = True
        for item in spec["files"]:
            path = folder / item["name"]
            partial = path.with_name(path.name + ".part")
            if not (path.is_file() and path.stat().st_size == item["size"]):
                start = partial.stat().st_size if partial.exists() else 0
                if start > item["size"]:
                    partial.unlink(); start = 0
                headers = {"Range": f"bytes={start}-"} if start else {}
                with session.get(item["url"], headers=headers, stream=True, timeout=(15, 60)) as response:
                    if start and response.status_code != 206:
                        start = 0
                    response.raise_for_status()
                    with partial.open("ab" if start else "wb") as stream:
                        written = start
                        for block in response.iter_content(1 << 20):
                            if cancel is not None and cancel.is_set():
                                raise InterruptedError("Đã huỷ tải mô hình.")
                            stream.write(block); written += len(block)
                            if progress:
                                progress(model, (done + written) / total)
                if partial.stat().st_size != item["size"]:
                    raise ValueError(f"Tải chưa đủ {item['name']}; hãy thử lại.")
                if not _digest(partial, item):
                    partial.unlink(missing_ok=True)
                    raise ValueError(f"File {item['name']} không khớp mã kiểm tra; đã xoá, hãy tải lại.")
                partial.replace(path)
            elif not _digest(path, item):
                path.unlink(missing_ok=True)
                raise ValueError(f"File {item['name']} hỏng; đã xoá, hãy tải lại.")
            marker[item["name"]] = path.stat().st_mtime_ns
            done += item["size"]
            if progress:
                progress(model, done / total)
    _verified_marker(model).write_text(json.dumps(marker), encoding="utf-8")
    logging.info("Model %s installed", model)
    return True


_SESSIONS = {}
_SESSION_LOCK = threading.Lock()


def session(model, name=None, threads=4):
    """Shared ONNX Runtime CPU session (thread-safe for concurrent run())."""
    key = (model, name, threads)
    with _SESSION_LOCK:
        if key not in _SESSIONS:
            import onnxruntime as ort
            options = ort.SessionOptions()
            options.intra_op_num_threads = threads
            options.inter_op_num_threads = 1
            options.log_severity_level = 3
            _SESSIONS[key] = ort.InferenceSession(str(model_path(model, name)), options, providers=["CPUExecutionProvider"])
        return _SESSIONS[key]
