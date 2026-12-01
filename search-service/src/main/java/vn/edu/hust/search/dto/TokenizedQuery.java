package vn.edu.hust.search.dto;

import java.util.List;

/**
 * Tokenization result from crawler-nlp POST /tokenize or local fallback.
 */
public record TokenizedQuery(
        String segmented,
        String ascii,
        List<String> tokens,
        List<String> asciiTokens,
        boolean fallback
) {
}
