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
import org.apache.lucene.search.DisjunctionMaxQuery;
import org.apache.lucene.search.DocIdSetIterator;
import org.apache.lucene.search.IndexSearcher;
import org.apache.lucene.search.MatchAllDocsQuery;
import org.apache.lucene.search.MatchNoDocsQuery;
import org.apache.lucene.search.PhraseQuery;
import org.apache.lucene.search.Query;
import org.apache.lucene.search.ScoreDoc;
import org.apache.lucene.search.ScoreMode;
import org.apache.lucene.search.Scorer;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.TopDocs;
import org.apache.lucene.search.TopScoreDocCollectorManager;
import org.apache.lucene.search.Weight;
import org.apache.lucene.util.Bits;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.dto.FacetsResponse;
import vn.edu.hust.search.dto.SearchResponse;
import vn.edu.hust.search.dto.TokenizedQuery;
import vn.edu.hust.search.lucene.HubPenaltyQuery;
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
 * Core search service implementing:
 * - Term-level DisjunctionMaxQuery (eliminating 6-field additive double-counting)
 * - Smart minimumShouldMatch with automatic relaxed fallback (0 hits -> minShouldMatch=1)
 * - Phrase/proximity boosts (slop 1-2), unaccented bigram boosts, and exact quoted phrase "..."
 * - Scoped per-term synonym expansion (multi-word phrases preserved intact inside term DisMax)
 * - RM3-style PRF Pass 2 constrained with MUST on the original query (zero query drift)
 * - Multiplicative hub penalty via HubPenaltyQuery (sound Block-Max WAND upper bound)
 */
@Service
public class SearchService {

    public record RankingParams(
            float titleBoost,
            float titleAsciiBoost,
            float introBoost,
            float introAsciiBoost,
            float contentBoost,
            float contentAsciiBoost,
            float tieBreaker,
            float synonymBoost,
            float fullPhraseBoost,
            float bigramBoost,
            float asciiBigramBoost,
            float compoundFallbackBoost,
            float hubFactor,
            float prfBeta,
            float minShouldRatio
    ) {
        public static final RankingParams DEFAULT = new RankingParams(
                3.0f, 1.2f, 1.8f, 0.7f, 1.0f, 0.4f,
                0.15f,
                0.38f,
                0.35f,
                0.14f,
                0.08f,
                0.38f,
                0.15f,
                PrfService.PRF_BETA,
                0.35f
        );
    }

    public static final int MAX_QUERY_TERMS = 24;
    public static final int MAX_QUOTED_PHRASES = 6;
    public static final int MAX_TOKENS_PER_PHRASE = 16;
    public static final int MAX_BIGRAMS = 12;
    public static final int MAX_PHRASE_SYN_BOOSTS = 4;
    public static final int MAX_TOTAL_CLAUSES = 768;
    private static final int MAX_HIGHLIGHT_TERMS = 32;
    private static final int MAX_FALLBACK_SYLLABLES = 6;

    public record ParsedQuery(List<String> quotedPhrases, String unquotedText) {
    }

    /**
     * Unambiguous extra unaccented function words used only at query time to avoid
     * matching nearly every Vietnamese document on diacritic-free queries.
     * Deliberately excludes content-bearing collisions such as "doi", "so", "moi", "nam",
     * "hoc", "ban", "nhat", "giua", "van", "du", "chi", "bang", "ngay".
     */
    private static final Set<String> EXTRA_ASCII_QUERY_STOPWORDS = Set.of(
            "nhieu", "neu", "khac", "rang", "luon", "deu", "nua", "vua", "ay", "o", "truoc"
    );

    private static final float BOOST_TITLE = 3.0f;
    private static final float BOOST_TITLE_ASCII = 1.2f;
    private static final float BOOST_INTRO = 1.8f;
    private static final float BOOST_INTRO_ASCII = 0.7f;
    private static final float BOOST_CONTENT = 1.0f;
    private static final float BOOST_CONTENT_ASCII = 0.4f;
    private static final Map<String, Float> FIELD_BOOSTS = createFieldBoosts();

    private final LuceneIndexService indexService;
    private final CrawlerNlpClient crawlerNlpClient;
    private final SnippetHighlighter snippetHighlighter;
    private final SynonymService synonymService;
    private final PrfService prfService;
    private final RankingParams params;

    @Autowired
    public SearchService(
            LuceneIndexService indexService,
            CrawlerNlpClient crawlerNlpClient,
            SnippetHighlighter snippetHighlighter,
            SynonymService synonymService,
            PrfService prfService
    ) {
        this(indexService, crawlerNlpClient, snippetHighlighter, synonymService, prfService, RankingParams.DEFAULT);
    }

    public SearchService(
            LuceneIndexService indexService,
            CrawlerNlpClient crawlerNlpClient,
            SnippetHighlighter snippetHighlighter,
            SynonymService synonymService,
            PrfService prfService,
            RankingParams params
    ) {
        this.indexService = indexService;
        this.crawlerNlpClient = crawlerNlpClient;
        this.snippetHighlighter = snippetHighlighter;
        this.synonymService = synonymService;
        this.prfService = prfService;
        this.params = params != null ? params : RankingParams.DEFAULT;
    }

    public RankingParams getRankingParams() {
        return params;
    }

    private record PreparedQuery(
            ParsedQuery parsed,
            List<TokenizedQuery> phraseTokenized,
            TokenizedQuery tokenized,
            List<String> rawUnquotedTokens,
            List<String> rawUnquotedAscii,
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> debugQueryTokens,
            List<String> debugAsciiTokens,
            List<String> expandedSynonyms,
            boolean hasQuotedInput,
            boolean hasQuotedPhrases,
            boolean hasUnquotedTerms,
            boolean hasQueryTerms
    ) {
        Query buildBaseTextQuery(SearchService service, boolean useSynonyms, boolean relaxedFallback) {
            return service.buildFullTextQuery(
                    phraseTokenized, rawUnquotedTokens, rawUnquotedAscii, queryTokens, asciiTokens,
                    useSynonyms, relaxedFallback, hasQuotedInput
            );
        }

        int activeConceptCount() {
            return Math.min(MAX_QUERY_TERMS, Math.max(queryTokens.size(), asciiTokens.size()));
        }
    }

