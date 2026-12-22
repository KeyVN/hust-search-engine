package vn.edu.hust.search.dto;

import java.util.List;

/**
 * Response payload for GET /api/suggest.
 */
public record SuggestResponse(
        String query,
        long tookMs,
        List<SuggestionItem> suggestions
) {
    public record SuggestionItem(
            String text,
            String source,
            float score
    ) {
    }
}
