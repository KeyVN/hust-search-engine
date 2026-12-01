package vn.edu.hust.search.dto;

import com.fasterxml.jackson.annotation.JsonProperty;

import java.util.List;

/**
 * Response payload for POST /internal/documents/batch.
 */
public record BatchUpsertResponse(
        int indexed,
        List<FailedItem> failed
) {
    public record FailedItem(
            @JsonProperty("doc_id") String docId,
            String reason
    ) {
    }
}
