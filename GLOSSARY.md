# HUST Search Engine

Công cụ tìm kiếm chuyên biệt cho các trang web và tài liệu công khai trên `hust.edu.vn` cùng toàn bộ tên miền con (`*.hust.edu.vn`), hỗ trợ tách từ tiếng Việt, từ điển đồng nghĩa sinh từ dữ liệu thu thập và phản hồi giả lập (PRF).

## Ngôn ngữ miền

### Thu thập & Lập chỉ mục

**Tài liệu thu thập (Crawled Document)**:
Một trang web công khai hoặc tệp tài liệu văn bản đính kèm (HTML, PDF, DOCX, DOC, XLSX, PPTX, TXT) được thu thập từ `hust.edu.vn` hoặc bất kỳ tên miền con nào của nó.
_Tránh dùng_: Trang, bản ghi thô, item

**URL chuẩn hóa (Canonical URL)**:
Địa chỉ duy nhất định danh một Tài liệu thu thập sau khi loại bỏ fragment (`#`), tham số theo dõi dư thừa và các biến thể dấu `/` cuối URL.
_Tránh dùng_: URL thô, liên kết gốc

**Tài liệu ảnh scan (Scanned Document)**:
Một Tài liệu thu thập có lượng văn bản trích xuất được thấp hơn ngưỡng tối thiểu và chỉ được lập chỉ mục dựa trên tên tệp, tiêu đề và văn bản neo (anchor text) trỏ tới nó.
_Tránh dùng_: PDF ảnh, tệp lỗi, tệp chờ OCR

**Chu kỳ thu thập (Crawl Cycle)**:
Một lượt chạy định kỳ tăng trưởng nhằm phát hiện URL mới, kiểm tra nội dung thay đổi hoặc bị gỡ bỏ (404/410), và chỉ đồng bộ phần chênh lệch sang chỉ mục tìm kiếm.
_Tránh dùng_: Quét lại toàn bộ, tác vụ đồng bộ

**Cổng kiểm duyệt nội dung (Content Moderation Gate)**:
Cơ chế sàng lọc 2 tầng (chặn sớm theo URL/anchor và chấm điểm trọng số nội dung có giảm điểm ngữ cảnh học thuật) phân loại Tài liệu thu thập thành `APPROVED`, `QUARANTINED`, hoặc `REJECTED` để ngăn SEO spam và trang lỗi lọt vào chỉ mục tìm kiếm lẫn đồ thị liên kết.
_Tránh dùng_: Bộ lọc từ cấm, xóa thủ công

### Xử lý ngôn ngữ tiếng Việt

**Văn bản đã tách từ (Segmented Text)**:
Văn bản tiếng Việt đã chuẩn hóa trong đó các từ ghép nhiều âm tiết được nối thành một đơn vị từ vựng duy nhất, bảo đảm biên từ giống hệt nhau giữa lúc lập chỉ mục và lúc truy vấn.
_Tránh dùng_: Văn bản sạch, chuỗi tiền xử lý

**Văn bản không dấu (Diacritic-Free Text)**:
Bản biểu diễn song song của tiêu đề và nội dung tài liệu đã lược bỏ dấu thanh và dấu mũ tiếng Việt để hỗ trợ các câu truy vấn không dấu với độ ưu tiên thấp hơn.
_Tránh dùng_: Bản ASCII, văn bản trơn

**Từ điển đồng nghĩa (Synonym Dictionary)**:
Tập ánh xạ các cụm từ tương đương và từ viết tắt đặc thù của HUST được khai phá từ chính kho dữ liệu thu thập và đã qua bước rà soát trước khi kích hoạt.
_Tránh dùng_: Kho từ vựng, danh sách alias

### Truy hồi & Đánh giá

**Mở rộng đồng nghĩa (Synonym Expansion)**:
Cơ chế làm giàu truy vấn tại thời điểm tìm kiếm bằng cách bổ sung các từ tương đương có trọng số thấp hơn từ Từ điển đồng nghĩa mà không cần lập lại chỉ mục.
_Tránh dùng_: Viết lại truy vấn, chỉ mục alias

**Phản hồi giả lập (Pseudo-Relevance Feedback — PRF)**:
Kỹ thuật truy hồi 2 bước giả định các tài liệu đứng đầu ở bước 1 là liên quan, trích xuất các thuật ngữ đặc trưng nhất từ chúng và bổ sung với trọng số suy giảm vào truy vấn bước 2.
_Tránh dùng_: Tự động tăng điểm, vòng lặp phản hồi

**Bộ chuẩn đánh giá (Relevance Benchmark)**:
Tập câu truy vấn mẫu đặc trưng về HUST kèm nhãn mức độ liên quan của tài liệu, dùng để đo lường chất lượng tìm kiếm (`P@K`, `Recall@K`, `MRR`, `NDCG`).
_Tránh dùng_: Bộ test, tập dữ liệu thử nghiệm
