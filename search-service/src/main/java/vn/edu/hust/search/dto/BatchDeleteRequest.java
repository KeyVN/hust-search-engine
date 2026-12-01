package vn.edu.hust.search.dto;

import com.fasterxml.jackson.annotation.JsonProperty;

import java.util.List;

/**
 * Request payload for DELETE /internal/documents/batch.
 */
public record BatchDeleteRequest(
        @JsonProperty("doc_ids") List<String> docIds
) {
}
