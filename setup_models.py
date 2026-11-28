"""Download optional AI models: python setup_models.py [detector] [inpaint] [manga_ocr] | all"""
import sys
import models

try:sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):pass


def main(names):
    names = list(models.MODELS) if not names or names == ["all"] else names
    for name in names:
        if name not in models.MODELS:
            raise SystemExit("Không có mô hình: " + name)
        if models.installed(name):
            print(name, "đã có"); continue
        last = [-1]
        def progress(model, fraction):
            percent = int(fraction * 100)
            if percent != last[0]:
                last[0] = percent; print(f"\r{model}: {percent}%", end="", flush=True)
        models.download(name, progress)
        print(f"\r{name}: xong, đã kiểm tra SHA-256")


if __name__ == "__main__":
    main(sys.argv[1:])