    private PreparedQuery prepareQuery(String q, boolean useSynonyms) {
        ParsedQuery parsed = parseQuotedPhrases(q);
        List<TokenizedQuery> phraseTokenized = new ArrayList<>(parsed.quotedPhrases().size());
        for (String phrase : parsed.quotedPhrases()) {
            TokenizedQuery pt = crawlerNlpClient.tokenize(phrase);
            if (!pt.tokens().isEmpty() || !pt.asciiTokens().isEmpty()) {
                phraseTokenized.add(pt);
            }
        }

        TokenizedQuery tokenized = parsed.unquotedText().isBlank()
                ? (phraseTokenized.isEmpty()
                    ? new TokenizedQuery("", "", List.of(), List.of(), false)
                    : crawlerNlpClient.tokenize(q))
                : crawlerNlpClient.tokenize(parsed.unquotedText());

        List<String> rawUnquotedTokens = parsed.unquotedText().isBlank()
                ? List.of()
                : lowercaseNonBlank(tokenized.tokens());
        List<String> rawUnquotedAscii = parsed.unquotedText().isBlank()
                ? List.of()
                : lowercaseNonBlank(tokenized.asciiTokens());

        List<String> queryTokens = filterStopwordsOrKeep(rawUnquotedTokens, false);
        List<String> asciiTokens = filterStopwordsOrKeep(rawUnquotedAscii, true);

        // Preserve debug display strings aligned with full query
        List<String> debugQueryTokens = new ArrayList<>(queryTokens);
        List<String> debugAsciiTokens = new ArrayList<>(asciiTokens);
        if (parsed.unquotedText().isBlank() && !phraseTokenized.isEmpty()) {
            debugQueryTokens = filterStopwordsOrKeep(lowercaseNonBlank(tokenized.tokens()), false);
            debugAsciiTokens = filterStopwordsOrKeep(lowercaseNonBlank(tokenized.asciiTokens()), true);
        }

        List<String> expandedSynonyms = (useSynonyms && !debugQueryTokens.isEmpty())
                ? synonymService.expandSynonyms(debugQueryTokens)
                : List.of();

        boolean hasQuotedInput = !parsed.quotedPhrases().isEmpty();
        boolean hasQuotedPhrases = !phraseTokenized.isEmpty();
        boolean hasUnquotedTerms = !queryTokens.isEmpty() || !asciiTokens.isEmpty();
        boolean hasQueryTerms = hasQuotedInput || hasQuotedPhrases || hasUnquotedTerms;

        return new PreparedQuery(
                parsed,
                phraseTokenized,
                tokenized,
                rawUnquotedTokens,
                rawUnquotedAscii,
                queryTokens,
                asciiTokens,
                debugQueryTokens,
                debugAsciiTokens,
                expandedSynonyms,
                hasQuotedInput,
                hasQuotedPhrases,
                hasUnquotedTerms,
                hasQueryTerms
        );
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

        PreparedQuery prepared = prepareQuery(q, useSynonyms);

        Query strictBaseTextQuery = prepared.buildBaseTextQuery(this, useSynonyms, false);
        Query strictRankedPass1 = applyHubPreference(strictBaseTextQuery, prepared.hasQueryTerms());
        Query strictPass1Query = applyFilters(strictRankedPass1, subdomain, docType, fromDate, toDate);

        boolean runPrf = usePrf && (prepared.hasQuotedPhrases() || prepared.hasUnquotedTerms());
        int safeK = prfService.clampK(prfK);
        int safeM = prfService.clampM(prfM);

        List<String> finalHighlightSeedTokens = prepared.debugQueryTokens();
        List<String> finalHighlightSeedAscii = prepared.debugAsciiTokens();
        if (prepared.hasQuotedPhrases() && prepared.hasUnquotedTerms()) {
            List<String> mergedTok = new ArrayList<>(prepared.debugQueryTokens());
            List<String> mergedAsc = new ArrayList<>(prepared.debugAsciiTokens());
            for (TokenizedQuery pt : prepared.phraseTokenized()) {
                mergedTok.addAll(filterStopwordsOrKeep(lowercaseNonBlank(pt.tokens()), false));
                mergedAsc.addAll(filterStopwordsOrKeep(lowercaseNonBlank(pt.asciiTokens()), true));
            }
            finalHighlightSeedTokens = mergedTok;
            finalHighlightSeedAscii = mergedAsc;
        }
        final List<String> hlTokens = finalHighlightSeedTokens;
        final List<String> hlAscii = finalHighlightSeedAscii;
        final boolean anyFallback = prepared.tokenized().fallback()
                || prepared.phraseTokenized().stream().anyMatch(TokenizedQuery::fallback);

        return indexService.executeWithSearcher(searcher -> {
            int fetchCount = Math.max(1, (safePage + 1) * safeSize);
            int pass1Fetch = runPrf ? Math.max(safeK, fetchCount) : fetchCount;

            Query activeBaseTextQuery = strictBaseTextQuery;
            Query activePass1Query = strictPass1Query;
            TopDocs pass1Docs = searchExactHits(searcher, activePass1Query, pass1Fetch);

            // Automatic relaxed fallback when strict minimumShouldMatch yields 0 hits
            int activeConceptCount = prepared.activeConceptCount();
            if (pass1Docs.totalHits.value() == 0 && prepared.hasUnquotedTerms()
                    && computeMinShouldMatch(activeConceptCount) > 1) {
                activeBaseTextQuery = prepared.buildBaseTextQuery(this, useSynonyms, true);
                Query relaxedRanked = applyHubPreference(activeBaseTextQuery, prepared.hasQueryTerms());
                activePass1Query = applyFilters(relaxedRanked, subdomain, docType, fromDate, toDate);
                pass1Docs = searchExactHits(searcher, activePass1Query, pass1Fetch);
            }

            List<String> prfTerms = List.of();
            TopDocs finalTopDocs;

            if (runPrf) {
                List<PrfService.WeightedTerm> weightedPrf = List.of();
                if (pass1Docs.scoreDocs.length > 0) {
                    weightedPrf = prfService.extractWeightedExpansionTerms(
                            searcher.getIndexReader(),
                            pass1Docs.scoreDocs,
                            safeK,
                            safeM,
                            hlTokens,
                            hlAscii,
                            prepared.expandedSynonyms()
                    );
                }
                if (!weightedPrf.isEmpty()) {
                    prfTerms = weightedPrf.stream().map(PrfService.WeightedTerm::term).toList();
                    Query pass2TextQuery = appendWeightedPrfTerms(activeBaseTextQuery, weightedPrf);
                    Query rankedPass2 = applyHubPreference(pass2TextQuery, prepared.hasQueryTerms());
                    Query pass2Query = applyFilters(rankedPass2, subdomain, docType, fromDate, toDate);
                    finalTopDocs = searchExactHits(searcher, pass2Query, fetchCount);
                } else {
                    finalTopDocs = pass1Docs;
                }
            } else {
                finalTopDocs = pass1Docs;
            }

            List<String> highlightTerms = collectHighlightTerms(hlTokens, hlAscii, prepared.expandedSynonyms(), prfTerms);
            long totalHits = finalTopDocs.totalHits.value();

            int startIdx = safePage * safeSize;
            int endIdx = Math.min(finalTopDocs.scoreDocs.length, startIdx + safeSize);

            List<SearchResponse.SearchResultItem> items = new ArrayList<>(Math.max(0, endIdx - startIdx));
            StoredFields storedFields = searcher.getIndexReader().storedFields();
            for (int i = startIdx; i < endIdx; i++) {
                ScoreDoc scoreDoc = finalTopDocs.scoreDocs[i];
                Document doc = storedFields.document(scoreDoc.doc);
                items.add(toResultItem(doc, scoreDoc.score, highlightTerms));
            }

            long tookMs = (System.nanoTime() - startNanos) / 1_000_000L;
            SearchResponse.SearchDebugInfo debugInfo = debug
                    ? new SearchResponse.SearchDebugInfo(
                    prepared.tokenized().segmented(),
                    prepared.tokenized().ascii(),
                    prepared.expandedSynonyms(),
                    prfTerms,
                    anyFallback,
                    FIELD_BOOSTS
            )
                    : null;

            return new SearchResponse(totalHits, safePage, safeSize, tookMs, items, debugInfo);
        });
    }

