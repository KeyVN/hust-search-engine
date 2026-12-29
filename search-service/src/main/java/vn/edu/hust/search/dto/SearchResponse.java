package vn.edu.hust.search.dto;

import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Response payload for GET /api/search.
 * Note: totalHits reflects Lucene 10 TopDocs.totalHits.value(), which is exact up to Lucene's
 * default totalHitsThreshold (1000) and a lower-bound estimate when the relation is
 * GREATER_THAN_OR_EQUAL_TO above that threshold.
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
            boolean isScanned,
            String introSnippet,
            String titleHighlighted
    ) {
        /**
         * Backward-compatible 10-argument constructor for callers without 3-part highlight fields.
         */
        public SearchResultItem(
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
            this(docId, url, subdomain, docType, title, snippet, score, publishedAt, crawledAt, isScanned, "", "");
        }
    }

    public record SearchDebugInfo(
            String segmentedQuery,
            String asciiQuery,
            List<String> expandedSynonyms,
            List<String> prfTerms,
            boolean tokenizerFallback,
            Map<String, Float> fieldBoosts
    ) {
        public static final Map<String, Float> DEFAULT_FIELD_BOOSTS = createDefaultFieldBoosts();

        /**
         * Backward-compatible 5-argument constructor using default 3-part BM25 field boosts.
         */
        public SearchDebugInfo(
                String segmentedQuery,
                String asciiQuery,
                List<String> expandedSynonyms,
                List<String> prfTerms,
                boolean tokenizerFallback
        ) {
            this(segmentedQuery, asciiQuery, expandedSynonyms, prfTerms, tokenizerFallback, DEFAULT_FIELD_BOOSTS);
        }

        private static Map<String, Float> createDefaultFieldBoosts() {
            Map<String, Float> boosts = new LinkedHashMap<>();
            boosts.put("title", 3.0f);
            boosts.put("title_ascii", 1.2f);
            boosts.put("intro", 1.8f);
            boosts.put("intro_ascii", 0.7f);
            boosts.put("content", 1.0f);
            boosts.put("content_ascii", 0.4f);
            return Collections.unmodifiableMap(boosts);
        }
    }
}
