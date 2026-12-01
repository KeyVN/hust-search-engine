# HUST Search Engine

Công cụ tìm kiếm chuyên biệt cho `hust.edu.vn` và toàn bộ tên miền con (`*.hust.edu.vn`), xây dựng với Python (`crawler-nlp`), Apache Tika, PostgreSQL và Java 21 + Spring Boot + Apache Lucene 10.1.0 (`search-service`).

## Cấu trúc Repository

- `crawler-nlp/` — Dịch vụ Python (Scrapy, Playwright, PyVi, FastAPI `/tokenize`, pipeline sinh từ điển đồng nghĩa Gensim, APScheduler)
- `search-service/` — Dịch vụ Java 21 + Maven + Spring Boot + Apache Lucene 10.1.0 + giao diện Web UI tĩnh
- `evaluation/` — Script đánh giá truy hồi thông tin (IR) và bộ truy vấn/nhãn chuẩn (`P@K`, `Recall@K`, `MRR`, `NDCG`)
- `docs/adr/` — Hồ sơ Quyết định Kiến trúc (Architecture Decision Records)
- `GLOSSARY.md` — Bảng thuật ngữ miền chuẩn của dự án

## Agent skills

### Issue tracker

Lưu trữ dưới dạng file Markdown cục bộ tại `.scratch/<feature-slug>/`. Xem chi tiết tại `docs/agents/issue-tracker.md`.

### Triage labels

Sử dụng 5 nhãn phân loại chuẩn mặc định (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). Xem chi tiết tại `docs/agents/triage-labels.md`.

### Domain docs

Repo đơn ngữ cảnh (`GLOSSARY.md` và `docs/adr/` đặt tại thư mục gốc). Xem chi tiết tại `docs/agents/domain.md`.
