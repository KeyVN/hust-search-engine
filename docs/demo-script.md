# Kịch bản Demo Trực tiếp & Hướng dẫn Chia sẻ Mạng Nội bộ LAN

> **Môi trường đã kiểm chứng**: `4,113` tài liệu sạch trên `62` subdomain, `328` luật đồng nghĩa, `tokenizerReachable = true`.  
> **Địa chỉ cục bộ**: `http://127.0.0.1:18080/`  
> **Địa chỉ LAN máy chủ hiện tại (Wi-Fi)**: `http://192.168.88.155:18080/`

---

## Phần 1 — Kiểm tra nhanh trước khi trình chiếu (30 giây)

Chạy kiểm tra nhanh trên máy chủ demo để chắc chắn 4 container đều `healthy` và chỉ mục sẵn sàng:

```powershell
docker compose ps
curl.exe -sS http://127.0.0.1:18080/api/health
```

Kết quả kỳ vọng:
```json
{"status":"UP","docCount":4113,"synonymRuleCount":328,"tokenizerReachable":true}
```

---

## Phần 2 — Kịch bản Demo 6 Truy vấn Tiêu biểu trên Web UI

Mở trình duyệt tại `http://127.0.0.1:18080/` (hoặc `http://<IP-LAN>:18080/` từ máy hội đồng/điện thoại cùng Wi-Fi). Bật công tắc **Query Debug** (nếu muốn giải thích trực quan cơ chế bên dưới).

### Demo 1 — Truy vấn nguyên câu tự do có tách từ tiếng Việt (PyVi)
- **Nhập truy vấn**: `học bổng doanh nghiệp cho sinh viên bách khoa`
- **Tùy chọn**: Mặc định (`useSynonyms = true`, `usePrf = false`)
- **Kết quả thực tế đã kiểm chứng**:
  - `3,056` kết quả trong `~22 ms`.
  - Top 1: *Chương Trình Học Bổng ABB (JDF and AVS)* (`sme.hust.edu.vn`), kèm highlight `<mark>` trên tiêu đề, đoạn dẫn (`introSnippet`) và nội dung (`snippet`).
- **Điểm nhấn thuyết minh**: Mở bảng **Query Debug** để chỉ rõ `segmentedQuery`: `"học_bổng doanh_nghiệp cho sinh_viên bách_khoa"` (PyVi ghép đúng từ ghép tiếng Việt) và `expandedSynonyms` tự động bổ sung `tài_trợ`, `kkht`, `đhbk`, `học_viên`.

### Demo 2 — Truy vấn không dấu tiếng Việt (Dual-Field ASCII)
- **Nhập truy vấn**: `tuyen sinh dai hoc bach khoa`
- **Tùy chọn**: Mặc định
- **Kết quả thực tế đã kiểm chứng**:
  - `3,285` kết quả trong `~5 ms`.
  - Tìm khớp cả trang HTML lẫn tệp PDF tuyển sinh/tuyển dụng trên các subdomain (`fami.hust.edu.vn`, `ts.hust.edu.vn`, `hust.edu.vn`).
- **Điểm nhấn thuyết minh**: Hệ thống lập chỉ mục song song cặp trường có dấu (`title`, `intro`, `content`) và không dấu (`title_ascii`, `intro_ascii`, `content_ascii`), nên người dùng gõ không dấu vẫn nhận kết quả đầy đủ và highlight chuẩn tiếng Việt có dấu.

### Demo 3 — Truy vấn viết tắt chuyên ngành + Từ điển đồng nghĩa (Synonym)
- **Nhập truy vấn**: `CNTT trí tuệ nhân tạo` (hoặc thử thêm `học bổng doanh nghiệp` để so sánh bật/tắt `useSynonyms`)
- **Tùy chọn**: Bật `useSynonyms = true` (sau đó thử tắt để so sánh số lượng & thứ hạng)
- **Kết quả thực tế đã kiểm chứng**:
  - `359` kết quả trong `~10 ms`; Top 1: *» Công nghệ trí tuệ nhân tạo* (`fami.hust.edu.vn`), kết hợp các bài về AI/KHDL trên `soict.hust.edu.vn` và `hust.edu.vn`.
- **Điểm nhấn thuyết minh**: `SynonymGraphFilter` nạp `328` luật (`28` luật học thuật HUST + `300` luật khai phá từ Gensim Word2Vec) trực tiếp tại thời điểm truy vấn, hỗ trợ nạp nóng qua `POST /internal/synonyms/reload` không cần lập chỉ mục lại.

