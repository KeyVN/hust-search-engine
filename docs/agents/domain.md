# Tài liệu Miền (Domain Docs)

Hướng dẫn cách các skill kỹ thuật đọc và sử dụng tài liệu miền khi khảo sát codebase.

## Đọc các tài liệu này trước khi khảo sát

- **`GLOSSARY.md`** tại thư mục gốc của repo, hoặc
- **`GLOSSARY-MAP.md`** tại thư mục gốc nếu tồn tại (trỏ tới từng `GLOSSARY.md` theo ngữ cảnh).
- **`docs/adr/`**: đọc các ADR liên quan đến khu vực sắp chỉnh sửa.

Nếu bất kỳ file nào chưa tồn tại, hãy **tiếp tục bình thường mà không báo lỗi**. Skill `/domain-modeling` sẽ tạo chúng khi có thuật ngữ hoặc quyết định kiến trúc cần ghi nhận.

## Cấu trúc thư mục

Repo đơn ngữ cảnh (single-context):

```text
/
├── GLOSSARY.md
├── docs/adr/
│   └── 0001-hybrid-lucene10-pyvi-architecture.md
├── crawler-nlp/
├── search-service/
└── evaluation/
```

## Sử dụng đúng thuật ngữ trong Glossary

Khi đặt tên khái niệm miền (trong tiêu đề issue, đề xuất refactor, giả thuyết, tên test), hãy dùng đúng thuật ngữ đã định nghĩa trong `GLOSSARY.md`. Tránh dùng các từ đồng nghĩa nằm trong danh sách `_Tránh dùng_`.

Nếu một khái niệm cần dùng chưa có trong glossary, hãy cân nhắc xem ta có đang tự đặt tên mới không cần thiết hay đây là khoảng trống thật sự cần bổ sung qua `/domain-modeling`.

## Cảnh báo khi xung đột với ADR

Nếu đề xuất hoặc thay đổi mâu thuẫn với một ADR hiện có, phải nêu rõ thay vì âm thầm ghi đè:

> _Mâu thuẫn với ADR-0001 (kiến trúc lai Lucene 10 + PyVi), nhưng đáng xem xét lại vì…_
