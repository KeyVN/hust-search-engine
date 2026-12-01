package vn.edu.hust.search.dto;

/**
 * Response payload for DELETE /internal/documents/batch.
 */
public record BatchDeleteResponse(
        int deleted
) {
}
