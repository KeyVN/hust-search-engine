package vn.edu.hust.search.service;

import org.apache.lucene.document.Document;
import org.apache.lucene.document.LongPoint;
import org.apache.lucene.index.IndexableField;
import org.apache.lucene.index.LeafReader;
import org.apache.lucene.index.LeafReaderContext;
import org.apache.lucene.index.SortedDocValues;
import org.apache.lucene.index.StoredFields;
import org.apache.lucene.index.Term;
import org.apache.lucene.search.BooleanClause;
import org.apache.lucene.search.BooleanQuery;
import org.apache.lucene.search.BoostQuery;
import org.apache.lucene.search.ConstantScoreQuery;
import org.apache.lucene.search.MatchAllDocsQuery;
import org.apache.lucene.search.PhraseQuery;
import org.apache.lucene.search.Query;
import org.apache.lucene.search.ScoreDoc;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.TopDocs;
import org.apache.lucene.util.Bits;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.dto.FacetsResponse;
import vn.edu.hust.search.dto.SearchResponse;
import vn.edu.hust.search.dto.TokenizedQuery;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.lucene.LuceneSchema;
import vn.edu.hust.search.lucene.VietnameseStopwords;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.io.IOException;
import java.time.Instant;
import java.time.LocalDate;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Core search service implementing 3-part multi-field BM25 ranking, diacritic-free fallback,
 * metadata filtering, pagination, facet aggregation, and snippet highlighting.
 */
@Service
public class SearchService {

    private static final float BOOST_TITLE = 3.0f;
    private static final float BOOST_TITLE_ASCII = 1.2f;
    private static final float BOOST_INTRO = 1.8f;
    private static final float BOOST_INTRO_ASCII = 0.7f;
    private static final float BOOST_CONTENT = 1.0f;
    private static final float BOOST_CONTENT_ASCII = 0.4f;
    private static final float BOOST_SYNONYM = 0.5f;
    private static final float BOOST_NON_HUB = 4.0f;
    private static final Map<String, Float> FIELD_BOOSTS = createFieldBoosts();

    private final LuceneIndexService indexService;
    private final CrawlerNlpClient crawlerNlpClient;
    private final SnippetHighlighter snippetHighlighter;
    private final SynonymService synonymService;
    private final PrfService prfService;

    public SearchService(
            LuceneIndexService indexService,
            CrawlerNlpClient crawlerNlpClient,
            SnippetHighlighter snippetHighlighter,
            SynonymService synonymService,
            PrfService prfService
    ) {
        this.indexService = indexService;
        this.crawlerNlpClient = crawlerNlpClient;
        this.snippetHighlighter = snippetHighlighter;
        this.synonymService = synonymService;
        this.prfService = prfService;
    }

