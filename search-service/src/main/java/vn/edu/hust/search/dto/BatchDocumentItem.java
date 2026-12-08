package vn.edu.hust.search.dto;

import com.fasterxml.jackson.annotation.JsonProperty;

/**
 * Single document payload accepted by POST /internal/documents/batch.
 */
public record BatchDocumentItem(
        @JsonProperty("doc_id") String docId,
        @JsonProperty("url") String url,
        @JsonProperty("subdomain") String subdomain,
        @JsonProperty("doc_type") String docType,
        @JsonProperty("title_raw") String titleRaw,
        @JsonProperty("title_segmented") String titleSegmented,
        @JsonProperty("title_ascii") String titleAscii,
        @JsonProperty("content_raw") String contentRaw,
        @JsonProperty("content_segmented") String contentSegmented,
        @JsonProperty("content_ascii") String contentAscii,
        @JsonProperty("is_scanned") Boolean isScanned,
        @JsonProperty("published_at") Long publishedAt,
        @JsonProperty("crawled_at") Long crawledAt,
        @JsonProperty("intro_raw") String introRaw,
        @JsonProperty("intro_segmented") String introSegmented,
        @JsonProperty("intro_ascii") String introAscii
) {
    /**
     * Backward-compatible 13-argument constructor for callers omitting intro fields.
     */
    public BatchDocumentItem(
            String docId,
            String url,
            String subdomain,
            String docType,
            String titleRaw,
            String titleSegmented,
            String titleAscii,
            String contentRaw,
            String contentSegmented,
            String contentAscii,
            Boolean isScanned,
            Long publishedAt,
            Long crawledAt
    ) {
        this(
                docId,
                url,
                subdomain,
                docType,
                titleRaw,
                titleSegmented,
                titleAscii,
                contentRaw,
                contentSegmented,
                contentAscii,
                isScanned,
                publishedAt,
                crawledAt,
                null,
                null,
                null
        );
    }
}
