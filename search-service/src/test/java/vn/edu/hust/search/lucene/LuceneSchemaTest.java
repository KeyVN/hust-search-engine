package vn.edu.hust.search.lucene;

import org.apache.lucene.document.Document;
import org.junit.jupiter.api.Test;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.dto.SearchResponse;

import java.text.Normalizer;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;

class LuceneSchemaTest {

    @Test
    void legacy13ArgBatchDocumentItemDefaultsIntroFieldsToNullAndMapsSafely() {
        BatchDocumentItem legacyItem = new BatchDocumentItem(
                "doc-legacy",
                "https://hust.edu.vn/legacy",
                "hust.edu.vn",
                "html",
                "Thông báo tuyển sinh",
                "thông_báo tuyển_sinh",
                "thong_bao tuyen_sinh",
                "Nội dung thông báo",
                "nội_dung thông_báo",
                "noi_dung thong_bao",
                false,
                1700000000000L,
                1700000100000L
        );

        assertThat(legacyItem.introRaw()).isNull();
        assertThat(legacyItem.introSegmented()).isNull();
        assertThat(legacyItem.introAscii()).isNull();

        Document luceneDoc = LuceneSchema.toLuceneDocument(legacyItem);
        assertThat(luceneDoc.get(LuceneSchema.INTRO_RAW)).isEmpty();
        assertThat(luceneDoc.getField(LuceneSchema.INTRO).stringValue()).isEmpty();
        assertThat(luceneDoc.getField(LuceneSchema.INTRO_ASCII).stringValue()).isEmpty();
    }

    @Test
    void introFieldsApplyNfcAndNullSafeFallbacks() {
        String decomposedIntro = Normalizer.normalize("Đào tạo Đại học Bách khoa", Normalizer.Form.NFD);
        BatchDocumentItem item = new BatchDocumentItem(
                "doc-intro-fallback",
                "https://hust.edu.vn/intro",
                "hust.edu.vn",
                "html",
                "Tiêu đề",
                "tiêu_đề",
                "tieu_de",
                "Nội dung",
                "nội_dung",
                "noi_dung",
                false,
                1700000000000L,
                1700000100000L,
                decomposedIntro,
                "   ",
                ""
        );

        Document doc = LuceneSchema.toLuceneDocument(item);
        String expectedNfc = Normalizer.normalize("Đào tạo Đại học Bách khoa", Normalizer.Form.NFC);

        assertThat(doc.get(LuceneSchema.INTRO_RAW)).isEqualTo(expectedNfc);
        assertThat(doc.getField(LuceneSchema.INTRO).stringValue()).isEqualTo(expectedNfc);
        assertThat(doc.getField(LuceneSchema.INTRO_ASCII).stringValue()).isEqualTo("Dao tao Dai hoc Bach khoa");
    }

    @Test
    void asciiFieldsSplitUnderscoresIntoSpaces() {
        BatchDocumentItem item = new BatchDocumentItem(
                "doc-ascii-underscore",
                "https://hust.edu.vn/hoc-bong",
                "hust.edu.vn",
                "html",
                "Thông báo học bổng sinh viên",
                "thông_báo học_bổng sinh_viên",
                "thong_bao hoc_bong   sinh_vien",
                "Đại học Bách khoa Hà Nội",
                "đại_học bách_khoa hà_nội",
                "dai_hoc bach_khoa ha_noi",
                false,
                1700000000000L,
                1700000100000L,
                "Giới thiệu học bổng khuyến khích",
                "giới_thiệu học_bổng khuyến_khích",
                ""
        );

        Document doc = LuceneSchema.toLuceneDocument(item);

        assertThat(doc.getField(LuceneSchema.TITLE_ASCII).stringValue()).isEqualTo("thong bao hoc bong sinh vien");
        assertThat(doc.getField(LuceneSchema.INTRO_ASCII).stringValue()).isEqualTo("gioi thieu hoc bong khuyen khich");
        assertThat(doc.getField(LuceneSchema.CONTENT_ASCII).stringValue()).isEqualTo("dai hoc bach khoa ha noi");
    }

    @Test
    void legacySearchResponseConstructorsMaintainBackwardCompatibility() {
        SearchResponse.SearchResultItem legacyResult = new SearchResponse.SearchResultItem(
                "doc-1",
                "https://hust.edu.vn/1",
                "hust.edu.vn",
                "html",
                "Tiêu đề",
                "Trích đoạn",
                1.5f,
                1700000000000L,
                1700000100000L,
                false
        );
        assertThat(legacyResult.introSnippet()).isEmpty();
        assertThat(legacyResult.titleHighlighted()).isEmpty();

        SearchResponse.SearchDebugInfo legacyDebug = new SearchResponse.SearchDebugInfo(
                "học_bổng",
                "hoc_bong",
                List.of(),
                List.of(),
                false
        );
        assertThat(legacyDebug.fieldBoosts().keySet())
                .containsExactly("title", "title_ascii", "intro", "intro_ascii", "content", "content_ascii");
        assertThat(legacyDebug.fieldBoosts())
                .containsEntry("title", 3.0f)
                .containsEntry("title_ascii", 1.2f)
                .containsEntry("intro", 1.8f)
                .containsEntry("intro_ascii", 0.7f)
                .containsEntry("content", 1.0f)
                .containsEntry("content_ascii", 0.4f);
    }

    @Test
    void detectsHubUrlsAndStoresIsHubField() {
        assertThat(LuceneSchema.isHubUrl("https://hust.edu.vn")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://hust.edu.vn/")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://fed.hust.edu.vn/vi")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://fed.hust.edu.vn/vi/")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://act.hust.edu.vn/en")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://act.hust.edu.vn/en/")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://ts.hust.edu.vn/index.html")).isTrue();
        assertThat(LuceneSchema.isHubUrl("https://ts.hust.edu.vn/index.php")).isTrue();

        assertThat(LuceneSchema.isHubUrl("https://ts.hust.edu.vn/tin-tuc/thong-bao")).isFalse();
        assertThat(LuceneSchema.isHubUrl("https://soict.hust.edu.vn/uploads/quy-dinh.pdf")).isFalse();
        assertThat(LuceneSchema.isHubUrl("https://sv-ctt.hust.edu.vn/#/thong-bao")).isFalse();
        assertThat(LuceneSchema.isHubUrl("https://apcat.hust.edu.vn/?p=341")).isFalse();

        BatchDocumentItem hubItem = new BatchDocumentItem(
                "doc-hub", "https://fed.hust.edu.vn/", "fed.hust.edu.vn", "html",
                "Khoa KH&CNGD", "khoa", "khoa", "Nội dung", "nội dung", "noi dung",
                false, 1700000000000L, 1700000100000L
        );
        BatchDocumentItem articleItem = new BatchDocumentItem(
                "doc-art", "https://fed.hust.edu.vn/vi/news/bai-1.html", "fed.hust.edu.vn", "html",
                "Bài 1", "bài 1", "bai 1", "Nội dung", "nội dung", "noi dung",
                false, 1700000000000L, 1700000100000L
        );
        assertThat(LuceneSchema.toLuceneDocument(hubItem).get(LuceneSchema.IS_HUB)).isEqualTo("true");
        assertThat(LuceneSchema.toLuceneDocument(articleItem).get(LuceneSchema.IS_HUB)).isEqualTo("false");
    }
}