    public SearchResponse search(
            String q,
            String subdomain,
            String docType,
            String fromDate,
            String toDate,
            int page,
            int size,
            boolean useSynonyms,
            boolean usePrf,
            int prfK,
            int prfM,
            boolean debug
    ) {
        long startNanos = System.nanoTime();
        int safePage = Math.max(0, page);
        int safeSize = Math.max(1, Math.min(50, size));

        TokenizedQuery tokenized = crawlerNlpClient.tokenize(q);
        List<String> queryTokens = filterStopwordsOrKeep(tokenized.tokens());
        List<String> asciiTokens = filterStopwordsOrKeep(tokenized.asciiTokens());

        List<String> expandedSynonyms = useSynonyms
                ? synonymService.expandSynonyms(queryTokens)
                : List.of();

        boolean hasQueryTerms = !queryTokens.isEmpty() || !asciiTokens.isEmpty();
        Query baseTextQuery = buildTextQueryWithSynonyms(queryTokens, asciiTokens, expandedSynonyms);
        Query rankedPass1 = applyHubPreference(baseTextQuery, hasQueryTerms);
        Query pass1Query = applyFilters(rankedPass1, subdomain, docType, fromDate, toDate);

        boolean runPrf = usePrf && hasQueryTerms;
        int safeK = prfService.clampK(prfK);
        int safeM = prfService.clampM(prfM);

        return indexService.executeWithSearcher(searcher -> {
            int fetchCount = Math.max(1, (safePage + 1) * safeSize);
            List<String> prfTerms = List.of();
            TopDocs finalTopDocs;

            if (runPrf) {
                TopDocs pass1Docs = searcher.search(pass1Query, safeK);
                if (pass1Docs.scoreDocs.length > 0) {
                    prfTerms = prfService.extractExpansionTerms(
                            searcher.getIndexReader(),
                            pass1Docs.scoreDocs,
                            safeK,
                            safeM,
                            queryTokens,
                            asciiTokens,
                            expandedSynonyms
                    );
                }
                if (!prfTerms.isEmpty()) {
                    Query pass2TextQuery = appendPrfTerms(baseTextQuery, prfTerms);
                    Query rankedPass2 = applyHubPreference(pass2TextQuery, hasQueryTerms);
                    Query pass2Query = applyFilters(rankedPass2, subdomain, docType, fromDate, toDate);
                    finalTopDocs = searcher.search(pass2Query, fetchCount);
                } else {
                    finalTopDocs = searcher.search(pass1Query, fetchCount);
                }
            } else {
                finalTopDocs = searcher.search(pass1Query, fetchCount);
            }

            List<String> highlightTerms = collectHighlightTerms(queryTokens, asciiTokens, expandedSynonyms, prfTerms);
            long totalHits = finalTopDocs.totalHits.value();

            int startIdx = safePage * safeSize;
            int endIdx = Math.min(finalTopDocs.scoreDocs.length, startIdx + safeSize);

            List<SearchResponse.SearchResultItem> items = new ArrayList<>();
            StoredFields storedFields = searcher.getIndexReader().storedFields();
            for (int i = startIdx; i < endIdx; i++) {
                ScoreDoc scoreDoc = finalTopDocs.scoreDocs[i];
                Document doc = storedFields.document(scoreDoc.doc);
                items.add(toResultItem(doc, scoreDoc.score, highlightTerms));
            }

            long tookMs = (System.nanoTime() - startNanos) / 1_000_000L;
            SearchResponse.SearchDebugInfo debugInfo = debug
                    ? new SearchResponse.SearchDebugInfo(
                    tokenized.segmented(),
                    tokenized.ascii(),
                    expandedSynonyms,
                    prfTerms,
                    tokenized.fallback(),
                    FIELD_BOOSTS
            )
                    : null;

            return new SearchResponse(totalHits, safePage, safeSize, tookMs, items, debugInfo);
        });
    }

    public FacetsResponse getFacets() {
        return indexService.executeWithSearcher(searcher -> {
            Map<String, Long> subdomainCounts = new HashMap<>();
            Map<String, Long> docTypeCounts = new HashMap<>();

            for (LeafReaderContext leafContext : searcher.getIndexReader().leaves()) {
                LeafReader reader = leafContext.reader();
                Bits liveDocs = reader.getLiveDocs();
                accumulateSortedDocValues(reader, liveDocs, LuceneSchema.SUBDOMAIN, subdomainCounts);
                accumulateSortedDocValues(reader, liveDocs, LuceneSchema.DOC_TYPE, docTypeCounts);
            }

            return new FacetsResponse(
                    toSortedBuckets(subdomainCounts),
                    toSortedBuckets(docTypeCounts)
            );
        });
    }

    private void accumulateSortedDocValues(
            LeafReader reader,
            Bits liveDocs,
            String fieldName,
            Map<String, Long> counts
    ) throws IOException {
        SortedDocValues dv = reader.getSortedDocValues(fieldName);
        if (dv == null) {
            return;
        }
        int docId;
        while ((docId = dv.nextDoc()) != SortedDocValues.NO_MORE_DOCS) {
            if (liveDocs != null && !liveDocs.get(docId)) {
                continue;
            }
            String value = dv.lookupOrd(dv.ordValue()).utf8ToString();
            if (!value.isBlank()) {
                counts.merge(value, 1L, Long::sum);
            }
        }
    }

