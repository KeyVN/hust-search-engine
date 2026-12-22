package vn.edu.hust.search.service;

import org.apache.lucene.document.Document;
import org.apache.lucene.index.StoredFields;
import org.apache.lucene.index.Term;
import org.apache.lucene.search.BooleanClause;
import org.apache.lucene.search.BooleanQuery;
import org.apache.lucene.search.BoostQuery;
import org.apache.lucene.search.PrefixQuery;
import org.apache.lucene.search.Query;
import org.apache.lucene.search.ScoreDoc;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.TopDocs;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.dto.SuggestResponse;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.lucene.LuceneSchema;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Low-latency keyword & title autocomplete service backed by Lucene prefix/term queries
 * and in-memory HUST synonym/abbreviation lookup (no external HTTP calls).
 */
@Service
public class SuggestService {

    public static final int DEFAULT_LIMIT = 8;
    public static final int MAX_LIMIT = 20;
    public static final int MAX_QUERY_LENGTH = 120;
    public static final int MAX_QUERY_TOKENS = 12;

    private static final float SCORE_SYNONYM_BASE = 28.0f;
    private static final float SCORE_TITLE_PREFIX = 40.0f;
    private static final float SCORE_TITLE_CONTAINS = 20.0f;
    private static final float SCORE_TOKEN_PREFIX_ALL = 10.0f;
    private static final float BOOST_TITLE_FIELD = 3.0f;
    private static final float BOOST_TITLE_ASCII_FIELD = 1.6f;
    private static final float BOOST_SYNONYM_MATCH = 0.8f;

    private final LuceneIndexService indexService;
    private final SynonymService synonymService;

    public SuggestService(LuceneIndexService indexService, SynonymService synonymService) {
        this.indexService = indexService;
        this.synonymService = synonymService;
    }

    public SuggestResponse suggest(String rawQuery, int limit) {
        long startNanos = System.nanoTime();
        int safeLimit = clampLimit(limit);

        if (rawQuery == null || rawQuery.isBlank()) {
            long tookMs = (System.nanoTime() - startNanos) / 1_000_000L;
            return new SuggestResponse("", tookMs, List.of());
        }

        String normalizedQuery = normalizePhrase(rawQuery);
        if (normalizedQuery.isEmpty()) {
            long tookMs = (System.nanoTime() - startNanos) / 1_000_000L;
            return new SuggestResponse("", tookMs, List.of());
        }
        if (normalizedQuery.length() > MAX_QUERY_LENGTH) {
            normalizedQuery = normalizedQuery.substring(0, MAX_QUERY_LENGTH).trim();
        }

        String lowerQuery = normalizedQuery.toLowerCase(Locale.ROOT);
        String asciiQuery = VietnameseTextNormalizer.stripDiacritics(lowerQuery);
        boolean endsWithSpace = Character.isWhitespace(rawQuery.charAt(rawQuery.length() - 1));

        List<String> lowerTokens = limitTokens(splitTokens(lowerQuery));
        List<String> asciiTokens = limitTokens(splitTokens(asciiQuery));

        List<String> synonymPhrases = synonymService.suggestPhrases(normalizedQuery, safeLimit);

        Query luceneQuery = buildSuggestQuery(lowerTokens, asciiTokens, synonymPhrases, endsWithSpace);

        Map<String, SuggestResponse.SuggestionItem> deduped = new LinkedHashMap<>();

        // Add synonym / abbreviation suggestions first so short abbreviations like "cntt" surface cleanly
        for (int i = 0; i < synonymPhrases.size(); i++) {
            String phrase = synonymPhrases.get(i);
            String key = dedupeKey(phrase);
            if (key.isEmpty()) {
                continue;
            }
            float score = SCORE_SYNONYM_BASE - (i * 0.1f);
            deduped.putIfAbsent(key, new SuggestResponse.SuggestionItem(phrase, "synonym", score));
        }

        if (luceneQuery != null) {
            int candidateCount = Math.max(safeLimit * 6, 48);
            final Query primaryQuery = luceneQuery;
            final Query fallbackQuery = (asciiTokens.size() > 1 || lowerTokens.size() > 1)
                    ? buildSuggestQuery(lowerTokens, asciiTokens, synonymPhrases, endsWithSpace, 1)
                    : null;
            final String finalLowerQuery = lowerQuery;
            final String finalAsciiQuery = asciiQuery;
            indexService.executeWithSearcher(searcher -> {
                TopDocs topDocs = searcher.search(primaryQuery, candidateCount);
                if (topDocs.scoreDocs.length < safeLimit && fallbackQuery != null) {
                    TopDocs expandedDocs = searcher.search(fallbackQuery, candidateCount);
                    collectCandidates(searcher.getIndexReader().storedFields(), expandedDocs,
                            finalLowerQuery, finalAsciiQuery, asciiTokens, deduped);
                }
                collectCandidates(searcher.getIndexReader().storedFields(), topDocs,
                        finalLowerQuery, finalAsciiQuery, asciiTokens, deduped);
                return null;
            });
        }

        List<SuggestResponse.SuggestionItem> sorted = deduped.values().stream()
                .sorted(Comparator.comparing(SuggestResponse.SuggestionItem::score).reversed()
                        .thenComparing(item -> item.text().length()))
                .limit(safeLimit)
                .toList();

        long tookMs = (System.nanoTime() - startNanos) / 1_000_000L;
        return new SuggestResponse(normalizedQuery, tookMs, sorted);
    }

