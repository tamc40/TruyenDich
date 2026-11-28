# Truyện Dịch

**Đọc manga, manhwa và webtoon bằng tiếng Việt ngay trên Windows.** Mở ảnh hoặc dán link chương, Truyện Dịch nhận chữ, dịch và chèn lời thoại tiếng Việt vào trang. Bạn có thể đọc trong lúc chương đang được xử lý, sửa những ô thoại cần chỉnh rồi xuất bản dịch.

Windows manga and webtoon reader that translates speech bubbles into Vietnamese on your computer. After model setup, local images can be translated offline with CPU or Vulkan GPU support.

[Ảnh mẫu](#ảnh-mẫu) · [Tính năng](#tính-năng) · [Cài đặt](#chạy-từ-mã-nguồn) · [Báo lỗi](https://github.com/tamc40/TruyenDich/issues)

Nếu Truyện Dịch giúp bạn đọc dễ hơn, hãy bấm **Star** ở đầu trang để ủng hộ dự án.

## Ảnh mẫu

| Ảnh gốc | Bản dịch Truyện Dịch tạo bằng CPU |
| --- | --- |
| <img src="docs/demo-original.jpg" alt="Hai ô thoại tiếng Anh về thư viện và một cuốn sách mới" width="320"> | <img src="docs/demo-vietnamese.jpg" alt="Hai ô thoại đã được thay bằng bản dịch tiếng Việt" width="320"> |

Đây là ảnh kiểm thử do bộ tự kiểm tra tạo. Sau khi cài, bạn có thể tải [ảnh gốc](docs/demo-original.jpg) và mở bằng **Mở truyện** để thử dịch.

## Tính năng

| Bạn muốn | Truyện Dịch hỗ trợ |
| --- | --- |
| **Vừa đọc vừa dịch** | Tải ảnh và dịch song song. Đọc ảnh gốc trong khi chờ, chuyển chương hoặc bấm **Dịch tiếp** khi quay lại. |
| **Đọc ảnh có nhiều ngôn ngữ** | Nhận chữ theo vùng. Hỗ trợ tiếng Anh, Hàn, Nhật, Trung giản thể, Trung phồn thể, Tây Ban Nha, Pháp, Đức, Ý và Bồ Đào Nha. |
| **Giữ tên nhân vật nhất quán** | Lưu tên, cụm từ và ngữ cảnh theo truyện. Bộ dịch GPU có thể dùng các gợi ý này để chọn cách diễn đạt và xưng hô. |
| **Sửa từng ô thoại** | Sửa chữ gốc hoặc bản dịch, khoanh vùng bị sót và đọc lại phần còn thiếu của một trang. Mở **Soát lỗi cả chương** để rà lời thoại. |
| **Giữ nét tranh** | Xử lý vùng chữ rồi chèn bản dịch vào ảnh. So sánh với ảnh gốc trong trình đọc và chọn giữ nguyên từng trang khi cần. |
| **Lưu và xuất bản dịch** | Mở lại chương đã lưu trong Thư viện, tiếp tục từ vị trí đang đọc và xuất ảnh, CBZ hoặc PDF. |

## Dùng như thế nào?

1. Chọn **Mở truyện** để mở ảnh, CBZ, ZIP hoặc PDF. Với thư mục, dùng **⋯ → Mở thư mục ảnh**. Bạn cũng có thể dán link chương từ nguồn tương thích, chẳng hạn MangaDex hoặc WEBTOON, rồi bấm **Dịch**.
2. Chọn **Tự nhận** hoặc chỉ định ngôn ngữ nguồn. Chọn **CPU** để dịch trên máy hoặc **GPU dịch chữ** sau khi cài bộ Vulkan.
3. Mở bản dịch khi trang xử lý xong. Bấm **Sửa** nếu cần chỉnh lời thoại, hoặc dùng **⋯** để xuất cả chương.

Mở link chương cần mạng và phụ thuộc vào quyền truy cập cũng như cách trang cung cấp ảnh. Sau khi tải model lần đầu, ảnh trên máy có thể dịch ngoại tuyến. Chữ nhỏ, chữ cách điệu và các câu thiếu ngữ cảnh có thể cần kiểm tra lại.

## Chạy từ mã nguồn

Bản hiện tại là **1.9.9.7 QA**. Cần Windows x64, Python 3.12 x64 và Microsoft Edge WebView2 Runtime. Chạy các lệnh dưới đây trong PowerShell.

```powershell
git clone https://github.com/tamc40/TruyenDich.git
cd TruyenDich
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "from build import prepare_assets; prepare_assets()"
.\.venv\Scripts\python.exe app.py
```

Lệnh `prepare_assets()` tải mô hình OCR và mô hình dịch CPU. CPU là lựa chọn để thử trước. Dữ liệu đọc và kết quả xử lý được lưu trên máy.

### GPU Vulkan và bộ xử lý ảnh

Để thêm GPU, chạy `.\.venv\Scripts\python.exe setup_gpu.py` rồi mở lại ứng dụng. Lệnh tải mô hình Hy-MT2 khoảng **1,47 GB** cùng runtime llama.cpp. GPU xử lý bước dịch văn bản. CPU vẫn nhận chữ và dựng lại ảnh.

Bạn có thể tải bộ xử lý ảnh bổ sung trong **Cài đặt** hoặc xem cách tạo dữ liệu từ điển bằng `setup_dictionary.py --help`.

## Đóng gói và kiểm tra

```powershell
.\.venv\Scripts\python.exe -m unittest reliability_test
.\.venv\Scripts\python.exe app.py --self-test outputs\smoke
.\.venv\Scripts\python.exe build.py
```

`build.py` tạo thư mục `dist\TruyenDich`. Chạy `TruyenDich.exe` cùng thư mục `_runtime`. Bản đóng gói chỉ kèm bộ GPU khi đã tải đủ runtime và mô hình.

## Có gì mới trong 1.9.9.7 QA?

- Sửa thiếu tài nguyên SSL trong bản EXE khi tải chương qua HTTPS.
- Thêm **⋯ → Kiểm tra kết nối / SSL** để phân biệt lỗi chứng chỉ, mạng và phản hồi của website.
- Nếu tiến trình OCR dừng bất ngờ, ứng dụng thử khởi động lại một lần và xử lý lại trang đang làm.

## Góp ý và báo lỗi

Khi báo lỗi, ghi phiên bản, bước tái hiện và thông báo xuất hiện. Với lỗi nhận chữ hoặc dàn chữ, ảnh mẫu bạn có quyền chia sẻ sẽ giúp kiểm tra nhanh hơn. [Mở GitHub Issues](https://github.com/tamc40/TruyenDich/issues).

## Thành phần bên thứ ba

Thông tin nguồn và giấy phép của các thành phần đi kèm nằm trong [THIRD_PARTY.md](THIRD_PARTY.md) và [assets/THIRD_PARTY.md](assets/THIRD_PARTY.md).
