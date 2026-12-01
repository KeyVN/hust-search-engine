package vn.edu.hust.search.dto;

/**
 * Optional request body for POST /internal/synonyms/reload.
 */
public record SynonymReloadRequest(
        String path
) {
}
