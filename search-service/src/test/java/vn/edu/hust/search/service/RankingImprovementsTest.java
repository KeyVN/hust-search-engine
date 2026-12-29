package vn.edu.hust.search.service;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.lucene.index.Term;
import org.apache.lucene.search.ScoreDoc;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.TopDocs;
import org.apache.lucene.search.similarities.BM25Similarity;
import org.apache.lucene.search.similarities.PerFieldSimilarityWrapper;
import org.apache.lucene.search.similarities.Similarity;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.dto.SearchResponse;
import vn.edu.hust.search.dto.TokenizedQuery;
import vn.edu.hust.search.lucene.HubPenaltyQuery;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.lucene.LuceneSchema;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.text.Normalizer;
import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.within;

class RankingImprovementsTest {

    @TempDir
    Path tempDir;

    private LuceneIndexService indexService;
    private SynonymService synonymService;
    private SearchService searchService;
    private PrfService prfService;
    private Path synFile;

    @BeforeEach
    void setUp() throws Exception {
        synFile = tempDir.resolve("synonyms.txt");
        Files.writeString(synFile, """
                cntt => công_nghệ thông_tin
                tsa => đánh_giá tư_duy
                bkhn, hust, đại_học bách_khoa hà_nội
                """, StandardCharsets.UTF_8);

        indexService = new LuceneIndexService(tempDir.resolve("index").toString());
        synonymService = new SynonymService(synFile.toString());
        prfService = new PrfService();

        Map<String, TokenizedQuery> mockTokens = Map.ofEntries(
                Map.entry("trí tuệ nhân tạo", new TokenizedQuery(
                        "trí_tuệ nhân_tạo", "tri_tue nhan_tao",
                        List.of("trí_tuệ", "nhân_tạo"), List.of("tri_tue", "nhan_tao"), false)),
                Map.entry("hoc bong sinh vien", new TokenizedQuery(
                        "hoc bong sinh vien", "hoc bong sinh vien",
                        List.of("hoc", "bong", "sinh", "vien"), List.of("hoc", "bong", "sinh", "vien"), false)),
                Map.entry("cntt", new TokenizedQuery(
                        "cntt", "cntt", List.of("cntt"), List.of("cntt"), false)),
                Map.entry("tsa bkhn", new TokenizedQuery(
                        "tsa bkhn", "tsa bkhn", List.of("tsa", "bkhn"), List.of("tsa", "bkhn"), false)),
                Map.entry("tuyển sinh", new TokenizedQuery(
                        "tuyển_sinh", "tuyen_sinh", List.of("tuyển_sinh"), List.of("tuyen_sinh"), false)),
                Map.entry("học bổng", new TokenizedQuery(
                        "học_bổng", "hoc_bong", List.of("học_bổng"), List.of("hoc_bong"), false)),
                Map.entry("alpha beta gamma", new TokenizedQuery(
                        "alpha beta gamma", "alpha beta gamma",
                        List.of("alpha", "beta", "gamma"), List.of("alpha", "beta", "gamma"), false)),
                Map.entry("nghiên cứu khoa học sinh viên", new TokenizedQuery(
                        "nghiên_cứu khoa_học_sinh_viên", "nghien_cuu khoa_hoc_sinh_vien",
                        List.of("nghiên_cứu", "khoa_học_sinh_viên"), List.of("nghien_cuu", "khoa_hoc_sinh_vien"), false))
        );

        CrawlerNlpClient stubClient = new CrawlerNlpClient("http://127.0.0.1:1", 50, new ObjectMapper()) {
            @Override
            public TokenizedQuery tokenize(String rawText) {
                if (rawText == null || rawText.isBlank()) {
                    return new TokenizedQuery("", "", List.of(), List.of(), false);
                }
                TokenizedQuery found = mockTokens.get(rawText.trim());
                if (found != null) {
                    return found;
                }
                return new TokenizedQuery(rawText.trim(), VietnameseTextNormalizer.stripDiacritics(rawText.trim()),
                        List.of(rawText.trim().split("\\s+")),
                        List.of(VietnameseTextNormalizer.stripDiacritics(rawText.trim()).split("\\s+")),
                        false);
            }
        };

        searchService = new SearchService(indexService, stubClient, new SnippetHighlighter(), synonymService, prfService);
    }

