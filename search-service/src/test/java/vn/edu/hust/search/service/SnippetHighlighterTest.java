package vn.edu.hust.search.service;

import org.junit.jupiter.api.Test;

import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;

class SnippetHighlighterTest {

    private final SnippetHighlighter highlighter = new SnippetHighlighter();

    @Test
    void highlightFullPreservesLongTitlesAndHighlightsAccentedAndAsciiTerms() {
        String longTitle = "Thông báo tuyển sinh đại học chính quy năm 2025 của Đại học Bách khoa Hà Nội "
                + "dành cho thí sinh đạt giải học sinh giỏi quốc gia, chứng chỉ quốc tế SAT/ACT/IELTS "
                + "và xét tuyển tài năng theo đề án tuyển sinh đã được công bố chính thức trên cổng thông tin điện tử";
        assertThat(longTitle.length()).isGreaterThan(240);

        String highlighted = highlighter.highlightFull(longTitle, List.of("tuyển_sinh", "bach_khoa"));

        assertThat(highlighted).doesNotEndWith("...");
        assertThat(highlighted).contains("<mark>tuyển sinh</mark>");
        assertThat(highlighted).contains("<mark>Bách khoa</mark>");
        assertThat(highlighted).doesNotContain("_");
    }

    @Test
    void buildSnippetSupportsCustomMaxLengthAndEscapesXssPayloads() {
        String raw = "Giới thiệu <script>alert('xss')</script> chương trình học bổng tài năng "
                + "tại <img src=x onerror=alert(1)> Đại học Bách khoa Hà Nội dành cho sinh viên.";

        String snippet = highlighter.buildSnippet(raw, List.of("học_bổng", "script"), 160);

        assertThat(snippet).contains("<mark>học bổng</mark>");
        assertThat(snippet).contains("&lt;<mark>script</mark>&gt;alert(&#39;xss&#39;)&lt;/<mark>script</mark>&gt;");
        assertThat(snippet).doesNotContain("<script>");
        assertThat(snippet).doesNotContain("</script>");
        assertThat(snippet).doesNotContain("<img");
    }

    @Test
    void returnsEmptyStringForNullOrBlankRawInput() {
        assertThat(highlighter.buildSnippet(null, List.of("học_bổng"))).isEmpty();
        assertThat(highlighter.buildSnippet("   ", List.of("học_bổng"))).isEmpty();
        assertThat(highlighter.highlightFull(null, List.of("học_bổng"))).isEmpty();
        assertThat(highlighter.highlightFull("", List.of("học_bổng"))).isEmpty();
    }
}