    private List<FacetsResponse.FacetBucket> toSortedBuckets(Map<String, Long> counts) {
        return counts.entrySet().stream()
                .sorted(Comparator.<Map.Entry<String, Long>>comparingLong(Map.Entry::getValue).reversed()
                        .thenComparing(Map.Entry::getKey))
                .map(e -> new FacetsResponse.FacetBucket(e.getKey(), e.getValue()))
                .toList();
    }

    protected Query appendPrfTerms(Query baseTextQuery, List<String> prfTerms) {
        List<String> prfAscii = prfTerms.stream()
                .map(VietnameseTextNormalizer::stripDiacritics)
                .filter(s -> !s.isBlank())
                .distinct()
                .toList();

        Query prfQuery = new BoostQuery(
                buildMultiFieldQuery(prfTerms, prfAscii),
                PrfService.PRF_BETA
        );

        BooleanQuery.Builder combined = new BooleanQuery.Builder();
        combined.add(baseTextQuery, BooleanClause.Occur.SHOULD);
        combined.add(prfQuery, BooleanClause.Occur.SHOULD);
        combined.setMinimumNumberShouldMatch(1);
        return combined.build();
    }

    protected Query buildTextQueryWithSynonyms(
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms
    ) {
        Query originalQuery = buildMultiFieldQuery(queryTokens, asciiTokens);
        if (expandedSynonyms == null || expandedSynonyms.isEmpty()) {
            return originalQuery;
        }

        List<String> asciiSynonyms = expandedSynonyms.stream()
                .map(VietnameseTextNormalizer::stripDiacritics)
                .filter(s -> !s.isBlank())
                .distinct()
                .toList();

        Query synonymQuery = new BoostQuery(
                buildMultiFieldQuery(expandedSynonyms, asciiSynonyms),
                BOOST_SYNONYM
        );

        BooleanQuery.Builder combined = new BooleanQuery.Builder();
        combined.add(originalQuery, BooleanClause.Occur.SHOULD);
        combined.add(synonymQuery, BooleanClause.Occur.SHOULD);
        combined.setMinimumNumberShouldMatch(1);
        return combined.build();
    }

    protected Query buildMultiFieldQuery(List<String> queryTokens, List<String> asciiTokens) {
        if (queryTokens.isEmpty() && asciiTokens.isEmpty()) {
            return new MatchAllDocsQuery();
        }

        BooleanQuery.Builder root = new BooleanQuery.Builder();

        if (!queryTokens.isEmpty()) {
            root.add(buildFieldBoostQuery(LuceneSchema.TITLE, queryTokens, BOOST_TITLE), BooleanClause.Occur.SHOULD);
            root.add(buildFieldBoostQuery(LuceneSchema.INTRO, queryTokens, BOOST_INTRO), BooleanClause.Occur.SHOULD);
            root.add(buildFieldBoostQuery(LuceneSchema.CONTENT, queryTokens, BOOST_CONTENT), BooleanClause.Occur.SHOULD);
        }

        if (!asciiTokens.isEmpty()) {
            root.add(buildAsciiFieldBoostQuery(LuceneSchema.TITLE_ASCII, asciiTokens, BOOST_TITLE_ASCII), BooleanClause.Occur.SHOULD);
            root.add(buildAsciiFieldBoostQuery(LuceneSchema.INTRO_ASCII, asciiTokens, BOOST_INTRO_ASCII), BooleanClause.Occur.SHOULD);
            root.add(buildAsciiFieldBoostQuery(LuceneSchema.CONTENT_ASCII, asciiTokens, BOOST_CONTENT_ASCII), BooleanClause.Occur.SHOULD);
        }

        root.setMinimumNumberShouldMatch(1);
        return root.build();
    }