    @AfterEach
    void tearDown() {
        if (synonymService != null) {
            synonymService.close();
        }
        if (indexService != null) {
            indexService.close();
        }
    }

    private BatchDocumentItem doc(String id, String url, String titleSeg, String titleAsc,
                                  String introSeg, String introAsc, String contentSeg, String contentAsc) {
        return new BatchDocumentItem(id, url, "hust.edu.vn", "html",
                titleSeg.replace('_', ' '), titleSeg, titleAsc,
                contentSeg.replace('_', ' '), contentSeg, contentAsc,
                false, 1735689600000L, 1735689700000L,
                introSeg.replace('_', ' '), introSeg, introAsc);
    }

    @Test
    void parsesQuotedPhrasesAndHandlesEmptyOrUnclosedQuotesGracefully() {
        SearchService.ParsedQuery p1 = SearchService.parseQuotedPhrases("\"trí tuệ nhân tạo\" bách khoa");
        assertThat(p1.quotedPhrases()).containsExactly("trí tuệ nhân tạo");
        assertThat(p1.unquotedText()).isEqualTo("bách khoa");

        SearchService.ParsedQuery p2 = SearchService.parseQuotedPhrases("\"\"   \"   \"");
        assertThat(p2.quotedPhrases()).isEmpty();
        assertThat(p2.unquotedText()).isEmpty();

        SearchService.ParsedQuery p3 = SearchService.parseQuotedPhrases("\"học bổng sinh viên");
        assertThat(p3.quotedPhrases()).isEmpty();
        assertThat(p3.unquotedText()).isEqualTo("học bổng sinh viên");
    }