    private static TopDocs searchExactHits(IndexSearcher searcher, Query query, int fetchCount) throws IOException {
        return searcher.search(query, new TopScoreDocCollectorManager(fetchCount, Integer.MAX_VALUE));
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

    public FacetsResponse getFacets(
            String q,
            String subdomain,
            String docType,
            String fromDate,
            String toDate,
            boolean useSynonyms
    ) {
        boolean hasQuery = q != null && !q.isBlank();
        boolean hasSubdomain = subdomain != null && !subdomain.isBlank();
        boolean hasDocType = docType != null && !docType.isBlank();
        boolean hasFromDate = fromDate != null && !fromDate.isBlank();
        boolean hasToDate = toDate != null && !toDate.isBlank();

        if (!hasQuery && !hasSubdomain && !hasDocType && !hasFromDate && !hasToDate) {
            return getFacets();
        }

        // Validate date parameters eagerly so invalid dates still return HTTP 400.
        parseDateBound(fromDate, false);
        parseDateBound(toDate, true);

        final PreparedQuery prepared = hasQuery ? prepareQuery(q, useSynonyms) : null;
        final Query strictBaseTextQuery = prepared != null
                ? prepared.buildBaseTextQuery(this, useSynonyms, false)
                : new MatchAllDocsQuery();

        return indexService.executeWithSearcher(searcher -> {
            Query activeBaseTextQuery = strictBaseTextQuery;

            if (prepared != null && prepared.hasUnquotedTerms()
                    && computeMinShouldMatch(prepared.activeConceptCount()) > 1) {
                Query strictFiltered = applyFilters(strictBaseTextQuery, subdomain, docType, fromDate, toDate);
                TopDocs probe = searcher.search(strictFiltered, 1);
                if (probe.totalHits.value() == 0) {
                    activeBaseTextQuery = prepared.buildBaseTextQuery(this, useSynonyms, true);
                }
            }

            Map<String, Long> subdomainCounts = new HashMap<>();
            Map<String, Long> docTypeCounts = new HashMap<>();

            if (!hasSubdomain && !hasDocType) {
                Query combinedQuery = applyFilters(activeBaseTextQuery, null, null, fromDate, toDate);
                accumulateMatchingDocValues(searcher, combinedQuery, subdomainCounts, docTypeCounts);
            } else {
                Query subdomainFacetQuery = applyFilters(activeBaseTextQuery, null, docType, fromDate, toDate);
                accumulateMatchingDocValues(searcher, subdomainFacetQuery, subdomainCounts, null);

                Query docTypeFacetQuery = applyFilters(activeBaseTextQuery, subdomain, null, fromDate, toDate);
                accumulateMatchingDocValues(searcher, docTypeFacetQuery, null, docTypeCounts);
            }

            return new FacetsResponse(
                    toSortedBuckets(subdomainCounts),
                    toSortedBuckets(docTypeCounts)
            );
        });
    }

    /**
     * Parses balanced double-quoted phrases ("...") from raw user input.
     * Unclosed quotes are stripped safely and treated as normal unquoted query text.
     */
    public static ParsedQuery parseQuotedPhrases(String rawQuery) {
        if (rawQuery == null || rawQuery.isBlank()) {
            return new ParsedQuery(List.of(), "");
        }
        String normalized = VietnameseTextNormalizer.normalizeNfc(rawQuery);
        List<String> phrases = new ArrayList<>();
        StringBuilder unquoted = new StringBuilder(normalized.length());

        int i = 0;
        int len = normalized.length();
        while (i < len) {
            char c = normalized.charAt(i);
            if (c == '"') {
                int close = normalized.indexOf('"', i + 1);
                if (close > i) {
                    String inner = normalized.substring(i + 1, close).trim();
                    if (!inner.isEmpty() && phrases.size() < MAX_QUOTED_PHRASES) {
                        phrases.add(inner);
                    }
                    unquoted.append(' ');
                    i = close + 1;
                    continue;
                }
                // Unclosed quote: ignore quote mark and keep remaining text
                unquoted.append(' ');
                i++;
                continue;
            }
            unquoted.append(c);
            i++;
        }

        String remaining = unquoted.toString().replaceAll("\\s+", " ").trim();
        return new ParsedQuery(List.copyOf(phrases), remaining);
    }

    protected int computeMinShouldMatch(int termCount) {
        if (termCount <= 1) {
            return 1;
        }
        if (termCount == 2) {
            return 2;
        }
        return Math.max(2, (int) Math.ceil(termCount * params.minShouldRatio()));
    }

    protected Query buildFullTextQuery(
            List<TokenizedQuery> phraseTokenized,
            List<String> rawUnquotedTokens,
            List<String> rawUnquotedAscii,
            List<String> queryTokens,
            List<String> asciiTokens,
            boolean useSynonyms,
            boolean relaxedFallback
    ) {
        return buildFullTextQuery(
                phraseTokenized, rawUnquotedTokens, rawUnquotedAscii, queryTokens, asciiTokens,
                useSynonyms, relaxedFallback, !phraseTokenized.isEmpty()
        );
    }

    protected Query buildFullTextQuery(
            List<TokenizedQuery> phraseTokenized,
            List<String> rawUnquotedTokens,
            List<String> rawUnquotedAscii,
            List<String> queryTokens,
            List<String> asciiTokens,
            boolean useSynonyms,
            boolean relaxedFallback,
            boolean hasQuotedInput
    ) {
        int remainingBudget = MAX_TOTAL_CLAUSES - 32; // reserve headroom for filters/wrappers
        List<Query> requiredQuoted = new ArrayList<>();
        int phraseLimit = Math.min(MAX_QUOTED_PHRASES, phraseTokenized.size());
        for (int i = 0; i < phraseLimit; i++) {
            TokenizedQuery pt = phraseTokenized.get(i);
            List<String> pTok = limitList(lowercaseNonBlank(pt.tokens()), MAX_TOKENS_PER_PHRASE);
            List<String> pAsc = limitList(lowercaseNonBlank(pt.asciiTokens()), MAX_TOKENS_PER_PHRASE);
            boolean phraseAsciiOnly = isDiacriticFreeQuery(pTok, pAsc);
            Query pq = buildPhraseDisMax(pTok, pAsc, 0, phraseAsciiOnly);
            if (pq != null) {
                int cost = countNestedClauses(pq);
                if (cost <= remainingBudget) {
                    requiredQuoted.add(pq);
                    remainingBudget -= cost;
                }
            }
        }

        boolean hasUnquoted = !queryTokens.isEmpty() || !asciiTokens.isEmpty();
        if (requiredQuoted.isEmpty() && !hasUnquoted) {
            return hasQuotedInput ? new MatchNoDocsQuery() : new MatchAllDocsQuery();
        }

        Query unquotedQuery = hasUnquoted
                ? buildUnquotedQuery(rawUnquotedTokens, rawUnquotedAscii, queryTokens, asciiTokens,
                        useSynonyms, relaxedFallback, remainingBudget)
                : null;

        if (requiredQuoted.isEmpty()) {
            return unquotedQuery;
        }

        BooleanQuery.Builder root = new BooleanQuery.Builder();
        for (Query q : requiredQuoted) {
            root.add(q, BooleanClause.Occur.MUST);
        }
        if (unquotedQuery != null && !(unquotedQuery instanceof MatchNoDocsQuery)) {
            root.add(unquotedQuery, BooleanClause.Occur.MUST);
        }
        return root.build();
    }

    protected Query buildUnquotedQuery(
            List<String> rawTokens,
            List<String> rawAsciiTokens,
            List<String> queryTokens,
            List<String> asciiTokens,
            boolean useSynonyms,
            boolean relaxedFallback
    ) {
        return buildUnquotedQuery(rawTokens, rawAsciiTokens, queryTokens, asciiTokens,
                useSynonyms, relaxedFallback, MAX_TOTAL_CLAUSES - 32);
    }

    private Query buildUnquotedQuery(
            List<String> rawTokens,
            List<String> rawAsciiTokens,
            List<String> queryTokens,
            List<String> asciiTokens,
            boolean useSynonyms,
            boolean relaxedFallback,
            int maxClauseBudget
    ) {
        int[] budget = {Math.max(16, maxClauseBudget)};
        // For purely diacritic-free queries, route solely to *_ascii fields with full
        // title/intro/content weights so unaccented scanned PDFs do not gain an artificial
        // 2.5x boost over properly accented Vietnamese documents.
        boolean asciiOnly = isDiacriticFreeQuery(queryTokens, asciiTokens);
        List<Query> termUnits = buildTermDisMaxUnits(queryTokens, asciiTokens, useSynonyms, asciiOnly, budget);
        if (termUnits.isEmpty()) {
            return new MatchNoDocsQuery();
        }

        int minShould = relaxedFallback ? 1 : computeMinShouldMatch(termUnits.size());
        BooleanQuery.Builder requiredTerms = new BooleanQuery.Builder();
        for (Query unit : termUnits) {
            requiredTerms.add(unit, BooleanClause.Occur.SHOULD);
        }
        requiredTerms.setMinimumNumberShouldMatch(Math.min(termUnits.size(), Math.max(1, minShould)));

        List<Query> boostClauses = new ArrayList<>();

        // Reserve budget for optional boosts while never risking TooManyNestedClauses (1024).
        List<String> cappedRaw = limitList(rawTokens, MAX_TOKENS_PER_PHRASE);
        List<String> cappedRawAsc = limitList(rawAsciiTokens, MAX_TOKENS_PER_PHRASE);

        // Full phrase proximity boost (slop = 2)
        if ((cappedRaw.size() >= 2 || cappedRawAsc.size() >= 2) && budget[0] >= 12) {
            Query fullPhrase = buildPhraseDisMax(cappedRaw, cappedRawAsc, 2, asciiOnly);
            if (fullPhrase != null) {
                int cost = countNestedClauses(fullPhrase);
                if (cost + 2 <= budget[0]) {
                    boostClauses.add(new BoostQuery(fullPhrase, params.fullPhraseBoost()));
                    budget[0] -= cost;
                }
            }
        }

        // Sliding bigram proximity boosts (accented queries only; unaccented queries use ascii bigrams below)
        List<String> cappedQuery = limitList(queryTokens, MAX_QUERY_TERMS);
        if (!asciiOnly && cappedQuery.size() >= 2 && budget[0] >= 8) {
            Set<String> seenBigrams = new LinkedHashSet<>();
            for (int i = 0; i < cappedQuery.size() - 1 && seenBigrams.size() < MAX_BIGRAMS; i++) {
                String t1 = cappedQuery.get(i);
                String t2 = cappedQuery.get(i + 1);
                if (!seenBigrams.add(t1 + "\0" + t2)) {
                    continue;
                }
                Query bigramDisMax = buildAccentedPhraseDisMax(List.of(t1, t2), 1);
                if (bigramDisMax != null) {
                    int cost = countNestedClauses(bigramDisMax);
                    if (cost + 2 > budget[0]) {
                        break;
                    }
                    boostClauses.add(new BoostQuery(bigramDisMax, params.bigramBoost()));
                    budget[0] -= cost;
                }
            }
        }

        // Unaccented / split-syllable exact bigrams on *_ascii (slop=0 and slop=1)
        if (cappedRawAsc.size() >= 2 && budget[0] >= 8) {
            List<String> expandedAsciiWords = flattenAsciiWordsWithStopwordGaps(cappedRawAsc);
            List<String[]> asciiBigrams = extractNonStopwordBigrams(expandedAsciiWords);
            Set<String> seenAsc = new LinkedHashSet<>();
            for (String[] bg : asciiBigrams) {
                if (seenAsc.size() >= MAX_BIGRAMS) {
                    break;
                }
                if (!seenAsc.add(bg[0] + "\0" + bg[1] + "\0" + bg[2])) {
                    continue;
                }
                Query exactBg = buildAsciiExactBigramDisMax(bg[0], bg[1], Integer.parseInt(bg[2]), asciiOnly);
                if (exactBg != null) {
                    int cost = countNestedClauses(exactBg);
                    if (cost + 2 > budget[0]) {
                        break;
                    }
                    boostClauses.add(new BoostQuery(exactBg, params.asciiBigramBoost()));
                    budget[0] -= cost;
                }
            }
        }

        // Multi-word synonym rules (e.g., "đại_học bách_khoa hà_nội" => "bkhn", "hust") as pure boost
        if (useSynonyms && budget[0] >= 12) {
            List<List<String>> phraseSyns = synonymService.expandMatchedPhraseSynonyms(cappedQuery);
            int added = 0;
            for (List<String> targetPhrase : phraseSyns) {
                if (added >= MAX_PHRASE_SYN_BOOSTS) {
                    break;
                }
                Query synQuery = buildSynonymPhraseDisMax(targetPhrase, 1);
                if (synQuery != null) {
                    int cost = countNestedClauses(synQuery);
                    if (cost + 2 > budget[0]) {
                        break;
                    }
                    boostClauses.add(new BoostQuery(synQuery, params.synonymBoost()));
                    budget[0] -= cost;
                    added++;
                }
            }
        }

        if (boostClauses.isEmpty()) {
            return requiredTerms.build();
        }

        BooleanQuery.Builder combined = new BooleanQuery.Builder();
        combined.add(requiredTerms.build(), BooleanClause.Occur.MUST);
        for (Query boost : boostClauses) {
            combined.add(boost, BooleanClause.Occur.SHOULD);
        }
        return combined.build();
    }

    private List<Query> buildTermDisMaxUnits(
            List<String> queryTokens,
            List<String> asciiTokens,
            boolean useSynonyms,
            boolean asciiOnly,
            int[] budget
    ) {
        List<String[]> dedupedConcepts = deduplicateConcepts(queryTokens, asciiTokens, MAX_QUERY_TERMS);
        if (dedupedConcepts.isEmpty()) {
            return List.of();
        }

        // Reserve room for core field clauses across all concepts before spending on optional fallbacks/synonyms.
        int corePerConcept = asciiOnly ? 3 : 6;
        int coreReserve = dedupedConcepts.size() * corePerConcept + 4;
        int optionalBudget = Math.max(0, budget[0] - coreReserve);
        List<Query> units = new ArrayList<>(dedupedConcepts.size());
        int used = 0;
        for (String[] pair : dedupedConcepts) {
            int remainingOptional = Math.max(0, optionalBudget);
            Query unit = buildSingleConceptDisMax(pair[0], pair[1], useSynonyms, remainingOptional, asciiOnly);
            if (unit != null) {
                int cost = countNestedClauses(unit);
                if (used + cost > budget[0] && !units.isEmpty()) {
                    break;
                }
                int coreUsed = Math.min(cost, asciiOnly ? (pair[1] != null ? 3 : 0) : ((pair[0] != null ? 3 : 0) + (pair[1] != null ? 3 : 0)));
                int optUsed = Math.max(0, cost - coreUsed);
                optionalBudget = Math.max(0, optionalBudget - optUsed);
                units.add(unit);
                used += cost;
            }
        }
        budget[0] = Math.max(0, budget[0] - used);
        return units;
    }

    private List<String[]> deduplicateConcepts(List<String> queryTokens, List<String> asciiTokens, int limit) {
        List<String[]> result = new ArrayList<>();
        Set<String> seen = new LinkedHashSet<>();
        boolean aligned = queryTokens.size() == asciiTokens.size();

        if (aligned) {
            for (int i = 0; i < queryTokens.size() && result.size() < limit; i++) {
                String tok = queryTokens.get(i);
                String asc = asciiTokens.get(i);
                if (seen.add(tok + "\0" + asc)) {
                    result.add(new String[]{tok, asc});
                }
            }
        } else {
            for (String tok : queryTokens) {
                if (result.size() >= limit) {
                    break;
                }
                String asc = VietnameseTextNormalizer.stripDiacritics(tok);
                if (seen.add(tok + "\0" + asc)) {
                    result.add(new String[]{tok, asc});
                }
            }
            if (result.isEmpty()) {
                for (String asc : asciiTokens) {
                    if (result.size() >= limit) {
                        break;
                    }
                    if (seen.add("\0" + asc)) {
                        result.add(new String[]{null, asc});
                    }
                }
            }
        }
        return result;
    }

    private Query buildSingleConceptDisMax(String tok, String ascTok, boolean useSynonyms, int optionalBudget, boolean asciiOnly) {
        List<Query> clauses = new ArrayList<>(8);
        int optLeft = Math.max(0, optionalBudget);
        String effectiveAsc = (ascTok != null && !ascTok.isBlank())
                ? ascTok
                : (tok != null && !tok.isBlank() ? VietnameseTextNormalizer.stripDiacritics(tok) : null);

        if (!asciiOnly && tok != null && !tok.isBlank() && !VietnameseStopwords.isStopword(tok)) {
            clauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.TITLE, tok)), params.titleBoost()));
            clauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.INTRO, tok)), params.introBoost()));
            clauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.CONTENT, tok)), params.contentBoost()));
        }

        if (effectiveAsc != null && !effectiveAsc.isBlank()) {
            float tBoost = asciiOnly ? params.titleBoost() : params.titleAsciiBoost();
            float iBoost = asciiOnly ? params.introBoost() : params.introAsciiBoost();
            float cBoost = asciiOnly ? params.contentBoost() : params.contentAsciiBoost();
            addAsciiUnitClause(clauses, LuceneSchema.TITLE_ASCII, effectiveAsc, tBoost);
            addAsciiUnitClause(clauses, LuceneSchema.INTRO_ASCII, effectiveAsc, iBoost);
            addAsciiUnitClause(clauses, LuceneSchema.CONTENT_ASCII, effectiveAsc, cBoost);

            // General Vietnamese PyVi over-segmentation fallback:
            // for 3+ syllable compound tokens (e.g. "khoa_học_sinh_viên"), allow all constituent
            // syllables in the same *_ascii field at reduced boost strictly below *_ascii boosts.
            String[] parts = splitUnderscoreParts(effectiveAsc);
            if (parts.length >= 3 && parts.length <= MAX_FALLBACK_SYLLABLES && optLeft >= 12) {
                int before = clauses.size();
                addAllSyllablesFallback(clauses, LuceneSchema.TITLE_ASCII, parts, params.titleBoost() * params.compoundFallbackBoost());
                addAllSyllablesFallback(clauses, LuceneSchema.INTRO_ASCII, parts, params.introBoost() * params.compoundFallbackBoost());
                addAllSyllablesFallback(clauses, LuceneSchema.CONTENT_ASCII, parts, params.contentBoost() * params.compoundFallbackBoost());
                for (int i = before; i < clauses.size(); i++) {
                    optLeft -= countNestedClauses(clauses.get(i));
                }
            }
        }

        // Scoped per-term synonyms INSIDE this term's DisjunctionMaxQuery (prevents drift!)
        if (useSynonyms && tok != null && !tok.isBlank() && !VietnameseStopwords.isStopword(tok) && optLeft >= 8) {
            List<List<String>> synPhrases = synonymService.expandTermSynonyms(tok);
            for (List<String> synPhrase : synPhrases) {
                Query synQuery = buildSynonymPhraseDisMax(synPhrase, 1);
                if (synQuery != null) {
                    int cost = countNestedClauses(synQuery);
                    if (cost > optLeft) {
                        break;
                    }
                    clauses.add(new BoostQuery(synQuery, params.synonymBoost()));
                    optLeft -= cost;
                }
            }
        }

        if (clauses.isEmpty()) {
            return null;
        }
        return new DisjunctionMaxQuery(clauses, params.tieBreaker());
    }

    private void addAsciiUnitClause(List<Query> clauses, String field, String ascTok, float boost) {
        Query q = buildPositionAlignedPhraseQuery(field, List.of(ascTok), 0, true);
        if (q != null) {
            clauses.add(new BoostQuery(q, boost));
        }
    }

    private void addAllSyllablesFallback(List<Query> clauses, String field, String[] parts, float boost) {
        List<String> kept = new ArrayList<>(parts.length);
        for (String p : parts) {
            if (!p.isBlank() && !isStopwordForAscii(p)) {
                kept.add(p);
            }
        }
        if (kept.size() < 2) {
            return;
        }
        BooleanQuery.Builder allParts = new BooleanQuery.Builder();
        for (String p : kept) {
            allParts.add(new TermQuery(new Term(field, p)), BooleanClause.Occur.MUST);
        }
        clauses.add(new BoostQuery(allParts.build(), boost));
    }

    private Query buildSynonymPhraseDisMax(List<String> synTokens, int slop) {
        if (synTokens == null || synTokens.isEmpty()) {
            return null;
        }
        List<String> ascTokens = synTokens.stream()
                .map(VietnameseTextNormalizer::stripDiacritics)
                .filter(s -> !s.isBlank())
                .toList();
        return buildPhraseDisMax(synTokens, ascTokens, slop, isDiacriticFreeQuery(synTokens, ascTokens));
    }

    private Query buildPhraseDisMax(List<String> tokens, List<String> asciiTokens, int slop, boolean asciiOnly) {
        List<Query> fieldQueries = new ArrayList<>(6);
        if (!asciiOnly && tokens != null && !tokens.isEmpty()) {
            addPhraseIfPresent(fieldQueries, LuceneSchema.TITLE, tokens, slop, false, params.titleBoost());
            addPhraseIfPresent(fieldQueries, LuceneSchema.INTRO, tokens, slop, false, params.introBoost());
            addPhraseIfPresent(fieldQueries, LuceneSchema.CONTENT, tokens, slop, false, params.contentBoost());
        }
        if (asciiTokens != null && !asciiTokens.isEmpty()) {
            float tBoost = asciiOnly ? params.titleBoost() : params.titleAsciiBoost();
            float iBoost = asciiOnly ? params.introBoost() : params.introAsciiBoost();
            float cBoost = asciiOnly ? params.contentBoost() : params.contentAsciiBoost();
            addPhraseIfPresent(fieldQueries, LuceneSchema.TITLE_ASCII, asciiTokens, slop, true, tBoost);
            addPhraseIfPresent(fieldQueries, LuceneSchema.INTRO_ASCII, asciiTokens, slop, true, iBoost);
            addPhraseIfPresent(fieldQueries, LuceneSchema.CONTENT_ASCII, asciiTokens, slop, true, cBoost);
        }
        if (fieldQueries.isEmpty()) {
            return null;
        }
        return new DisjunctionMaxQuery(fieldQueries, params.tieBreaker());
    }

    static boolean isDiacriticFreeQuery(List<String> tokens, List<String> asciiTokens) {
        if (tokens == null || tokens.isEmpty()) {
            return true;
        }
        for (int i = 0; i < tokens.size(); i++) {
            String tok = tokens.get(i);
            if (tok == null || tok.isBlank()) {
                continue;
            }
            String asc = (asciiTokens != null && i < asciiTokens.size() && asciiTokens.get(i) != null && !asciiTokens.get(i).isBlank())
                    ? asciiTokens.get(i)
                    : VietnameseTextNormalizer.stripDiacritics(tok);
            if (!tok.equalsIgnoreCase(asc)) {
                return false;
            }
        }
        return true;
    }

    private Query buildAccentedPhraseDisMax(List<String> tokens, int slop) {
        List<Query> fieldQueries = new ArrayList<>(3);
        addPhraseIfPresent(fieldQueries, LuceneSchema.TITLE, tokens, slop, false, params.titleBoost());
        addPhraseIfPresent(fieldQueries, LuceneSchema.INTRO, tokens, slop, false, params.introBoost());
        addPhraseIfPresent(fieldQueries, LuceneSchema.CONTENT, tokens, slop, false, params.contentBoost());
        if (fieldQueries.isEmpty()) {
            return null;
        }
        return new DisjunctionMaxQuery(fieldQueries, params.tieBreaker());
    }

    private Query buildAsciiExactBigramDisMax(String t1, String t2, int posDelta, boolean asciiOnly) {
        int slop = Math.max(0, posDelta - 1);
        float tBoost = asciiOnly ? params.titleBoost() : params.titleAsciiBoost();
        float iBoost = asciiOnly ? params.introBoost() : params.introAsciiBoost();
        float cBoost = asciiOnly ? params.contentBoost() : params.contentAsciiBoost();
        List<Query> fieldQueries = new ArrayList<>(3);
        PhraseQuery.Builder tb = new PhraseQuery.Builder();
        tb.add(new Term(LuceneSchema.TITLE_ASCII, t1), 0);
        tb.add(new Term(LuceneSchema.TITLE_ASCII, t2), posDelta);
        tb.setSlop(slop);
        fieldQueries.add(new BoostQuery(tb.build(), tBoost));

        PhraseQuery.Builder ib = new PhraseQuery.Builder();
        ib.add(new Term(LuceneSchema.INTRO_ASCII, t1), 0);
        ib.add(new Term(LuceneSchema.INTRO_ASCII, t2), posDelta);
        ib.setSlop(slop);
        fieldQueries.add(new BoostQuery(ib.build(), iBoost));

        PhraseQuery.Builder cb = new PhraseQuery.Builder();
        cb.add(new Term(LuceneSchema.CONTENT_ASCII, t1), 0);
        cb.add(new Term(LuceneSchema.CONTENT_ASCII, t2), posDelta);
        cb.setSlop(slop);
        fieldQueries.add(new BoostQuery(cb.build(), cBoost));

        return new DisjunctionMaxQuery(fieldQueries, params.tieBreaker());
    }

    private void addPhraseIfPresent(
            List<Query> target,
            String field,
            List<String> tokens,
            int slop,
            boolean splitUnderscore,
            float boost
    ) {
        Query q = buildPositionAlignedPhraseQuery(field, tokens, slop, splitUnderscore);
        if (q != null) {
            target.add(new BoostQuery(q, boost));
        }
    }

    private Query buildPositionAlignedPhraseQuery(
            String field,
            List<String> tokens,
            int slop,
            boolean splitUnderscore
    ) {
        if (tokens == null || tokens.isEmpty()) {
            return null;
        }
        List<TermPos> termPositions = new ArrayList<>();
        int pos = 0;
        for (String token : tokens) {
            if (token == null || token.isBlank()) {
                continue;
            }
            if (splitUnderscore) {
                String[] parts = splitUnderscoreParts(token);
                for (String p : parts) {
                    String norm = VietnameseTextNormalizer.stripDiacritics(p).toLowerCase(Locale.ROOT);
                    if (norm.isBlank()) {
                        continue;
                    }
                    if (!VietnameseStopwords.isStopword(norm)) {
                        termPositions.add(new TermPos(norm, pos));
                    }
                    pos++;
                }
            } else {
                String norm = token.toLowerCase(Locale.ROOT);
                if (!VietnameseStopwords.isStopword(norm)) {
                    termPositions.add(new TermPos(norm, pos));
                }
                pos++;
            }
        }
        if (termPositions.isEmpty()) {
            return null;
        }
        if (termPositions.size() == 1) {
            return new TermQuery(new Term(field, termPositions.get(0).term()));
        }
        PhraseQuery.Builder pq = new PhraseQuery.Builder();
        for (TermPos tp : termPositions) {
            pq.add(new Term(field, tp.term()), tp.pos());
        }
        pq.setSlop(slop);
        return pq.build();
    }

    private List<String> flattenAsciiWordsWithStopwordGaps(List<String> rawAsciiTokens) {
        List<String> words = new ArrayList<>();
        for (String tok : rawAsciiTokens) {
            if (tok == null || tok.isBlank()) {
                continue;
            }
            for (String p : splitUnderscoreParts(tok)) {
                String norm = VietnameseTextNormalizer.stripDiacritics(p).toLowerCase(Locale.ROOT);
                if (!norm.isBlank()) {
                    words.add(norm);
                }
            }
        }
        return words;
    }

    private List<String[]> extractNonStopwordBigrams(List<String> words) {
        List<String[]> result = new ArrayList<>();
        String prevTerm = null;
        int prevPos = -1;
        for (int i = 0; i < words.size(); i++) {
            String w = words.get(i);
            if (VietnameseStopwords.isStopword(w)) {
                continue;
            }
            if (prevTerm != null && (i - prevPos) <= 2) {
                result.add(new String[]{prevTerm, w, Integer.toString(i - prevPos)});
            }
            prevTerm = w;
            prevPos = i;
        }
        return result;
    }

    private String[] splitUnderscoreParts(String token) {
        if (token.indexOf('_') < 0) {
            return new String[]{token};
        }
        return token.replace('_', ' ').trim().split("\\s+");
    }

    protected Query appendPrfTerms(Query baseTextQuery, List<String> prfTerms) {
        List<PrfService.WeightedTerm> uniform = prfTerms.stream()
                .map(t -> new PrfService.WeightedTerm(t, 1.0))
                .toList();
        return appendWeightedPrfTerms(baseTextQuery, uniform);
    }

    protected Query appendWeightedPrfTerms(Query baseTextQuery, List<PrfService.WeightedTerm> prfTerms) {
        if (prfTerms == null || prfTerms.isEmpty()) {
            return baseTextQuery;
        }

        BooleanQuery.Builder prfBuilder = new BooleanQuery.Builder();
        int usedClauses = countNestedClauses(baseTextQuery) + 2;
        int addedTerms = 0;
        for (PrfService.WeightedTerm wt : prfTerms) {
            if (usedClauses + 10 > MAX_TOTAL_CLAUSES) {
                break;
            }
            String term = wt.term();
            if (term == null || term.isBlank()) {
                continue;
            }
            String asc = VietnameseTextNormalizer.stripDiacritics(term);
            boolean prfAsciiOnly = term.equalsIgnoreCase(asc);
            List<Query> fieldClauses = new ArrayList<>(6);
            if (!prfAsciiOnly) {
                fieldClauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.TITLE, term)), params.titleBoost()));
                fieldClauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.INTRO, term)), params.introBoost()));
                fieldClauses.add(new BoostQuery(new TermQuery(new Term(LuceneSchema.CONTENT, term)), params.contentBoost()));
            }
            if (!asc.isBlank()) {
                float tBoost = prfAsciiOnly ? params.titleBoost() : params.titleAsciiBoost();
                float iBoost = prfAsciiOnly ? params.introBoost() : params.introAsciiBoost();
                float cBoost = prfAsciiOnly ? params.contentBoost() : params.contentAsciiBoost();
                addAsciiUnitClause(fieldClauses, LuceneSchema.TITLE_ASCII, asc, tBoost);
                addAsciiUnitClause(fieldClauses, LuceneSchema.INTRO_ASCII, asc, iBoost);
                addAsciiUnitClause(fieldClauses, LuceneSchema.CONTENT_ASCII, asc, cBoost);
            }
            float termBoost = params.prfBeta() * (float) Math.max(0.05, wt.weight());
            Query prfTermQuery = new BoostQuery(new DisjunctionMaxQuery(fieldClauses, params.tieBreaker()), termBoost);
            prfBuilder.add(prfTermQuery, BooleanClause.Occur.SHOULD);
            usedClauses += countNestedClauses(prfTermQuery);
            addedTerms++;
        }

        if (addedTerms == 0) {
            return baseTextQuery;
        }

        // MUST on original query strictly prevents PRF query drift!
        BooleanQuery.Builder combined = new BooleanQuery.Builder();
        combined.add(baseTextQuery, BooleanClause.Occur.MUST);
        combined.add(prfBuilder.build(), BooleanClause.Occur.SHOULD);
        return combined.build();
    }

    /**
     * Counts total nested Lucene clauses in a Query tree so queries stay safely under
     * IndexSearcher's default maxClauseCount (1024).
     */
    public static int countNestedClauses(Query query) {
        if (query == null) {
            return 0;
        }
        if (query instanceof BooleanQuery bq) {
            int total = 1;
            for (BooleanClause clause : bq.clauses()) {
                total += countNestedClauses(clause.query());
            }
            return total;
        }
        if (query instanceof DisjunctionMaxQuery dmq) {
            int total = 1;
            for (Query sub : dmq.getDisjuncts()) {
                total += countNestedClauses(sub);
            }
            return total;
        }
        if (query instanceof BoostQuery boostQuery) {
            return countNestedClauses(boostQuery.getQuery());
        }
        if (query instanceof HubPenaltyQuery hpq) {
            return countNestedClauses(hpq.getInner());
        }
        if (query instanceof ConstantScoreQuery csq) {
            return countNestedClauses(csq.getQuery());
        }
        return 1;
    }

    private static <T> List<T> limitList(List<T> items, int maxSize) {
        if (items == null || items.isEmpty()) {
            return List.of();
        }
        return items.size() <= maxSize ? items : items.subList(0, maxSize);
    }

    /**
     * Backward-compatible helper retained for unit tests or external subclasses.
     */
    protected Query buildTextQueryWithSynonyms(
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms
    ) {
        return buildUnquotedQuery(queryTokens, asciiTokens, queryTokens, asciiTokens,
                expandedSynonyms != null && !expandedSynonyms.isEmpty(), false);
    }

    protected Query buildMultiFieldQuery(List<String> queryTokens, List<String> asciiTokens) {
        return buildUnquotedQuery(queryTokens, asciiTokens, queryTokens, asciiTokens, false, false);
    }

    protected Query applyHubPreference(Query textQuery, boolean hasQueryTerms) {
        if (!hasQueryTerms || params.hubFactor() >= 1.0f) {
            return textQuery;
        }
        return new HubPenaltyQuery(textQuery, LuceneSchema.IS_HUB, "true", params.hubFactor());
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

    private void accumulateMatchingDocValues(
            IndexSearcher searcher,
            Query query,
            Map<String, Long> subdomainCounts,
            Map<String, Long> docTypeCounts
    ) throws IOException {
        Query rewritten = searcher.rewrite(query);
        Weight weight = searcher.createWeight(rewritten, ScoreMode.COMPLETE_NO_SCORES, 1.0f);

        for (LeafReaderContext leafContext : searcher.getIndexReader().leaves()) {
            Scorer scorer = weight.scorer(leafContext);
            if (scorer == null) {
                continue;
            }
            LeafReader reader = leafContext.reader();
            Bits liveDocs = reader.getLiveDocs();
            SortedDocValues subDv = subdomainCounts != null ? reader.getSortedDocValues(LuceneSchema.SUBDOMAIN) : null;
            SortedDocValues typeDv = docTypeCounts != null ? reader.getSortedDocValues(LuceneSchema.DOC_TYPE) : null;

            DocIdSetIterator it = scorer.iterator();
            int docId;
            while ((docId = it.nextDoc()) != DocIdSetIterator.NO_MORE_DOCS) {
                if (liveDocs != null && !liveDocs.get(docId)) {
                    continue;
                }
                if (subDv != null && subDv.advanceExact(docId)) {
                    String value = subDv.lookupOrd(subDv.ordValue()).utf8ToString();
                    if (!value.isBlank()) {
                        subdomainCounts.merge(value, 1L, Long::sum);
                    }
                }
                if (typeDv != null && typeDv.advanceExact(docId)) {
                    String value = typeDv.lookupOrd(typeDv.ordValue()).utf8ToString();
                    if (!value.isBlank()) {
                        docTypeCounts.merge(value, 1L, Long::sum);
                    }
                }
            }
        }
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

    private List<String> lowercaseNonBlank(List<String> tokens) {
        if (tokens == null || tokens.isEmpty()) {
            return List.of();
        }
        return tokens.stream()
                .filter(t -> t != null && !t.isBlank())
                .map(t -> t.toLowerCase(Locale.ROOT))
                .toList();
    }

    private List<String> filterStopwordsOrKeep(List<String> tokens, boolean isAscii) {
        if (tokens == null || tokens.isEmpty()) {
            return List.of();
        }
        List<String> filtered = tokens.stream()
                .filter(t -> t != null && !t.isBlank())
                .map(t -> t.toLowerCase(Locale.ROOT))
                .filter(t -> isAscii ? !isStopwordForAscii(t) : !VietnameseStopwords.isStopword(t))
                .toList();
        return filtered.isEmpty() ? lowercaseNonBlank(tokens) : filtered;
    }

    private boolean isStopwordForAscii(String token) {
        return VietnameseStopwords.isStopword(token) || EXTRA_ASCII_QUERY_STOPWORDS.contains(token);
    }

    private List<String> collectHighlightTerms(
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms,
            List<String> prfTerms
    ) {
        Set<String> terms = new LinkedHashSet<>();
        for (List<String> src : List.of(queryTokens, asciiTokens, expandedSynonyms, prfTerms)) {
            for (String t : src) {
                if (terms.size() >= MAX_HIGHLIGHT_TERMS) {
                    return List.copyOf(terms);
                }
                if (t != null && !t.isBlank()) {
                    terms.add(t);
                }
            }
        }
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

    private record TermPos(String term, int pos) {
    }
}
