package vn.edu.hust.search.service;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.dto.SuggestResponse;
import vn.edu.hust.search.lucene.LuceneIndexService;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;

class SuggestServiceTest {

    @TempDir
    Path tempDir;

    private LuceneIndexService indexService;
    private SynonymService synonymService;
    private SuggestService suggestService;

    @BeforeEach
    void setUp() throws IOException {
        Path indexDir = tempDir.resolve("index");
        Path synFile = tempDir.resolve("synonyms.txt");
        Files.writeString(synFile, """
                # HUST synonyms & abbreviations
                cntt => công_nghệ_thông_tin
                bkhn, hust => đại_học_bách_khoa_hà_nội
                sv, sinh_viên
                """, StandardCharsets.UTF_8);

        indexService = new LuceneIndexService(indexDir.toString());
        synonymService = new SynonymService(synFile.toString());
        suggestService = new SuggestService(indexService, synonymService);

        indexService.upsertBatch(List.of(
                doc("d1", "Học bổng khuyến khích học tập kỳ 2025.1", "học_bổng khuyến_khích học_tập", "hoc_bong khuyen_khich hoc_tap"),
                doc("d2", "Thông báo học bổng tài trợ doanh nghiệp", "thông_báo học_bổng tài_trợ", "thong_bao hoc_bong tai_tro"),
                doc("d3", "Học bổng khuyến khích học tập kỳ 2025.1", "học_bổng khuyến_khích học_tập", "hoc_bong khuyen_khich hoc_tap"),
                doc("d4", "Trường Công nghệ thông tin và Truyền thông tuyển sinh", "trường công_nghệ_thông_tin truyền_thông", "truong cong_nghe_thong_tin truyen_thong"),
                doc("d5", "Quy chế đào tạo đại học chính quy 2025", "quy_chế đào_tạo đại_học", "quy_che dao_tao dai_hoc")
        ));
    }

    @AfterEach
    void tearDown() {
        if (indexService != null) {
            indexService.close();
        }
    }

    @Test
    void blankQueryReturnsEmptyList() {
        SuggestResponse resp = suggestService.suggest("   ", 8);
        assertThat(resp.suggestions()).isEmpty();
        assertThat(resp.query()).isEmpty();
    }

    @Test
    void matchesPrefixAndDiacriticFreeTitlesWithoutDuplicates() {
        SuggestResponse resp = suggestService.suggest("hoc b", 8);
        assertThat(resp.suggestions()).isNotEmpty();
        assertThat(resp.suggestions().get(0).text())
                .isEqualTo("Học bổng khuyến khích học tập kỳ 2025.1");
        assertThat(resp.suggestions().stream().map(SuggestResponse.SuggestionItem::text))
                .doesNotHaveDuplicates()
                .contains("Thông báo học bổng tài trợ doanh nghiệp");
        assertThat(resp.tookMs()).isLessThan(30L);
    }

    @Test
    void matchesAccentedPrefixAgainstAsciiIndex() {
        SuggestResponse resp = suggestService.suggest("học b", 8);
        assertThat(resp.suggestions())
                .extracting(SuggestResponse.SuggestionItem::text)
                .contains(
                        "Học bổng khuyến khích học tập kỳ 2025.1",
                        "Thông báo học bổng tài trợ doanh nghiệp"
                );
    }

    @Test
    void combinesSynonymsAndAbbreviationsWithTitles() {
        SuggestResponse resp = suggestService.suggest("cntt", 8);
        assertThat(resp.suggestions()).isNotEmpty();
        assertThat(resp.suggestions())
                .extracting(SuggestResponse.SuggestionItem::text)
                .anySatisfy(text -> assertThat(text.toLowerCase()).contains("công nghệ thông tin"));
        assertThat(resp.suggestions())
                .extracting(SuggestResponse.SuggestionItem::source)
                .contains("synonym");
    }

    @Test
    void respectsLimitAndClampsBounds() {
        SuggestResponse limited = suggestService.suggest("hoc", 1);
        assertThat(limited.suggestions()).hasSize(1);
        assertThat(suggestService.clampLimit(0)).isEqualTo(SuggestService.DEFAULT_LIMIT);
        assertThat(suggestService.clampLimit(999)).isEqualTo(SuggestService.MAX_LIMIT);
    }

    @Test
    void truncatesOverlongQueriesSafely() {
        String overlong = "hoc bong sinh vien ".repeat(15);
        SuggestResponse resp = suggestService.suggest(overlong, 8);
        assertThat(resp.query().length()).isLessThanOrEqualTo(SuggestService.MAX_QUERY_LENGTH);
        assertThat(resp.tookMs()).isLessThan(30L);
    }

    private BatchDocumentItem doc(String id, String titleRaw, String titleSeg, String titleAscii) {
        return new BatchDocumentItem(
                id,
                "https://hust.edu.vn/" + id,
                "hust.edu.vn",
                "html",
                titleRaw,
                titleSeg,
                titleAscii,
                "Nội dung mẫu " + titleRaw,
                "nội_dung mẫu",
                "noi_dung mau",
                false,
                1735689600000L,
                1735689700000L
        );
    }
}