    protected Query buildAsciiFieldBoostQuery(String field, List<String> tokens, float boost) {
        BooleanQuery.Builder fieldQuery = new BooleanQuery.Builder();
        for (String token : tokens) {
            if (token == null || token.isBlank()) {
                continue;
            }
            String lower = token.toLowerCase(Locale.ROOT);
            if (lower.indexOf('_') >= 0) {
                String[] parts = lower.replace('_', ' ').trim().split("\\s+");
                if (parts.length == 1 && !parts[0].isBlank()) {
                    fieldQuery.add(new TermQuery(new Term(field, parts[0])), BooleanClause.Occur.SHOULD);
                } else if (parts.length > 1) {
                    PhraseQuery.Builder pq = new PhraseQuery.Builder();
                    for (String part : parts) {
                        if (!part.isBlank()) {
                            pq.add(new Term(field, part));
                        }
                    }
                    fieldQuery.add(pq.build(), BooleanClause.Occur.SHOULD);
                }
            } else {
                fieldQuery.add(new TermQuery(new Term(field, lower)), BooleanClause.Occur.SHOULD);
            }
        }
        return new BoostQuery(fieldQuery.build(), boost);
    }

    protected Query buildFieldBoostQuery(String field, List<String> tokens, float boost) {
        BooleanQuery.Builder fieldQuery = new BooleanQuery.Builder();
        for (String token : tokens) {
            if (token != null && !token.isBlank()) {
                fieldQuery.add(new TermQuery(new Term(field, token.toLowerCase(Locale.ROOT))), BooleanClause.Occur.SHOULD);
            }
        }
        return new BoostQuery(fieldQuery.build(), boost);
    }

    protected Query applyHubPreference(Query textQuery, boolean hasQueryTerms) {
        if (!hasQueryTerms) {
            return textQuery;
        }
        BooleanQuery.Builder ranked = new BooleanQuery.Builder();
        ranked.add(textQuery, BooleanClause.Occur.MUST);
        Query nonHubBonus = new BoostQuery(
                new ConstantScoreQuery(new TermQuery(new Term(LuceneSchema.IS_HUB, "false"))),
                BOOST_NON_HUB
        );
        ranked.add(nonHubBonus, BooleanClause.Occur.SHOULD);
        return ranked.build();
    }

    protected Query applyFilters(Query textQuery, String subdomain, String docType, String fromDate, String toDate) {
        boolean hasSubdomain = subdomain != null && !subdomain.isBlank();
        boolean hasDocType = docType != null && !docType.isBlank();
        Long fromMs = parseDateBound(fromDate, false);
        Long toMs = parseDateBound(toDate, true);
        boolean hasDateRange = fromMs != null || toMs != null;

        if (!hasSubdomain && !hasDocType && !hasDateRange) {
            return textQuery;
        }

        BooleanQuery.Builder filtered = new BooleanQuery.Builder();
        filtered.add(textQuery, BooleanClause.Occur.MUST);

        if (hasSubdomain) {
            filtered.add(
                    new TermQuery(new Term(LuceneSchema.SUBDOMAIN, subdomain.trim().toLowerCase(Locale.ROOT))),
                    BooleanClause.Occur.FILTER
            );
        }
        if (hasDocType) {
            filtered.add(
                    new TermQuery(new Term(LuceneSchema.DOC_TYPE, docType.trim().toLowerCase(Locale.ROOT))),
                    BooleanClause.Occur.FILTER
            );
        }
        if (hasDateRange) {
            long lower = fromMs != null ? fromMs : Long.MIN_VALUE;
            long upper = toMs != null ? toMs : Long.MAX_VALUE;
            filtered.add(LongPoint.newRangeQuery(LuceneSchema.PUBLISHED_AT, lower, upper), BooleanClause.Occur.FILTER);
        }

        return filtered.build();
    }

