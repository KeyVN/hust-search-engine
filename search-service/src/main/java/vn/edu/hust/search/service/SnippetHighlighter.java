package vn.edu.hust.search.service;

import org.springframework.stereotype.Component;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * Generates clean, XSS-safe highlighted snippets from raw text fields using <mark> tags.
 * Matches both accented Vietnamese terms and diacritic-free queries without ever exposing
 * PyVi underscore compound tokens.
 */
@Component
public class SnippetHighlighter {

    private static final int SNIPPET_LENGTH = 240;

    public String buildSnippet(String contentRaw, List<String> queryTerms) {
        return buildSnippet(contentRaw, queryTerms, SNIPPET_LENGTH);
    }

    public String highlightFull(String raw, List<String> queryTerms) {
        return buildSnippet(raw, queryTerms, Integer.MAX_VALUE);
    }

    public String buildSnippet(String raw, List<String> queryTerms, int maxLength) {
        if (raw == null || raw.isBlank()) {
            return "";
        }

        int effectiveMaxLength = maxLength <= 0 ? SNIPPET_LENGTH : maxLength;
        String normalizedRaw = VietnameseTextNormalizer.normalizeNfc(raw)
                .replaceAll("\\s+", " ")
                .trim();
        if (normalizedRaw.isEmpty()) {
            return "";
        }

        List<String> normalizedPhrases = prepareSearchPhrases(queryTerms);
        if (normalizedPhrases.isEmpty()) {
            return truncatePlain(normalizedRaw, effectiveMaxLength);
        }

        // Build 1-to-1 length-preserving lowercase ASCII projection of normalizedRaw
        StringBuilder asciiBuilder = new StringBuilder(normalizedRaw.length());
        for (int i = 0; i < normalizedRaw.length(); i++) {
            asciiBuilder.append(VietnameseTextNormalizer.toAsciiBaseLower(normalizedRaw.charAt(i)));
        }
        String asciiContent = asciiBuilder.toString();

        List<int[]> matches = findMatches(asciiContent, normalizedPhrases);
        if (matches.isEmpty()) {
            return truncatePlain(normalizedRaw, effectiveMaxLength);
        }

        List<int[]> merged = mergeIntervals(matches);
        int[] window = selectBestWindow(normalizedRaw, merged, effectiveMaxLength);
        int winStart = window[0];
        int winEnd = window[1];

        StringBuilder html = new StringBuilder(Math.min(normalizedRaw.length(), effectiveMaxLength) + 64);
        if (winStart > 0) {
            html.append("...");
        }

        int cursor = winStart;
        for (int[] span : merged) {
            int start = Math.max(span[0], winStart);
            int end = Math.min(span[1], winEnd);
            if (start >= end || start < cursor) {
                continue;
            }
            if (start > cursor) {
                html.append(escapeHtml(normalizedRaw.substring(cursor, start)));
            }
            html.append("<mark>")
                    .append(escapeHtml(normalizedRaw.substring(start, end)))
                    .append("</mark>");
            cursor = end;
        }

        if (cursor < winEnd) {
            html.append(escapeHtml(normalizedRaw.substring(cursor, winEnd)));
        }
        if (winEnd < normalizedRaw.length()) {
            html.append("...");
        }

        return html.toString();
    }

    private List<String> prepareSearchPhrases(List<String> queryTerms) {
        if (queryTerms == null || queryTerms.isEmpty()) {
            return List.of();
        }
        Set<String> phrases = new LinkedHashSet<>();
        for (String term : queryTerms) {
            if (term == null || term.isBlank()) {
                continue;
            }
            String humanPhrase = term.replace('_', ' ').trim();
            String asciiPhrase = VietnameseTextNormalizer.stripDiacritics(humanPhrase)
                    .toLowerCase()
                    .replaceAll("\\s+", " ")
                    .trim();
            if (asciiPhrase.length() >= 2) {
                phrases.add(asciiPhrase);
            }
        }
        List<String> sorted = new ArrayList<>(phrases);
        sorted.sort(Comparator.comparingInt(String::length).reversed());
        return sorted;
    }

    private List<int[]> findMatches(String asciiContent, List<String> phrases) {
        List<int[]> spans = new ArrayList<>();
        int contentLen = asciiContent.length();

        for (String phrase : phrases) {
            int phraseLen = phrase.length();
            int idx = 0;
            while ((idx = asciiContent.indexOf(phrase, idx)) != -1) {
                int end = idx + phraseLen;
                boolean leftBoundary = (idx == 0) || !Character.isLetterOrDigit(asciiContent.charAt(idx - 1));
                boolean rightBoundary = (end == contentLen) || !Character.isLetterOrDigit(asciiContent.charAt(end));
                if (leftBoundary && rightBoundary) {
                    spans.add(new int[]{idx, end});
                }
                idx = end;
            }
        }
        return spans;
    }

    private List<int[]> mergeIntervals(List<int[]> intervals) {
        intervals.sort(Comparator.<int[]>comparingInt(a -> a[0]).thenComparingInt(a -> a[1]));
        List<int[]> merged = new ArrayList<>();
        for (int[] interval : intervals) {
            if (merged.isEmpty() || merged.get(merged.size() - 1)[1] < interval[0]) {
                merged.add(new int[]{interval[0], interval[1]});
            } else {
                int[] last = merged.get(merged.size() - 1);
                last[1] = Math.max(last[1], interval[1]);
            }
        }
        return merged;
    }

    private int[] selectBestWindow(String text, List<int[]> merged, int maxLength) {
        int len = text.length();
        if (len <= maxLength) {
            return new int[]{0, len};
        }

        int bestStart = 0;
        int bestScore = -1;
        for (int[] span : merged) {
            int candidateStart = Math.max(0, span[0] - maxLength / 4);
            int candidateEnd = (int) Math.min((long) len, (long) candidateStart + maxLength);
            int count = 0;
            for (int[] other : merged) {
                if (other[0] >= candidateStart && other[1] <= candidateEnd) {
                    count++;
                }
            }
            if (count > bestScore) {
                bestScore = count;
                bestStart = candidateStart;
            }
        }

        int winStart = adjustStartToWordBoundary(text, bestStart);
        int rawEnd = (int) Math.min((long) len, (long) winStart + maxLength);
        int winEnd = adjustEndToWordBoundary(text, rawEnd);
        return new int[]{winStart, winEnd};
    }

    private int adjustStartToWordBoundary(String text, int start) {
        if (start <= 0) {
            return 0;
        }
        int space = text.indexOf(' ', start);
        if (space != -1 && space - start < 24) {
            return space + 1;
        }
        return start;
    }

    private int adjustEndToWordBoundary(String text, int end) {
        if (end >= text.length()) {
            return text.length();
        }
        int space = text.lastIndexOf(' ', end);
        if (space > 0 && end - space < 24) {
            return space;
        }
        return end;
    }

    private String truncatePlain(String text, int maxLength) {
        if (text.length() <= maxLength) {
            return escapeHtml(text);
        }
        int end = adjustEndToWordBoundary(text, maxLength);
        return escapeHtml(text.substring(0, end)) + "...";
    }

    private String escapeHtml(String text) {
        StringBuilder sb = new StringBuilder(text.length());
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            switch (c) {
                case '&' -> sb.append("&amp;");
                case '<' -> sb.append("&lt;");
                case '>' -> sb.append("&gt;");
                case '"' -> sb.append("&quot;");
                case '\'' -> sb.append("&#39;");
                default -> sb.append(c);
            }
        }
        return sb.toString();
    }
}
