# Truyện Dịch

Ứng dụng Windows đọc truyện tranh và dịch lời thoại trong ảnh sang tiếng Việt. Bản mã nguồn hiện tại là **1.9.9.7 QA**.

- Vừa tải ảnh vừa dịch, có thể chuyển chương và tiếp tục từ phần đã xử lý.
- Nhận chữ theo từng vùng, gồm tiếng Anh, Trung giản/phồn thể, Nhật, Hàn, Tây Ban Nha, Pháp, Đức, Ý và Bồ Đào Nha.
- Dịch trên máy bằng CPU hoặc dùng Hy-MT2 qua Vulkan trên GPU. Có bộ từ và cách xưng hô theo truyện.
- Sửa lời thoại trên ảnh, giữ trang gốc theo lựa chọn và xuất ảnh, CBZ hoặc PDF.

Bản 1.9.9.7 sửa lỗi đóng gói SSL, thêm **⋯ → Kiểm tra kết nối / SSL** và cho phép thử lại một lần nếu tiến trình OCR dừng bất ngờ.

## Chạy từ mã nguồn

Cần Windows x64, Python 3.12 x64 và Microsoft Edge WebView2 Runtime. Mở PowerShell trong thư mục chứa `app.py`:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "from build import prepare_assets; prepare_assets()"
.\.venv\Scripts\python.exe app.py
```

Lượt chuẩn bị tải mô hình OCR và dịch CPU. Trong ứng dụng, dùng **Mở truyện** để chọn ảnh, thư mục ảnh, CBZ, ZIP hoặc PDF. Với trang web có bộ đọc tương thích, dán link chương rồi bấm **Dịch**.

Để thêm bộ dịch GPU Vulkan, chạy `.\.venv\Scripts\python.exe setup_gpu.py` rồi khởi động lại. Tùy chọn này tải mô hình Hy-MT2 khoảng 1,47 GB và runtime llama.cpp. Có thể thêm các bộ xử lý ảnh trong **Cài đặt** hoặc tự tạo dữ liệu từ điển với `setup_dictionary.py --help`.

## Đóng gói và kiểm tra

```powershell
.\.venv\Scripts\python.exe -m unittest reliability_test
.\.venv\Scripts\python.exe app.py --self-test outputs\smoke
.\.venv\Scripts\python.exe build.py
```

`build.py` tạo thư mục `dist\TruyenDich`. Chạy `TruyenDich.exe` cùng thư mục `_runtime`. Bản đóng gói chỉ kèm bộ GPU khi đã tải đủ runtime và mô hình.

Thông tin nguồn và giấy phép của các thành phần đi kèm nằm trong [THIRD_PARTY.md](THIRD_PARTY.md) và [assets/THIRD_PARTY.md](assets/THIRD_PARTY.md).
