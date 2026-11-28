# Thành phần bên thứ ba (bản 1.0)

Mã tích hợp trong ứng dụng là mã tự viết. Chỉ dùng **phông chữ** và **file trọng số mô hình**; không chép mã nguồn copyleft.

## Phông chữ (đi kèm, `assets/fonts/`) — SIL Open Font License 1.1

| Phông | Nguồn | Giấy phép |
|---|---|---|
| Patrick Hand | github.com/google/fonts/ofl/patrickhand | OFL 1.1 (`OFL-PatrickHand.txt`) |
| Bangers | github.com/google/fonts/ofl/bangers | OFL 1.1 |
| Pangolin | github.com/google/fonts/ofl/pangolin | OFL 1.1 |
| Mali (Bold) | github.com/google/fonts/ofl/mali | OFL 1.1 |
| Be Vietnam Pro (Regular/Bold) | github.com/google/fonts/ofl/bevietnampro | OFL 1.1 |

Tất cả đều có bộ ký tự tiếng Việt (đã kiểm tra `METADATA.pb` subset `vietnamese`).

## Mô hình AI tuỳ chọn (tải trong Cài đặt, KHÔNG đóng gói)

Mỗi file được kiểm tra kích thước và SHA-256 trước khi dùng (xem `models.py`).

| Mô hình | Nguồn | Giấy phép |
|---|---|---|
| Nhận diện ô thoại / vùng chữ (RT-DETR, int8 ONNX) | huggingface.co/ogkalu/comic-text-and-bubble-detector | Apache-2.0 |
| Xoá chữ LaMa (manga) | huggingface.co/mayocream/lama-manga-onnx (từ AnimeMangaInpainting / LaMa) | Apache-2.0 (LaMa) · MIT |
| manga-ocr (chữ Nhật) | huggingface.co/l0wgear/manga-ocr-2025-onnx (bản ONNX của jzhang533/manga-ocr-base-2025, kha-white/manga-ocr) | Mô hình gốc Apache-2.0; repo ONNX không ghi giấy phép riêng |

> Lưu ý: repo ONNX của manga-ocr không ghi giấy phép riêng; mô hình gốc là Apache-2.0. Nếu phát hành thương mại nên tự xuất ONNX từ mô hình gốc.

## Thư viện đọc PDF (đi kèm, dùng khi mở tệp PDF)
| Thư viện | Nguồn | Giấy phép |
|---|---|---|
| pypdfium2 5.x + PDFium | github.com/pypdfium2-team/pypdfium2 | Apache-2.0 / BSD-3-Clause (PDFium) |
