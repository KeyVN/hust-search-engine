# Kịch bản Demo Trực tiếp & Hướng dẫn Chia sẻ Mạng Nội bộ LAN

> **Môi trường đã kiểm chứng**: **5.087** tài liệu sạch (`APPROVED` & `SYNCED`) trên **56** subdomain, **69** luật đồng nghĩa sạch (`28` thủ công + `41` Gensim), `tokenizerReachable = true`.  
> **Địa chỉ cục bộ**: `http://127.0.0.1:18080/`  
> **Địa chỉ LAN máy chủ (ví dụ Wi-Fi)**: `http://<IP-LAN>:18080/` *(xem Bước 1 Phần 3 để lấy IP hiện tại)*

---

## Phần 1 — Kiểm tra nhanh trước khi trình chiếu (30 giây)

Chạy kiểm tra nhanh trên máy chủ demo để chắc chắn 4 container đều `healthy` và chỉ mục sẵn sàng:

```powershell
docker compose ps
curl.exe -sS http://127.0.0.1:18080/api/health
```

Kết quả kỳ vọng:
```json
{"status":"UP","docCount":5087,"synonymRuleCount":69,"tokenizerReachable":true}
```

---

## Phần 2 — Kịch bản Demo 7 Truy vấn Tiêu biểu trên Web UI

Mở trình duyệt tại `http://127.0.0.1:18080/` (hoặc `http://<IP-LAN>:18080/` từ máy hội đồng/điện thoại cùng Wi-Fi). Bật công tắc **Query Debug** (nếu muốn giải thích trực quan cơ chế bên dưới).

### Demo 1 — Truy vấn nguyên câu tự do có tách từ tiếng Việt (PyVi)
- **Nhập truy vấn**: `học bổng doanh nghiệp cho sinh viên bách khoa`
- **Tùy chọn**: Mặc định (`useSynonyms = true`, `usePrf = false`)
- **Kết quả thực tế đã kiểm chứng**:
  - `2.536` kết quả (`~120 ms` sau làm nóng; độ trễ TB cả benchmark là `16,56 ms`).
  - Top 1: *Sinh viên Bách khoa Hà Nội nhận “cơn mưa” học bổng doanh nghiệp* (`hust.edu.vn`), kèm highlight `<mark>` trên tiêu đề, đoạn dẫn (`introSnippet`) và nội dung (`snippet`).
- **Điểm nhấn thuyết minh**: Mở bảng **Query Debug** để chỉ rõ `segmentedQuery`: `"học_bổng doanh_nghiệp cho sinh_viên bách_khoa"` (PyVi ghép đúng từ ghép tiếng Việt) và `expandedSynonyms`: `["tài_trợ"]`.

### Demo 2 — Truy vấn không dấu tiếng Việt (Định tuyến `*_ascii` đối xứng)
- **Nhập truy vấn**: `hoc bong khuyen khich hoc tap sinh vien`
- **Tùy chọn**: Mặc định
- **Kết quả thực tế đã kiểm chứng**:
  - `2.978` kết quả trong `~43 ms`.
  - Top 1: *SINH VIÊN TRƯỜNG VẬT LIỆU ĐẠT HƠN 2,5 TỶ ĐỒNG HỌC BỔNG KHUYẾN KHÍCH HỌC TẬP HỌC KỲ 2025-2* (`smse.hust.edu.vn`).
- **Điểm nhấn thuyết minh**: Hệ thống phát hiện truy vấn thuần không dấu (`isDiacriticFreeQuery`) và định tuyến đối xứng sang cặp trường `title_ascii` / `intro_ascii` / `content_ascii` với trọng số `3.0 / 1.8 / 1.0`, tránh để PDF scan lỗi không dấu vượt mặt bài viết tiếng Việt chuẩn.

### Demo 3 — Truy vấn viết tắt chuyên ngành + Từ điển đồng nghĩa (`69` luật sạch)
- **Nhập truy vấn**: `tsa bkhn` *(hoặc thử thêm `cntt soict`)*
- **Tùy chọn**: Bật `useSynonyms = true` (sau đó thử tắt để so sánh số lượng & thứ hạng)
- **Kết quả thực tế đã kiểm chứng**:
  - `tsa bkhn`: `240` kết quả trong `~10 ms`; Top 1: *Hiểu thế nào về phương pháp chấm điểm tsa của Đại học Bách Khoa Hà NỘi* (`fed.hust.edu.vn`); `expandedSynonyms`: `["đánh_giá", "tư_duy", "hust", "đhbkhn", "đhbk", "đại_học", "bách_khoa", "hà_nội"]`.
  - `cntt soict`: `616` kết quả trong `~12 ms`; Top 1: *Seminar khoa học về Tương tác với AI của Giáo sư Đại học Trento, Ý tại Trường CNTT&TT - SoICT* (`soict.hust.edu.vn`); `expandedSynonyms`: `["công_nghệ", "thông_tin", "truyền_thông"]`.
- **Điểm nhấn thuyết minh**: `SynonymGraphFilter` nạp **69** luật đồng nghĩa sạch (`28` luật học thuật HUST + `41` luật Gensim Word2Vec đã lọc nhiễu trên `250.069` câu tách từ), gắn theo từng từ gốc (`^0.38`) tại thời điểm truy vấn và hỗ trợ nạp nóng qua `POST /internal/synonyms/reload`.

