package vn.edu.hust.search.dto;

/**
 * Response payload for POST /internal/synonyms/reload.
 */
public record SynonymReloadResponse(
        String status,
        int ruleCount,
        String loadedAt
) {
}
