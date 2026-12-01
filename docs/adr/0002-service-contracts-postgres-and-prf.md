---
status: accepted
---

# Hợp đồng đồng bộ REST theo lô, trạng thái PostgreSQL và thiết kế Synonym/PRF

Để tách bạch hoàn toàn ranh giới giữa `crawler-nlp` (Python) và `search-service` (Java 21 / Lucene 10.1.0) mà không cần thêm message broker (như Kafka/RabbitMQ), toàn bộ đồng bộ dữ liệu đi qua 3 điểm nối REST nội bộ được bảo vệ bằng `X-Internal-Api-Key`, kết hợp bảng trạng thái `crawled_documents.sync_status` trong PostgreSQL đóng vai trò hàng đợi bền vững (outbox). Song song đó, `search-service` bật `TermVectors` trên trường `content` để chạy PRF 2 bước tại thời điểm truy vấn và tách riêng mệnh đề mở rộng đồng nghĩa (`SHOULD^0.5`) với file `synonyms.txt` nạp nóng nguyên tử qua Docker volume chung.

## Các phương án đã cân nhắc

- **Dùng Kafka/RabbitMQ để đồng bộ crawler → Lucene**: Tăng độ chịu tải ở quy mô lớn, nhưng làm nặng thêm hạ tầng local Docker Compose không cần thiết cho mục tiêu đồ án/nghiên cứu.
- **Đọc trực tiếp PostgreSQL từ Java `search-service`**: Tạo liên kết chặt vào schema nội bộ của Python crawler, khó kiểm thử độc lập từng service.
- **Chạy PRF bằng cách phân tích lại `content_raw` tại runtime thay vì lưu `TermVectors`**: Giảm dung lượng chỉ mục Lucene, nhưng làm chậm Pass 2 vì phải gọi lại bộ tách từ hoặc phân tích lại toàn văn Top-`K` tài liệu mỗi lần truy vấn.

## Hệ quả

- `POST /internal/documents/batch` giới hạn 100 tài liệu/lô, idempotent theo `doc_id` (SHA-256 của `Canonical URL`) và trả về danh sách lỗi từng phần (`failed[]`) để `crawler-nlp` chỉ đánh dấu `SYNCED` cho bản ghi thành công và tự thử lại các bản ghi `FAILED` ở chu kỳ sau.
- `POST /internal/synonyms/reload` buộc phải chạy bước kiểm tra cú pháp tường minh (chặn vế trái/phải rỗng ở quy tắc `=>` như `=> foo_bar` và token rỗng quanh `,`, vì `SolrSynonymParser` mặc định chấp nhận vế trái rỗng) kết hợp `SolrSynonymParser.parse()` trong bộ nhớ trước khi hoán đổi nguyên tử (atomic swap), bảo đảm dịch vụ tìm kiếm không bao giờ gián đoạn khi người dùng sửa tay file đồng nghĩa bị lỗi. Tại query-time, luồng `TokenStream` qua `SynonymGraphFilter` tách riêng mệnh đề gốc (`^1.0`) và từ đồng nghĩa (`TypeAttribute = SynonymGraphFilter.TYPE_SYNONYM`, `SHOULD^0.5`).
- Việc bật `storeTermVectors = true` trên `content` làm tăng kích thước chỉ mục Lucene khoảng 15–25%, đổi lại PRF 2 bước (`K=5`, `M=5`, `beta=0.35`, đọc qua `reader.termVectors().get(docId, "content")`, lọc `df/N > 0.5` và loại trừ **cả `queryTokens` gốc lẫn `expandedSynonyms`** để tránh cộng dồn trọng số đồng nghĩa khi bật `+Synonym+PRF`) chạy hoàn toàn trong bộ nhớ Java với độ trễ thấp và ổn định.
