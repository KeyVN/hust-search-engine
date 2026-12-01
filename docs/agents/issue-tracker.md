# Trình theo dõi tác vụ (Issue Tracker): Markdown cục bộ

Các đặc tả (spec) và tác vụ (issue) của repo này được lưu dưới dạng file Markdown trong thư mục `.scratch/`.

## Quy ước

- Mỗi tính năng một thư mục riêng: `.scratch/<feature-slug>/`
- File đặc tả đặt tại: `.scratch/<feature-slug>/spec.md`
- Mỗi ticket triển khai là một file riêng tại `.scratch/<feature-slug>/issues/<NN>-<slug>.md`, đánh số từ `01` (không gộp nhiều ticket vào chung một file)
- Trạng thái phân loại (triage) ghi ở dòng `Status:` gần đầu mỗi file issue (xem danh sách nhãn tại `triage-labels.md`)
- Trao đổi và ghi chú bổ sung được nối vào cuối file dưới mục `## Comments`

## Khi skill yêu cầu "publish to the issue tracker"

Tạo file mới trong `.scratch/<feature-slug>/` (tự tạo thư mục nếu chưa tồn tại).

## Khi skill yêu cầu "fetch the relevant ticket"

Đọc file tại đường dẫn được chỉ định. Người dùng thường cung cấp trực tiếp đường dẫn hoặc số thứ tự ticket.

## Quy ước cho Wayfinding

Dùng cho `/wayfinder`. **Bản đồ (map)** là một file trung tâm đi kèm các file **con (child)** tương ứng từng ticket.

- **Bản đồ (Map)**: `.scratch/<effort>/map.md` (chứa các phần Notes / Decisions-so-far / Fog).
- **Ticket con (Child ticket)**: `.scratch/<effort>/issues/NN-<slug>.md`, đánh số từ `01`, ghi câu hỏi trong phần nội dung. Dòng `Type:` ghi loại ticket (`research`/`prototype`/`grilling`/`task`); dòng `Status:` ghi `claimed`/`resolved`.
- **Phụ thuộc (Blocking)**: Dòng `Blocked by: NN, NN` gần đầu file. Một ticket được mở khóa khi toàn bộ các file nó liệt kê đều có trạng thái `resolved`.
- **Biên xử lý (Frontier)**: Quét `.scratch/<effort>/issues/` để tìm các file đang mở, không bị chặn và chưa ai nhận; ưu tiên số nhỏ nhất trước.
- **Nhận việc (Claim)**: Đặt `Status: claimed` và lưu lại trước khi bắt đầu làm.
- **Hoàn tất (Resolve)**: Ghi câu trả lời dưới mục `## Answer`, đặt `Status: resolved`, sau đó thêm tóm tắt ngắn kèm liên kết vào mục Decisions-so-far trong `map.md`.
