package vn.edu.hust.search.dto;

import java.util.List;

/**
 * Response payload for GET /api/search.
 */
public record SearchResponse(
        long totalHits,
        int page,
        int size,
        long tookMs,
        List<SearchResultItem> items,
        SearchDebugInfo debug
) {
    public record SearchResultItem(
            String docId,
            String url,
            String subdomain,
            String docType,
            String title,
            String snippet,
            float score,
            Long publishedAt,
            Long crawledAt,
            boolean isScanned
    ) {
    }

    public record SearchDebugInfo(
            String segmentedQuery,
            String asciiQuery,
            List<String> expandedSynonyms,
            List<String> prfTerms,
            boolean tokenizerFallback
    ) {
    }
}