    private Long parseDateBound(String raw, boolean endOfDay) {
        if (raw == null || raw.isBlank()) {
            return null;
        }
        String trimmed = raw.trim();
        try {
            return Long.parseLong(trimmed);
        } catch (NumberFormatException ignored) {
            // Try ISO-8601 formats
        }
        try {
            return Instant.parse(trimmed).toEpochMilli();
        } catch (Exception ignored) {
            // Try ISO local date YYYY-MM-DD
        }
        try {
            LocalDate date = LocalDate.parse(trimmed);
            if (endOfDay) {
                return date.plusDays(1).atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli() - 1L;
            }
            return date.atStartOfDay(ZoneOffset.UTC).toInstant().toEpochMilli();
        } catch (Exception ex) {
            throw new IllegalArgumentException("Invalid date format (expected YYYY-MM-DD, ISO-8601, or epoch ms): " + raw);
        }
    }

    private List<String> filterStopwordsOrKeep(List<String> tokens) {
        if (tokens == null || tokens.isEmpty()) {
            return List.of();
        }
        List<String> filtered = tokens.stream()
                .filter(t -> t != null && !t.isBlank())
                .map(t -> t.toLowerCase(Locale.ROOT))
                .filter(t -> !VietnameseStopwords.isStopword(t))
                .toList();
        return filtered.isEmpty()
                ? tokens.stream().filter(t -> t != null && !t.isBlank()).map(t -> t.toLowerCase(Locale.ROOT)).toList()
                : filtered;
    }

    private List<String> collectHighlightTerms(
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms,
            List<String> prfTerms
    ) {
        Set<String> terms = new LinkedHashSet<>();
        terms.addAll(queryTokens);
        terms.addAll(asciiTokens);
        terms.addAll(expandedSynonyms);
        terms.addAll(prfTerms);
        return List.copyOf(terms);
    }

    private SearchResponse.SearchResultItem toResultItem(Document doc, float score, List<String> highlightTerms) {
        String titleRaw = doc.get(LuceneSchema.TITLE_RAW);
        String introRaw = doc.get(LuceneSchema.INTRO_RAW);
        String contentRaw = doc.get(LuceneSchema.CONTENT_RAW);
        String snippet = snippetHighlighter.buildSnippet(contentRaw, highlightTerms);
        String introSnippet = snippetHighlighter.buildSnippet(introRaw, highlightTerms);
        String titleHighlighted = snippetHighlighter.highlightFull(titleRaw, highlightTerms);

        return new SearchResponse.SearchResultItem(
                doc.get(LuceneSchema.DOC_ID),
                doc.get(LuceneSchema.URL),
                doc.get(LuceneSchema.SUBDOMAIN),
                doc.get(LuceneSchema.DOC_TYPE),
                titleRaw != null ? titleRaw : "",
                snippet,
                score,
                readStoredLong(doc, LuceneSchema.PUBLISHED_AT),
                readStoredLong(doc, LuceneSchema.CRAWLED_AT),
                Boolean.parseBoolean(doc.get(LuceneSchema.IS_SCANNED)),
                introSnippet,
                titleHighlighted
        );
    }

    private static Map<String, Float> createFieldBoosts() {
        Map<String, Float> boosts = new LinkedHashMap<>();
        boosts.put(LuceneSchema.TITLE, BOOST_TITLE);
        boosts.put(LuceneSchema.TITLE_ASCII, BOOST_TITLE_ASCII);
        boosts.put(LuceneSchema.INTRO, BOOST_INTRO);
        boosts.put(LuceneSchema.INTRO_ASCII, BOOST_INTRO_ASCII);
        boosts.put(LuceneSchema.CONTENT, BOOST_CONTENT);
        boosts.put(LuceneSchema.CONTENT_ASCII, BOOST_CONTENT_ASCII);
        return Collections.unmodifiableMap(boosts);
    }

    private Long readStoredLong(Document doc, String fieldName) {
        IndexableField field = doc.getField(fieldName);
        if (field == null || field.numericValue() == null) {
            return null;
        }
        return field.numericValue().longValue();
    }
}
