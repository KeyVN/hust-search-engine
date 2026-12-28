# HUST Search Engine — Báo cáo đánh giá truy hồi thông tin (IR)

## Tổng hợp 4 cấu hình

| Cấu hình | P@5 | P@10 | Recall@10 | MRR | NDCG@10 | Avg Latency (ms) | Số truy vấn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `baseline` | 0.0240 | 0.0360 | 0.0280 | 0.0736 | 0.0376 | 39.60 | 25 |
| `+synonym` | 0.0320 | 0.0280 | 0.0207 | 0.0703 | 0.0297 | 21.28 | 25 |
| `+prf` | 0.0400 | 0.0400 | 0.0308 | 0.0966 | 0.0453 | 57.04 | 25 |
| `+synonym+prf` | 0.0320 | 0.0320 | 0.0251 | 0.0874 | 0.0393 | 37.28 | 25 |

## Phân tách theo nhóm truy vấn (NDCG@10 / MRR)

| Cấu hình | abbreviation | accented | specialized | unaccented |
| --- | ---: | ---: | ---: | ---: |
| `baseline` | 0.0431 / 0.0608 | 0.0182 / 0.0281 | 0.1069 / 0.2500 | 0.0000 / 0.0000 |
| `+synonym` | 0.0201 / 0.0556 | 0.0124 / 0.0281 | 0.1048 / 0.2400 | 0.0000 / 0.0000 |
| `+prf` | 0.0485 / 0.0796 | 0.0302 / 0.0545 | 0.1199 / 0.3000 | 0.0000 / 0.0000 |
| `+synonym+prf` | 0.0369 / 0.0655 | 0.0202 / 0.0365 | 0.1199 / 0.3000 | 0.0000 / 0.0000 |

## Độ phủ URL qrels trên tập crawl thực tế (sau kiểm duyệt nội dung)

- **Tập chỉ mục Lucene 10 hiện tại**: `3,964` tài liệu sạch `APPROVED` đã đồng bộ (`55` subdomain thuộc `*.hust.edu.vn`, đã lọc bỏ `149` tài liệu spam/lỗi qua Content Moderation Gate từ mốc `4,113` tài liệu thô), `328` luật đồng nghĩa (`28` curated + `300` mined từ Gensim Word2Vec huấn luyện lại trên `3,964` tài liệu `APPROVED`).
- **Độ phủ qrels (`evaluation/qrels.json`)**:
  - Tổng URL duy nhất trong qrels: `228` URL (`66 / 228` = `28.9%` hiện diện trong `crawled_documents`; `60 / 213` = `28.2%` URL có nhãn liên quan `grade >= 1`).
  - Số truy vấn có `0` URL qrels liên quan trong tập crawl thật: `2 / 25` (`Q13`, `Q23`).
- **Nhận xét sau khi làm sạch kho & huấn luyện lại từ điển đồng nghĩa**:
  1. Toàn bộ 149 tài liệu bị gỡ (`148 REJECTED` + `1 QUARANTINED`) đều là spam/lỗi — **không làm giảm** bất kỳ chỉ số chất lượng nào của `baseline` hay `+prf` (`NDCG@10 = 0.0453`, `MRR = 0.0966`, `P@5 = 0.0400`).
  2. Nhờ huấn luyện lại Word2Vec trên **3.964 tài liệu `APPROVED`**, cấu hình **`+synonym`** cải thiện so với trước kiểm duyệt: `P@5` tăng **`0.0240 → 0.0320`**, `MRR` tăng **`0.0666 → 0.0703`** (riêng nhóm `abbreviation` tăng mạnh `MRR` `0.0238 → 0.0556`, `NDCG@10` `0.0134 → 0.0201`); **`+synonym+prf`** cũng nhích tăng `MRR` (`0.0868 → 0.0874`) và `NDCG@10` (`0.0392 → 0.0393`).
  3. **`+prf` tiếp tục đạt kết quả tốt nhất trên toàn bộ 5 chỉ số**: `P@5 = 0.0400` (**+66.7%** so với `baseline`), `MRR = 0.0966` (**+31.3%**), `NDCG@10 = 0.0453` (**+20.5%**), đặc biệt mạnh ở nhóm `specialized` (`NDCG@10 = 0.1199`, `MRR = 0.3000`).
  4. Độ trễ trung bình lượt đo mới: `21.28–57.04 ms/truy vấn` (lần chạy ngay sau khi container khởi động nóng; vẫn đảm bảo trải nghiệm tìm kiếm thời gian thực qua LAN).

