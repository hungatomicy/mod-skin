# Hướng dẫn build & cài app `.ipa` iOS riêng (`ModSkinPorter.ipa`)

Thư mục này là **dự án iOS Native hoàn chỉnh** (SwiftUI + `WKWebView` + Python 3.12 nhúng sẵn + `libzstd.dylib` biên dịch arm64 + từ điển `bytesDict_0b4355e7.dict` + nút chia sẻ thẳng sang **app 3105 của Yangjiiii**).

Vì máy Windows không chạy được Xcode, bạn build ra file `.ipa` **hoàn toàn miễn phí trong 3 phút bằng GitHub Actions (máy Mac ảo của GitHub)**:

## Bước 1: Tạo file `ModSkinPorter.ipa` trên GitHub (miễn phí 100%)
1. Tạo 1 kho (Repository) mới trên [github.com](https://github.com) (để **Private** hay Public đều được).
2. Upload toàn bộ nội dung thư mục `d:\mod\ModSkinPorter_iOS_App\` lên repo đó (giữ nguyên thư mục `.github/workflows/build-ipa.yml`).
3. Trên GitHub, bấm tab **Actions** → chọn **Build iOS IPA (ModSkinPorter)** → bấm **Run workflow**.
4. Chờ ~3 phút build xong (tự tải Python 3.12 iOS arm64 + tự biên dịch `libzstd.dylib` arm64 + đóng gói `ModSkinPorter.ipa`), kéo xuống mục **Artifacts** và tải **`ModSkinPorter-iOS-IPA`** về giải nén lấy file **`ModSkinPorter.ipa`**.

## Bước 2: Cài `ModSkinPorter.ipa` lên iPhone
- Cài trực tiếp bằng **TrollStore** (vĩnh viễn, không hết hạn) hoặc ký cài bằng **ESign / KSign / Sideloadly / AltStore** (giống hệt cách cài app 3105 của Yangjiiii).

## Bước 3: Chép `res goc` & Mod All Skin ngay trong app
1. Mở app **Tệp (Files)** trên iPhone → **Trên iPhone của tôi → ModSkinPorter** (thư mục tự hiện sẵn vì app đã bật `UIFileSharingEnabled`).
2. Chép thư mục `res goc` (`Resources/1.64.1/...`) vào bên trong `ModSkinPorter/res goc/`.
3. Mở app **ModSkinPorter** trên màn hình chính iPhone → vào **Tab 3 → ★ All Skin tự chọn trực tiếp từ `res goc`** → chọn skin hoặc bấm **⚡ Ghép All Skin** → bấm **Xuất Dự án**.
4. Xuất xong bấm **`⬇ Tải / Gửi Resources.zip sang app 3105`** → bảng Chia sẻ gốc của iOS tự hiện ra → chọn **app 3105 của Yangjiiii** để nạp vào Liên Quân trong 1 chạm!