    int clampLimit(int limit) {
        if (limit <= 0) {
            return DEFAULT_LIMIT;
        }
        return Math.min(MAX_LIMIT, limit);
    }

    private Query buildSuggestQuery(
            List<String> lowerTokens,
            List<String> asciiTokens,
            List<String> synonymPhrases,
            boolean endsWithSpace
    ) {
        int minShould = Math.min(2, Math.max(lowerTokens.size(), asciiTokens.size()));
        return buildSuggestQuery(lowerTokens, asciiTokens, synonymPhrases, endsWithSpace, Math.max(1, minShould));
    }

    private Query buildSuggestQuery(
            List<String> lowerTokens,
            List<String> asciiTokens,
            List<String> synonymPhrases,
            boolean endsWithSpace,
            int minTokenShouldMatch
    ) {
        BooleanQuery.Builder root = new BooleanQuery.Builder();
        boolean hasClause = false;

        if (!lowerTokens.isEmpty()) {
            Query titleQuery = buildFieldQuery(LuceneSchema.TITLE, lowerTokens, endsWithSpace, minTokenShouldMatch);
            if (titleQuery != null) {
                root.add(new BoostQuery(titleQuery, BOOST_TITLE_FIELD), BooleanClause.Occur.SHOULD);
                hasClause = true;
            }
        }

        if (!asciiTokens.isEmpty()) {
            Query titleAsciiQuery = buildFieldQuery(LuceneSchema.TITLE_ASCII, asciiTokens, endsWithSpace, minTokenShouldMatch);
            if (titleAsciiQuery != null) {
                root.add(new BoostQuery(titleAsciiQuery, BOOST_TITLE_ASCII_FIELD), BooleanClause.Occur.SHOULD);
                hasClause = true;
            }
        }

        if (!synonymPhrases.isEmpty()) {
            Set<String> synAsciiTerms = new LinkedHashSet<>();
            for (String phrase : synonymPhrases) {
                synAsciiTerms.addAll(limitTokens(splitTokens(VietnameseTextNormalizer.stripDiacritics(phrase.toLowerCase(Locale.ROOT)))));
            }
            if (!synAsciiTerms.isEmpty()) {
                BooleanQuery.Builder synBuilder = new BooleanQuery.Builder();
                for (String t : synAsciiTerms) {
                    synBuilder.add(new TermQuery(new Term(LuceneSchema.TITLE_ASCII, t)), BooleanClause.Occur.SHOULD);
                }
                root.add(new BoostQuery(synBuilder.build(), BOOST_SYNONYM_MATCH), BooleanClause.Occur.SHOULD);
                hasClause = true;
            }
        }

        if (!hasClause) {
            return null;
        }
        root.setMinimumNumberShouldMatch(1);
        return root.build();
    }