    @Test
    void quotedPhraseMatchesOnlyExactAdjacentPhraseAndIgnoresScatteredTerms() {
        indexService.upsertBatch(List.of(
                doc("exact", "https://hust.edu.vn/1",
                        "hội_thảo trí_tuệ nhân_tạo 2026", "hoi_thao tri_tue nhan_tao 2026",
                        "", "", "ứng_dụng trí_tuệ nhân_tạo trong y_tế", "ung_dung tri_tue nhan_tao trong y_te"),
                doc("scattered", "https://hust.edu.vn/2",
                        "phát_triển trí_tuệ trẻ", "phat_trien tri_tue tre",
                        "", "", "đào_tạo nhân_tạo hình nghệ_thuật", "dao_tao nhan_tao hinh nghe_thuat")
        ));

        SearchResponse resp = searchService.search("\"trí tuệ nhân tạo\"", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(1);
        assertThat(resp.items().get(0).docId()).isEqualTo("exact");
    }

    @Test
    void unaccentedBigramAndPhraseBoostRanksAdjacentPhraseAboveScatteredWords() {
        indexService.upsertBatch(List.of(
                doc("adjacent", "https://hust.edu.vn/adj",
                        "tin_tức", "tin_tuc",
                        "", "",
                        "thông_báo cấp học_bổng sinh_viên xuất_sắc",
                        "thong bao cap hoc bong sinh vien xuat sac"),
                doc("scattered", "https://hust.edu.vn/scat",
                        "tin_tức", "tin_tuc",
                        "", "",
                        "môn_học thể_dục bóng_đá của sinh_trưởng viên_chức",
                        "mon hoc the duc bong da cua sinh truong vien chuc")
        ));

        SearchResponse resp = searchService.search("hoc bong sinh vien", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(2);
        assertThat(resp.items().get(0).docId()).isEqualTo("adjacent");
    }

    @Test
    void minimumShouldMatchRelaxedFallbackTriggersWhenStrictMatchesZeroDocs() {
        indexService.upsertBatch(List.of(
                doc("partial", "https://hust.edu.vn/p",
                        "alpha report", "alpha report",
                        "", "", "chi_tiết alpha nghiên_cứu", "chi tiet alpha nghien cuu"),
                doc("other", "https://hust.edu.vn/o",
                        "delta report", "delta report",
                        "", "", "chi_tiết delta", "chi tiet delta")
        ));

        // 3 terms ("alpha beta gamma") -> strict minShouldMatch=2 returns 0, relaxed fallback=1 returns "partial"
        SearchResponse resp = searchService.search("alpha beta gamma", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(1);
        assertThat(resp.items().get(0).docId()).isEqualTo("partial");
    }

    @Test
    void synonymExpansionPreservesMultiWordPhrasesAndPreventsDrift() {
        indexService.upsertBatch(List.of(
                doc("real-cntt", "https://soict.hust.edu.vn/cntt",
                        "khoa công_nghệ thông_tin", "khoa cong_nghe thong_tin",
                        "", "", "chương_trình đào_tạo công_nghệ thông_tin", "chuong trinh dao tao cong nghe thong tin"),
                doc("noise-tt", "https://hust.edu.vn/thong-tin",
                        "thông_tin liên_hệ phòng bảo_vệ", "thong_tin lien_he phong bao_ve",
                        "", "", "thông_tin số điện_thoại liên_hệ", "thong tin so dien thoai lien he")
        ));

        // "cntt => công_nghệ thông_tin" MUST match phrase "công_nghệ thông_tin", NOT loose "thông_tin"
        SearchResponse resp = searchService.search("cntt", null, null, null, null,
                0, 10, true, false, 5, 5, true);

        assertThat(resp.totalHits()).isEqualTo(1);
        assertThat(resp.items().get(0).docId()).isEqualTo("real-cntt");
    }

    @Test
    void originalTermMatchStrictlyOutranksSynonymOnlyMatch() {
        indexService.upsertBatch(List.of(
                doc("exact-tsa", "https://hust.edu.vn/tsa-exact",
                        "kỳ_thi tsa đại_học bách_khoa hà_nội", "ky thi tsa dai hoc bach khoa ha noi",
                        "", "", "thông_báo tsa tại bkhn", "thong bao tsa tai bkhn"),
                doc("syn-only", "https://hust.edu.vn/tsa-syn",
                        "kỳ_thi đánh_giá tư_duy hust", "ky thi danh gia tu duy hust",
                        "", "", "thông_báo đánh_giá tư_duy tại hust", "thong bao danh gia tu duy tai hust")
        ));

        SearchResponse resp = searchService.search("tsa bkhn", null, null, null, null,
                0, 10, true, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(2);
        assertThat(resp.items().get(0).docId()).isEqualTo("exact-tsa");
    }

    @Test
    void pyviOverSegmentedCompoundMatchesDocWithSeparateSyllables() {
        indexService.upsertBatch(List.of(
                doc("sv-nckh", "https://hust.edu.vn/sv-nckh",
                        "hội_nghị sinh_viên nghiên_cứu khoa_học", "hoi nghi sinh vien nghien cuu khoa hoc",
                        "", "", "phong_trào sinh_viên nghiên_cứu khoa_học", "phong trao sinh vien nghien cuu khoa hoc")
        ));

        SearchResponse resp = searchService.search("nghiên cứu khoa học sinh viên", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(1);
        assertThat(resp.items().get(0).docId()).isEqualTo("sv-nckh");
    }

    @Test
    void prfRm3UsesSublinearTfAndScoreWeightingAndPreventsSpamTermDomination() throws Exception {
        // doc-spam mentions "spamword" 200 times but has LOW Pass 1 score (0.5).
        // doc-top has HIGH Pass 1 score (5.0) and mentions "chất_lượng" and "học_bổng" naturally.
        String spamContent = "học_bổng " + "spamword ".repeat(200) + "unique_filler";
        indexService.upsertBatch(List.of(
                doc("doc-top", "https://hust.edu.vn/top",
                        "học_bổng", "hoc_bong", "", "",
                        "học_bổng chất_lượng tiêu_chí xét_duyệt", "hoc bong chat luong tieu chi xet duyet"),
                doc("doc-spam", "https://hust.edu.vn/spam",
                        "học_bổng", "hoc_bong", "", "",
                        spamContent, spamContent),
                doc("doc-noise", "https://hust.edu.vn/noise",
                        "khác", "khac", "", "", "bài viết khác không liên quan", "bai viet khac khong lien quan")
        ));

        List<PrfService.WeightedTerm> terms = indexService.executeWithSearcher(searcher -> {
            TopDocs top = searcher.search(new TermQuery(new Term(LuceneSchema.CONTENT, "học_bổng")), 5);
            ScoreDoc[] weightedHits = new ScoreDoc[2];
            for (ScoreDoc sd : top.scoreDocs) {
                String id = searcher.storedFields().document(sd.doc).get(LuceneSchema.DOC_ID);
                if ("doc-top".equals(id)) {
                    weightedHits[0] = new ScoreDoc(sd.doc, 10.0f);
                } else if ("doc-spam".equals(id)) {
                    weightedHits[1] = new ScoreDoc(sd.doc, 0.5f);
                }
            }
            return prfService.extractWeightedExpansionTerms(
                    searcher.getIndexReader(), weightedHits, 2, 3,
                    List.of("học_bổng"), List.of("hoc_bong"), List.of());
        });

        assertThat(terms).isNotEmpty();
        assertThat(terms.get(0).weight()).isCloseTo(1.0, within(1e-9));
        // High-scoring doc-top term MUST outrank low-scoring doc-spam term even with 200 raw occurrences!
        assertThat(terms.get(0).term()).isNotEqualTo("spamword");
    }

    @Test
    void hubPenaltyQueryAppliesExactMultiplicativeScalingWithoutSwampingScores() throws Exception {
        indexService.upsertBatch(List.of(
                doc("hub", "https://soict.hust.edu.vn/",
                        "tuyển_sinh", "tuyen_sinh", "", "", "tuyển_sinh", "tuyen sinh"),
                doc("article", "https://soict.hust.edu.vn/tin-tuc/bai-1.html",
                        "tuyển_sinh", "tuyen_sinh", "", "", "tuyển_sinh", "tuyen sinh")
        ));

        indexService.executeWithSearcher(searcher -> {
            TermQuery base = new TermQuery(new Term(LuceneSchema.TITLE, "tuyển_sinh"));
            HubPenaltyQuery penalized = new HubPenaltyQuery(base, LuceneSchema.IS_HUB, "true", 0.45f);
            TopDocs baseDocs = searcher.search(base, 5);
            TopDocs penDocs = searcher.search(penalized, 5);
            assertThat(baseDocs.totalHits.value()).isEqualTo(2);
            assertThat(penDocs.totalHits.value()).isEqualTo(2);

            float hubBase = 0f, artBase = 0f, hubPen = 0f, artPen = 0f;
            for (ScoreDoc sd : baseDocs.scoreDocs) {
                String id = searcher.storedFields().document(sd.doc).get(LuceneSchema.DOC_ID);
                if ("hub".equals(id)) hubBase = sd.score;
                else artBase = sd.score;
            }
            for (ScoreDoc sd : penDocs.scoreDocs) {
                String id = searcher.storedFields().document(sd.doc).get(LuceneSchema.DOC_ID);
                if ("hub".equals(id)) hubPen = sd.score;
                else artPen = sd.score;
            }

            assertThat(hubPen).isCloseTo(hubBase * 0.45f, within(1e-5f));
            assertThat(artPen).isCloseTo(artBase, within(1e-5f));
            return null;
        });
    }

    @Test
    void perFieldSimilarityUsesTunedBm25ParametersForTitleIntroAndContent() {
        Similarity sim = LuceneIndexService.buildPerFieldSimilarity();
        assertThat(sim).isInstanceOf(PerFieldSimilarityWrapper.class);
        PerFieldSimilarityWrapper wrapper = (PerFieldSimilarityWrapper) sim;

        BM25Similarity titleSim = (BM25Similarity) wrapper.get(LuceneSchema.TITLE);
        BM25Similarity introSim = (BM25Similarity) wrapper.get(LuceneSchema.INTRO);
        BM25Similarity contentSim = (BM25Similarity) wrapper.get(LuceneSchema.CONTENT);

        assertThat(titleSim.getK1()).isCloseTo(0.8f, within(1e-5f));
        assertThat(titleSim.getB()).isCloseTo(0.30f, within(1e-5f));
        assertThat(introSim.getK1()).isCloseTo(1.0f, within(1e-5f));
        assertThat(introSim.getB()).isCloseTo(0.50f, within(1e-5f));
        assertThat(contentSim.getK1()).isCloseTo(1.2f, within(1e-5f));
        assertThat(contentSim.getB()).isCloseTo(0.65f, within(1e-5f));
    }

    @Test
    void fastAsciiLookupTableMatchesReferenceNormalizationAcrossVietnameseRange() {
        for (int cp = 0; cp < 0x1F00; cp++) {
            char ch = (char) cp;
            char expected;
            if (ch == 'đ' || ch == 'Đ') {
                expected = 'd';
            } else if (ch < 128) {
                expected = Character.toLowerCase(ch);
            } else {
                String nfd = Normalizer.normalize(String.valueOf(ch), Normalizer.Form.NFD);
                expected = Character.toLowerCase(ch);
                for (int i = 0; i < nfd.length(); i++) {
                    char c = nfd.charAt(i);
                    if (Character.getType(c) != Character.NON_SPACING_MARK) {
                        expected = Character.toLowerCase(c);
                        break;
                    }
                }
            }
            assertThat(VietnameseTextNormalizer.toAsciiBaseLower(ch))
                    .as("codepoint U+%04X", cp)
                    .isEqualTo(expected);
        }
    }

    @Test
    void longMultiWordQueriesStayWithinClauseBudgetWithoutTooManyNestedClauses() {
        indexService.upsertBatch(List.of(
                doc("doc-long", "https://hust.edu.vn/long",
                        "tuyển_sinh đại_học bách_khoa", "tuyen_sinh dai_hoc bach_khoa",
                        "", "", "tuyển_sinh bkhn hust cntt tsa", "tuyen sinh bkhn hust cntt tsa")
        ));

        StringBuilder q60 = new StringBuilder();
        StringBuilder q100 = new StringBuilder();
        StringBuilder q180 = new StringBuilder();
        for (int i = 0; i < 60; i++) {
            q60.append(i % 2 == 0 ? "cntt " : "tsa ");
        }
        for (int i = 0; i < 100; i++) {
            q100.append("term").append(i).append(' ');
        }
        for (int i = 0; i < 180; i++) {
            q180.append("word").append(i).append(' ');
        }
        // Include a real term inside long query too
        q100.append("tuyen_sinh");
        q180.append("hust");

        SearchResponse r60 = searchService.search(q60.toString(), null, null, null, null,
                0, 10, true, true, 5, 10, false);
        assertThat(r60.totalHits()).isGreaterThanOrEqualTo(0);

        SearchResponse r100 = searchService.search(q100.toString(), null, null, null, null,
                0, 10, false, false, 5, 5, false);
        assertThat(r100.totalHits()).isGreaterThanOrEqualTo(0);

        SearchResponse r180 = searchService.search(q180.toString(), null, null, null, null,
                0, 10, true, true, 5, 10, false);
        assertThat(r180.totalHits()).isGreaterThanOrEqualTo(0);

        // Verify query builder itself stays strictly under MAX_TOTAL_CLAUSES (768 < 1024)
        List<String> distinct120 = new java.util.ArrayList<>();
        for (int i = 0; i < 120; i++) {
            distinct120.add("khoa_học_dữ_liệu_" + i);
        }
        var built = searchService.buildUnquotedQuery(distinct120, distinct120, distinct120, distinct120, true, false);
        assertThat(SearchService.countNestedClauses(built)).isLessThanOrEqualTo(SearchService.MAX_TOTAL_CLAUSES);

        // 15 quoted phrases must also stay capped and execute cleanly
        StringBuilder qPhrases = new StringBuilder();
        for (int i = 0; i < 15; i++) {
            qPhrases.append("\"phrase").append(i).append(" word").append(i).append("\" ");
        }
        SearchResponse rp = searchService.search(qPhrases.toString(), null, null, null, null,
                0, 10, false, false, 5, 5, false);
        assertThat(rp.totalHits()).isEqualTo(0);
    }

    @Test
    void quotedStopwordOnlyAndPunctuationOnlyQueriesReturnZeroHits() {
        indexService.upsertBatch(List.of(
                doc("doc-any", "https://hust.edu.vn/any",
                        "giới_thiệu chung", "gioi_thieu chung",
                        "", "", "đại_học bách_khoa hà_nội", "dai hoc bach khoa ha noi")
        ));

        for (String q : List.of("\"của và là\"", "\"the and\"", "\"a\"", "\"!!!\"", "\"của và là\" \"the and\"",
                "của và là", "the and", "a")) {
            SearchResponse resp = searchService.search(q, null, null, null, null,
                    0, 10, false, false, 5, 5, false);
            assertThat(resp.totalHits()).as("query=%s", q).isEqualTo(0);
            assertThat(resp.items()).as("query=%s", q).isEmpty();
        }
    }

    @Test
    void quotedPhraseCombinedWithTrailingStopwordsPreservesQuotedMatches() {
        indexService.upsertBatch(List.of(
                doc("hb", "https://hust.edu.vn/hb",
                        "học_bổng sinh_viên", "hoc_bong sinh_vien",
                        "", "", "thông_báo học_bổng khuyến_khích", "thong bao hoc bong khuyen khich"),
                doc("other", "https://hust.edu.vn/other",
                        "giới_thiệu chung", "gioi_thieu chung",
                        "", "", "đại_học bách_khoa hà_nội", "dai hoc bach khoa ha noi")
        ));

        for (boolean useSyn : new boolean[]{false, true}) {
            SearchResponse base = searchService.search("\"học bổng\"", null, null, null, null,
                    0, 10, useSyn, false, 5, 5, false);
            assertThat(base.totalHits()).as("base useSyn=%s", useSyn).isEqualTo(1);
            assertThat(base.items().get(0).docId()).isEqualTo("hb");

            for (String q : List.of(
                    "\"học bổng\" của và là",
                    "\"học bổng\" the and",
                    "\"học bổng\" the",
                    "\"của và là\" học bổng"
            )) {
                SearchResponse resp = searchService.search(q, null, null, null, null,
                        0, 10, useSyn, false, 5, 5, false);
                assertThat(resp.totalHits()).as("q=%s useSyn=%s", q, useSyn).isEqualTo(1);
                assertThat(resp.items().get(0).docId()).as("q=%s useSyn=%s", q, useSyn).isEqualTo("hb");
            }
        }

        SearchResponse bothStopwords = searchService.search("\"của và là\" của và là", null, null, null, null,
                0, 10, false, false, 5, 5, false);
        assertThat(bothStopwords.totalHits()).isEqualTo(0);
        assertThat(bothStopwords.items()).isEmpty();
    }

    @Test
    void compoundFallbackBoostStaysStrictlyBelowAsciiFieldBoost() {
        SearchService.RankingParams p = SearchService.RankingParams.DEFAULT;
        assertThat(p.titleBoost() * p.compoundFallbackBoost()).isLessThan(p.titleAsciiBoost());
        assertThat(p.introBoost() * p.compoundFallbackBoost()).isLessThan(p.introAsciiBoost());
        assertThat(p.contentBoost() * p.compoundFallbackBoost()).isLessThan(p.contentAsciiBoost());
    }

    @Test
    void minimumShouldMatchScalesCleanlyWithQueryLength() {
        assertThat(searchService.computeMinShouldMatch(1)).isEqualTo(1);
        assertThat(searchService.computeMinShouldMatch(2)).isEqualTo(2);
        assertThat(searchService.computeMinShouldMatch(6)).isEqualTo(3);
        assertThat(searchService.computeMinShouldMatch(8)).isEqualTo(3);
    }

    @Test
    void unaccentedQueryDoesNotGiveUnaccentedPdfArtificialBoostOverAccentedVietnameseDoc() {
        indexService.upsertBatch(List.of(
                doc("accented-full", "https://hust.edu.vn/hoc-bong",
                        "học_bổng sinh_viên", "hoc bong sinh vien",
                        "thông_báo học_bổng sinh_viên", "thong bao hoc bong sinh vien",
                        "thông_báo cấp học_bổng sinh_viên xuất_sắc năm học mới",
                        "thong bao cap hoc bong sinh vien xuat sac nam hoc moi"),
                doc("unaccented-pdf-partial", "https://fami.hust.edu.vn/cv.pdf",
                        "cv77 to chuc truong he toan hoc sinh vien", "cv77 to chuc truong he toan hoc sinh vien",
                        "cv77 to chuc truong he toan hoc sinh vien", "cv77 to chuc truong he toan hoc sinh vien",
                        "cv77 to chuc truong he toan hoc sinh vien", "cv77 to chuc truong he toan hoc sinh vien")
        ));

        SearchResponse resp = searchService.search("hoc bong sinh vien", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(2);
        assertThat(resp.items().get(0).docId()).isEqualTo("accented-full");
    }

    @Test
    void isDiacriticFreeQueryDistinguishesUnaccentedAndAccentedQueries() {
        assertThat(SearchService.isDiacriticFreeQuery(
                List.of("hoc", "bong", "sinh", "vien"),
                List.of("hoc", "bong", "sinh", "vien"))).isTrue();
        assertThat(SearchService.isDiacriticFreeQuery(
                List.of("tsa", "bkhn"),
                List.of("tsa", "bkhn"))).isTrue();
        assertThat(SearchService.isDiacriticFreeQuery(
                List.of("học_bổng", "sinh_viên"),
                List.of("hoc_bong", "sinh_vien"))).isFalse();
        assertThat(SearchService.isDiacriticFreeQuery(
                List.of("hóa_học", "scls"),
                List.of("hoa_hoc", "scls"))).isFalse();
    }

    @Test
    void returnsExactTotalHitsAboveOneThousandWithoutLowerBoundCap() {
        List<BatchDocumentItem> batch = new java.util.ArrayList<>(1050);
        for (int i = 0; i < 1050; i++) {
            batch.add(doc(
                    "bulk-" + i,
                    "https://hust.edu.vn/bulk/" + i,
                    "tài_liệu " + i,
                    "tai_lieu " + i,
                    "giới_thiệu " + i,
                    "gioi_thieu " + i,
                    "nội_dung thông_báo số " + i,
                    "noi_dung thong_bao so " + i
            ));
        }
        indexService.upsertBatch(batch);

        SearchResponse resp = searchService.search("", null, null, null, null,
                0, 10, false, false, 5, 5, false);

        assertThat(resp.totalHits()).isEqualTo(1050L);
        assertThat(resp.items()).hasSize(10);
    }
}
