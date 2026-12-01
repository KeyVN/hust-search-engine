---
status: accepted
---

# Kiến trúc lai 3 dịch vụ với Apache Lucene 10.1.0 và Python PyVi

Để đáp ứng yêu cầu dùng trực tiếp Apache Lucene 10.1.0 (yêu cầu Java 21+) đồng thời tận dụng hệ sinh thái thu thập dữ liệu và xử lý ngôn ngữ tiếng Việt mạnh mẽ của Python, hệ thống được tách thành 3 dịch vụ chạy trong Docker kết hợp PostgreSQL: `crawler-nlp` (Python: Scrapy + Playwright chọn lọc + PyVi + Gensim + FastAPI `/tokenize`), `tika` (Apache Tika Server chính thức), và `search-service` (Java 21 + Maven + Spring Boot + Lucene 10.1.0 + Web UI tĩnh). Dữ liệu được đẩy theo lô từ `crawler-nlp` sang `search-service` qua REST API nội bộ, còn bước tách từ câu truy vấn gọi tới `POST /tokenize` (có bộ nhớ đệm LRU) để bảo đảm token lúc lập chỉ mục và lúc tìm kiếm khớp nhau hoàn toàn.

## Các phương án đã cân nhắc

- **Thuần Java (Lucene + crawler Java + nhúng Tika/VnCoreNLP)**: Tránh được lời gọi HTTP giữa các dịch vụ lúc truy vấn, nhưng mất đi sức mạnh xử lý trang tĩnh/SPA linh hoạt của Scrapy + Playwright và bộ công cụ Gensim Word2Vec/FastText để tổng hợp từ điển đồng nghĩa từ corpus.
- **Dùng Elasticsearch / OpenSearch thay cho Lucene 10.1.0 nhúng trực tiếp**: Dễ mở rộng cụm và có sẵn REST API, nhưng che mất tầng lõi Lucene 10.1.0 cần thiết để tùy biến `SynonymGraphFilter` bật/tắt theo truy vấn và triển khai PRF 2 bước dựa trên `TermVectors`.
- **Mở rộng đồng nghĩa tại thời điểm lập chỉ mục (index-time)**: Tìm kiếm nhanh hơn một chút, nhưng buộc phải lập lại chỉ mục toàn bộ kho dữ liệu mỗi khi cập nhật `synonyms.txt` và không thể bật/tắt linh hoạt trên UI hoặc Bộ chuẩn đánh giá.

## Hệ quả

- `search-service` phụ thuộc vào endpoint `/tokenize` của `crawler-nlp` khi xử lý truy vấn; cần có LRU cache trong bộ nhớ và cơ chế fallback về tách theo khoảng trắng để giữ độ trễ thấp và ổn định. Pipeline tách từ cố định thứ tự **`NFC -> lowercase -> ViTokenizer.tokenize()`** (kèm ánh xạ `đ/Đ -> d/D` khi tạo bản không dấu) để đồng nhất biên từ giữa văn bản viết hoa và truy vấn chữ thường.
- Vì **Văn bản đã tách từ** nối từ ghép bằng dấu gạch dưới (`sinh_viên`), `search-service` phải dùng `VietnameseSegmentedAnalyzer` với custom `CharTokenizer` (`Character.isLetterOrDigit(c) || c == '_'`) + `LowerCaseFilter` + `StopFilter` (không override `Analyzer.normalize(String, String)` vì là `final` ở Lucene 10; chuẩn hóa NFC trước khi tạo `Reader`), đọc dữ liệu bằng API Lucene 10 (`reader.termVectors().get(...)`, `reader.storedFields().document(...)`) và lưu thêm các trường gốc (`title_raw`, `content_raw`) để hiển thị snippet và highlight tự nhiên cho người dùng.
- `crawler-nlp` dùng Scrapy `2.20+` (`async def start(self)`) kết hợp `scrapy-playwright` chọn lọc cho trang SPA (`sv-ctt.hust.edu.vn` hoặc fallback khi HTML tĩnh có `< 200` ký tự văn bản), và gọi Apache Tika Server (`3.4.0`) qua `PUT /rmeta/text` (`Accept: application/json`) để lấy đồng thời văn bản lẫn metadata (`xmpTPg:NPages`, `dc:title`, `dcterms:created`) trong một request.
- Kết hợp `SynonymGraphFilter` tại query-time với endpoint `POST /internal/synonyms/reload` cho phép nạp nóng từ điển mới và so sánh trực tiếp Baseline vs. +Synonym vs. +PRF mà không cần re-index.