    private Query buildFieldQuery(String field, List<String> tokens, boolean endsWithSpace, int minShouldMatch) {
        if (tokens.isEmpty()) {
            return null;
        }
        BooleanQuery.Builder builder = new BooleanQuery.Builder();
        int lastIdx = tokens.size() - 1;
        for (int i = 0; i < tokens.size(); i++) {
            String token = tokens.get(i);
            if (i == lastIdx && !endsWithSpace) {
                builder.add(new PrefixQuery(new Term(field, token)), BooleanClause.Occur.SHOULD);
            } else {
                builder.add(new TermQuery(new Term(field, token)), BooleanClause.Occur.SHOULD);
            }
        }
        builder.setMinimumNumberShouldMatch(Math.min(tokens.size(), Math.max(1, minShouldMatch)));
        return builder.build();
    }

    private void collectCandidates(
            StoredFields storedFields,
            TopDocs topDocs,
            String lowerQuery,
            String asciiQuery,
            List<String> asciiTokens,
            Map<String, SuggestResponse.SuggestionItem> deduped
    ) throws java.io.IOException {
        for (ScoreDoc scoreDoc : topDocs.scoreDocs) {
            Document doc = storedFields.document(scoreDoc.doc);
            String titleRaw = normalizePhrase(doc.get(LuceneSchema.TITLE_RAW));
            if (titleRaw.isEmpty()) {
                continue;
            }
            String key = dedupeKey(titleRaw);
            if (key.isEmpty()) {
                continue;
            }
            float rankScore = scoreCandidate(titleRaw, lowerQuery, asciiQuery, asciiTokens, scoreDoc.score);
            SuggestResponse.SuggestionItem existing = deduped.get(key);
            if (existing == null || rankScore > existing.score()) {
                deduped.put(key, new SuggestResponse.SuggestionItem(titleRaw, "title", rankScore));
            }
        }
    }

    private List<String> limitTokens(List<String> tokens) {
        if (tokens.size() <= MAX_QUERY_TOKENS) {
            return tokens;
        }
        return tokens.subList(0, MAX_QUERY_TOKENS);
    }

    private float scoreCandidate(
            String titleRaw,
            String lowerQuery,
            String asciiQuery,
            List<String> asciiQueryTokens,
            float luceneScore
    ) {
        String titleLower = titleRaw.toLowerCase(Locale.ROOT);
        String titleAscii = VietnameseTextNormalizer.stripDiacritics(titleLower);

        float score = luceneScore;

        if (titleLower.startsWith(lowerQuery) || titleAscii.startsWith(asciiQuery)) {
            score += SCORE_TITLE_PREFIX;
        } else if (titleLower.contains(lowerQuery) || titleAscii.contains(asciiQuery)) {
            score += SCORE_TITLE_CONTAINS;
        }

        if (!asciiQueryTokens.isEmpty()) {
            List<String> titleTokens = splitTokens(titleAscii);
            boolean allMatched = true;
            for (String qTok : asciiQueryTokens) {
                boolean matched = false;
                for (String tTok : titleTokens) {
                    if (tTok.startsWith(qTok)) {
                        matched = true;
                        break;
                    }
                }
                if (!matched) {
                    allMatched = false;
                    break;
                }
            }
            if (allMatched) {
                score += SCORE_TOKEN_PREFIX_ALL;
            }
        }

        return score;
    }

    private List<String> splitTokens(String text) {
        if (text == null || text.isBlank()) {
            return List.of();
        }
        List<String> tokens = new ArrayList<>();
        StringBuilder current = new StringBuilder();
        for (int i = 0; i < text.length(); i++) {
            char ch = text.charAt(i);
            if (Character.isLetterOrDigit(ch)) {
                current.append(ch);
            } else if (current.length() > 0) {
                tokens.add(current.toString());
                current.setLength(0);
            }
        }
        if (current.length() > 0) {
            tokens.add(current.toString());
        }
        return tokens;
    }

    private String normalizePhrase(String value) {
        if (value == null || value.isBlank()) {
            return "";
        }
        return VietnameseTextNormalizer.normalizeNfc(value)
                .replaceAll("\\s+", " ")
                .trim();
    }

    private String dedupeKey(String value) {
        String norm = normalizePhrase(value).toLowerCase(Locale.ROOT);
        return VietnameseTextNormalizer.stripDiacritics(norm);
    }
}
