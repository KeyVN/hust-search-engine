# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR)

## Tổng hợp 4 cấu hình

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0240 | 0.0360 | 0.0280 | 0.0736 | 0.0376 | 17.16 | 25 |
| `+synonym` | 0.0240 | 0.0320 | 0.0235 | 0.0666 | 0.0308 | 13.00 | 25 |
| `+prf` | 0.0400 | 0.0400 | 0.0308 | 0.0966 | 0.0453 | 26.36 | 25 |
| `+synonym+prf` | 0.0320 | 0.0320 | 0.0251 | 0.0868 | 0.0392 | 28.96 | 25 |

## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | abbreviation | accented | specialized | unaccented |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 0.0431 / 0.0608 | 0.0182 / 0.0281 | 0.1069 / 0.2500 | 0.0000 / 0.0000 |
| `+synonym` | 0.0134 / 0.0238 | 0.0208 / 0.0403 | 0.1048 / 0.2400 | 0.0000 / 0.0000 |
| `+prf` | 0.0485 / 0.0796 | 0.0302 / 0.0545 | 0.1199 / 0.3000 | 0.0000 / 0.0000 |
| `+synonym+prf` | 0.0369 / 0.0655 | 0.0198 / 0.0347 | 0.1199 / 0.3000 | 0.0000 / 0.0000 |

## Độ phủ URL qrels trên tập crawl thực tế

- **Tập chỉ mục Lucene 10 hiện tại**: `4,113` tài liệu sạch đã đồng bộ (`62` subdomain thuộc `*.hust.edu.vn`), `328` luật đồng nghĩa (`28` curated + `300` mined từ Gensim Word2Vec).
- **Độ phủ qrels (`evaluation/qrels.json`)**:
  - Tổng URL duy nhất trong qrels: `228` URL — đã nạp vào `crawl_frontier` với `priority = 900` (`222` `DONE`, `5` `SKIPPED`, `1` `FAILED`, `0` `PENDING`).
  - Số URL qrels hiện diện trong `crawled_documents` (`SYNCED`): **`66 / 228` (`28.9%`)**.
  - Số URL có nhãn liên quan (`grade >= 1`) hiện diện trong tập chỉ mục: **`60 / 213` (`28.2%`)**.
  - Số truy vấn có `0` URL qrels liên quan trong tập crawl thật: **`2 / 25`** (`Q13`, `Q23`).
- **Giải thích khoa học về giá trị tuyệt đối và xu hướng tương đối**:
  1. Bộ `evaluation/qrels.json` được gắn nhãn từ tập dữ liệu snapshot lịch sử; khi crawler tải mới 100% từ web thật `*.hust.edu.vn`, nhiều đường dẫn tin tức cũ đã trả về HTTP 404/soft-404, chuyển hướng canonical hoặc bị bộ lọc chất lượng (`SKIPPED`) loại bỏ. Đồng thời, tập crawl mới chứa hàng nghìn trang mới phù hợp nhưng chưa được gắn nhãn trong qrels (bị tính bằng `0` theo chuẩn đánh giá TREC nghiêm ngặt).
  2. Dù độ phủ qrels là `28.2%`, **xu hướng tương đối giữa 4 cấu hình rất rõ ràng**:
     - **`+prf` đạt kết quả tốt nhất trên toàn bộ 5 chỉ số**: `P@5` tăng từ `0.0240` → `0.0400` (**+66.7%**), `MRR` tăng từ `0.0736` → `0.0966` (**+31.3%**), `NDCG@10` tăng từ `0.0376` → `0.0453` (**+20.5%**), đặc biệt mạnh ở nhóm `specialized` (`NDCG@10 = 0.1199`, `MRR = 0.3000`) với độ trễ trung bình chỉ **`26.36 ms`**.
     - **`+synonym`** giúp cải thiện nhóm `accented` (`MRR` tăng từ `0.0281` → `0.0403`, **+43.4%**) nhưng khi bật trên truy vấn viết tắt ngắn không có ngữ cảnh có thể mở rộng thêm nhiễu từ các cặp mined — cho thấy tầm quan trọng của việc tinh chỉnh ngưỡng cosine similarity (`min_sim`) cho Gensim.
     - **Độ trễ toàn hệ thống** giữ mức rất thấp: `13.00–28.96 ms/truy vấn`, đáp ứng tốt trải nghiệm thời gian thực qua mạng nội bộ LAN.