### Demo 4 — Mở rộng truy vấn 2 bước (Pseudo-Relevance Feedback — PRF)
- **Nhập truy vấn**: `đánh giá tư duy TSA`
- **Tùy chọn**: Bật cả **`useSynonyms = true`** và **`usePrf = true`** + bật **Query Debug**
- **Kết quả thực tế đã kiểm chứng**:
  - `2,373` kết quả trong `~37 ms`.
  - Top 1: *Gần 3000 giáo viên Hải Dương tham gia tập huấn trực tuyến về Kỳ thi Đánh giá tư duy* (`ts.hust.edu.vn`).
  - Trong **Query Debug**:
    - `expandedSynonyms`: `["sát_hạch", "tsa2024", "kết_quả_thực_hiện"]`
    - `prfTerms` (rút trích từ TermVectors của Top-5 tài liệu vòng 1): `["lê_giang", "điểm", "hải_dương", "kỳ", "đợt"]`.
- **Điểm nhấn thuyết minh**: Dẫn chứng ngay bảng IR trong `evaluation/REPORT.md`: chế độ `+prf` tăng `P@5` thêm **+66.7%** và `NDCG@10` thêm **+20.5%** với độ trễ trung bình chỉ `26.36 ms`.

### Demo 5 — Gợi ý từ khóa thời gian thực (`/api/suggest`)
- **Thao tác trên UI**: Gõ chậm chuỗi `hoc bong` (chưa nhấn Enter) vào ô tìm kiếm.
- **Kết quả thực tế đã kiểm chứng**:
  - Dropdown gợi ý hiện ngay sau `~27 ms`:
    1. `HỌC BỔNG TÀI TRỢ TỪ DOANH NGHIỆP TECHNOKOM`
    2. `Học bổng`
    3. `HỌC BỔNG/ SCHOLARSHIPS`
    4. `HỌC BỔNG NGHIÊN CỨU TẠI HÀN QUỐC`
    5. `Học bổng CPA Australia - Trường Kinh tế`
- **Điểm nhấn thuyết minh**: Hỗ trợ gợi ý cả khi gõ không dấu, chọn bằng phím mũi tên hoặc click trực tiếp để tìm kiếm.

### Demo 6 — Lọc định dạng tệp PDF (trích xuất qua Apache Tika) & Subdomain
- **Nhập truy vấn**: `quy chế đào tạo`
- **Thao tác lọc**: Chọn bộ lọc **Loại tài liệu = `pdf`** (và có thể kết hợp lọc **Subdomain = `hust.edu.vn`** hoặc `library.hust.edu.vn`).
- **Kết quả thực tế đã kiểm chứng**:
  - `55` tài liệu PDF khớp truy vấn trong `~20 ms`.
  - Top 1: *QUYẾT ĐỊNH: Ban hành danh mục các ngành đào tạo thuộc nhóm ngành khoa...* (`hust.edu.vn`, định dạng `PDF`).
- **Điểm nhấn thuyết minh**: Toàn bộ `336` tệp PDF và `26` tệp Office (`docx`, `doc`, `xlsx`, `pptx`, `txt`) được Apache Tika 3.4 trích xuất toàn văn; các PDF dạng ảnh scan (`18` tệp) được gắn cờ `isScanned = true` để minh bạch với người dùng.

---

## Phần 3 — Hướng dẫn Mở Windows Firewall & Chia sẻ Mạng Nội bộ LAN

Cấu hình `docker-compose.yml` đã gắn `search-service` lên `0.0.0.0:18080` trong khi khóa chặt `crawler-nlp` (`127.0.0.1:8000`), `postgres` (`127.0.0.1:5432`) và `tika` (`127.0.0.1:9998`) chỉ cho phép truy cập nội bộ trên máy chủ.

### Bước 1 — Xác định IP LAN của máy chủ demo
```powershell
Get-NetIPAddress -AddressFamily IPv4 |
  Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet' -and $_.IPAddress -notlike '169.254.*' } |
  Select-Object InterfaceAlias, IPAddress
```
*(Trên mạng hiện tại: `Wi-Fi` = `192.168.88.155` → URL chia sẻ là **`http://192.168.88.155:18080/`**.)*

### Bước 2 — Mở cổng TCP `18080` trên Windows Firewall (chạy PowerShell với quyền Administrator)
```powershell
New-NetFirewallRule `
  -DisplayName "HUST Search Engine LAN (TCP 18080)" `
  -Direction Inbound `
  -Protocol TCP `
  -LocalPort 18080 `
  -Action Allow `
  -Profile Private,Domain
```

### Bước 3 — Kiểm tra từ máy khác trong cùng mạng Wi-Fi/LAN
1. Đảm bảo máy khách (laptop giảng viên/điện thoại) kết nối cùng mạng Wi-Fi/LAN với máy chủ.
2. Mở trình duyệt và truy cập: `http://<IP-LAN>:18080/` (ví dụ `http://192.168.88.155:18080/`).
3. Kiểm tra nhanh bằng `curl`:
   ```powershell
   curl.exe -sS http://192.168.88.155:18080/api/health
   ```

### Bước 4 — Đóng cổng sau khi kết thúc buổi bảo vệ (tùy chọn)
```powershell
Remove-NetFirewallRule -DisplayName "HUST Search Engine LAN (TCP 18080)"
```