### Demo 4 — Mở rộng truy vấn 2 bước PRF kiểu RM3 (`useSynonyms = true`, `usePrf = true`)
- **Nhập truy vấn**: `tuyển sinh đại học`
- **Tùy chọn**: Bật cả **`useSynonyms = true`** và **`usePrf = true`** + bật **Query Debug**
- **Kết quả thực tế đã kiểm chứng**:
  - `641` kết quả trong `~34 ms`.
  - Top 1: *Quy chế tuyển sinh đại học năm 2026* (`ts.hust.edu.vn`).
  - Trong **Query Debug**:
    - `expandedSynonyms`: `["xét", "tuyển"]`
    - `prfTerms` (rút trích từ `TermVectors` của Top-5 tài liệu vòng 1 theo `1 + log(tf)`): `["phương_thức", "thí_sinh", "xttn", "quy_định", "chứng_chỉ"]`.
- **Điểm nhấn thuyết minh**: Dẫn chứng bảng **TREC Blind Pooling** trong `evaluation/REPORT_LIVE.md` (`603` cặp, độ phủ **100%**): **`+synonym`** dẫn đầu `P@5 = 0.8160` và `NDCG@10 = 0.6881` (**+4,3%**, riêng nhóm viết tắt **+26,3%**) ở `16,56 ms`; **`+synonym+prf`** dẫn đầu `MRR = 0.8780` và tăng nhóm không dấu lên `0.8093 / 0.9167` (**+4,9%**).

### Demo 5 — Gợi ý từ khóa thời gian thực (`/api/suggest`)
- **Thao tác trên UI**: Gõ chậm chuỗi `hoc bong` (chưa nhấn Enter) vào ô tìm kiếm.
- **Kết quả thực tế đã kiểm chứng**:
  - Dropdown gợi ý hiện sau `~12 ms`:
    1. `HỌC BỔNG TÀI TRỢ TỪ DOANH NGHIỆP TECHNOKOM`
    2. `Học bổng học phí Samsung môn học Thuật toán ứng dụng (IT3170/IT3170E) kỳ 2024.1 - SoICT`
    3. `Học bổng trao đổi học kì 2025.1 (đợt 1) - Hợp tác đối ngoại - Đại học Bách Khoa Hà Nội`
    4. `Học bổng`
    5. `Học bổng | Khoa Vật lý kỹ thuật - Đại học Bách khoa Hà Nội`
- **Điểm nhấn thuyết minh**: Hỗ trợ gợi ý cả khi gõ không dấu, chọn bằng phím mũi tên hoặc click trực tiếp để tìm kiếm.

### Demo 6 — Lọc định dạng PDF (Apache Tika) & Tìm cụm từ chính xác trong ngoặc kép (`"..."`)
- **Thao tác A — Lọc tệp PDF**: Nhập `học bổng` rồi chọn bộ lọc **Loại tài liệu = `pdf`**.
  - **Kết quả thực tế đã kiểm chứng**: `77` tài liệu PDF khớp truy vấn trong `~3 ms`; Top 1: *HUST - QUY TRÌNH SINH VIÊN ĐĂNG KÝ HỌC BỔNG.docx* (`smse.hust.edu.vn`, định dạng `PDF`). *(Tổng kho có **426** tệp PDF — gồm **18** PDF scan gắn cờ `isScanned = true` — và **31** tệp Office/TXT = **457** tệp đính kèm trích xuất qua Apache Tika 3.4.)*
- **Thao tác B — Cụm từ chính xác**: Nhập `"học bổng trần đại nghĩa"` (`useSynonyms = false`).
  - **Kết quả thực tế đã kiểm chứng**: `32` kết quả khớp chính xác cụm trong `~38 ms`; Top 1: *Chương trình Học bổng Trần Đại Nghĩa — HUST Giving* (`giving.hust.edu.vn`).

### Demo 7 — Chứng minh Cổng kiểm duyệt nội dung (Content Moderation Gate)
- **Nhập truy vấn**: `kubet` hoặc `mostbet`
- **Kết quả thực tế đã kiểm chứng**: **`0` kết quả** (`totalHits = 0`, `2–3 ms`).
- **Điểm nhấn thuyết minh**: Lớp kiểm duyệt 2 tầng (chặn URL/anchor sớm + chấm điểm trọng số 4 nhóm luật có giảm điểm ngữ cảnh học thuật) đã chặn sạch **181** tài liệu xấu (**180** `REJECTED` + **1** `QUARANTINED`), **439** mục frontier `moderation_blocked` và **4.993** liên kết xấu 2 chiều (**0** dương tính giả, **0** bài xấu mới lọt sau 2 giờ crawl thêm).

---

## Phần 3 — Hướng dẫn Mở Windows Firewall & Chia sẻ Mạng Nội bộ LAN

Cấu hình `docker-compose.yml` đã gắn `search-service` lên `0.0.0.0:18080` trong khi khóa chặt `crawler-nlp` (`127.0.0.1:8000`), `postgres` (`127.0.0.1:5432`) và `tika` (`127.0.0.1:9998`) chỉ cho phép truy cập nội bộ trên máy chủ.

### Bước 1 — Xác định IP LAN của máy chủ demo
```powershell
Get-NetIPAddress -AddressFamily IPv4 |
  Where-Object { $_.InterfaceAlias -notmatch 'Loopback|vEthernet' -and $_.IPAddress -notlike '169.254.*' } |
  Select-Object InterfaceAlias, IPAddress
```
*(URL chia sẻ cho máy cùng mạng sẽ có dạng **`http://<IP-LAN>:18080/`**.)*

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
2. Mở trình duyệt và truy cập: `http://<IP-LAN>:18080/`.
3. Kiểm tra nhanh bằng `curl`:
   ```powershell
   curl.exe -sS http://<IP-LAN>:18080/api/health
   ```

### Bước 4 — Đóng cổng sau khi kết thúc buổi bảo vệ (tùy chọn)
```powershell
Remove-NetFirewallRule -DisplayName "HUST Search Engine LAN (TCP 18080)"
```
