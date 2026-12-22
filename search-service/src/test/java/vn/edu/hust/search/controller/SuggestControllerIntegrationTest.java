package vn.edu.hust.search.controller;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.web.servlet.MockMvc;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.security.InternalApiKeyValidator;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;

import static org.hamcrest.Matchers.everyItem;
import static org.hamcrest.Matchers.greaterThanOrEqualTo;
import static org.hamcrest.Matchers.hasItem;
import static org.hamcrest.Matchers.lessThan;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class SuggestControllerIntegrationTest {

    private static final String TEST_API_KEY = "test-suggest-secret-key";

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @Autowired
    private LuceneIndexService indexService;

    @DynamicPropertySource
    static void configureProperties(DynamicPropertyRegistry registry) throws IOException {
        Path tempIndexDir = Files.createTempDirectory("hust-suggest-int-index");
        Path synFile = Files.createTempFile("hust-suggest-syn", ".txt");
        Files.writeString(synFile, """
                cntt => công_nghệ_thông_tin
                hust, bkhn => đại_học_bách_khoa_hà_nội
                """, StandardCharsets.UTF_8);

        registry.add("app.internal-api-key", () -> TEST_API_KEY);
        registry.add("app.lucene.index-path", tempIndexDir::toString);
        registry.add("app.synonyms.file-path", synFile::toString);
        // Deliberately point crawler-nlp to an unused port to verify /api/suggest makes zero external calls
        registry.add("app.crawler-nlp.base-url", () -> "http://127.0.0.1:1");
    }

    @BeforeEach
    void seedIndex() throws Exception {
        indexService.deleteBatch(List.of("s1", "s2", "s3"));

        List<Map<String, Object>> docs = List.of(
                Map.ofEntries(
                        Map.entry("doc_id", "s1"),
                        Map.entry("url", "https://hust.edu.vn/s1"),
                        Map.entry("subdomain", "hust.edu.vn"),
                        Map.entry("doc_type", "html"),
                        Map.entry("title_raw", "Tuyển sinh đại học Bách khoa Hà Nội 2025"),
                        Map.entry("title_segmented", "tuyển_sinh đại_học bách_khoa hà_nội 2025"),
                        Map.entry("title_ascii", "tuyen_sinh dai_hoc bach_khoa ha_noi 2025"),
                        Map.entry("content_raw", "Thông tin tuyển sinh"),
                        Map.entry("content_segmented", "thông_tin tuyển_sinh"),
                        Map.entry("content_ascii", "thong_tin tuyen_sinh"),
                        Map.entry("is_scanned", false)
                ),
                Map.ofEntries(
                        Map.entry("doc_id", "s2"),
                        Map.entry("url", "https://soict.hust.edu.vn/s2"),
                        Map.entry("subdomain", "soict.hust.edu.vn"),
                        Map.entry("doc_type", "html"),
                        Map.entry("title_raw", "Chương trình Công nghệ thông tin Việt Nhật"),
                        Map.entry("title_segmented", "chương_trình công_nghệ_thông_tin việt_nhật"),
                        Map.entry("title_ascii", "chuong_trinh cong_nghe_thong_tin viet_nhat"),
                        Map.entry("content_raw", "Đào tạo kỹ sư CNTT"),
                        Map.entry("content_segmented", "đào_tạo kỹ_sư cntt"),
                        Map.entry("content_ascii", "dao_tao ky_su cntt"),
                        Map.entry("is_scanned", false)
                ),
                Map.ofEntries(
                        Map.entry("doc_id", "s3"),
                        Map.entry("url", "https://ctt.hust.edu.vn/s3"),
                        Map.entry("subdomain", "ctt.hust.edu.vn"),
                        Map.entry("doc_type", "pdf"),
                        Map.entry("title_raw", "Thông báo học bổng sinh viên kỳ 1"),
                        Map.entry("title_segmented", "thông_báo học_bổng sinh_viên kỳ 1"),
                        Map.entry("title_ascii", "thong_bao hoc_bong sinh_vien ky 1"),
                        Map.entry("content_raw", "Hồ sơ xét học bổng"),
                        Map.entry("content_segmented", "hồ_sơ xét học_bổng"),
                        Map.entry("content_ascii", "ho_so xet hoc_bong"),
                        Map.entry("is_scanned", false)
                )
        );

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", docs))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(3));
    }

    @Test
    void suggestEndpointSupportsPrefixAsciiSynonymsAndLowLatency() throws Exception {
        // Warm up JVM/Lucene searcher once
        mockMvc.perform(get("/api/suggest").param("q", "tuyen").param("limit", "8"))
                .andExpect(status().isOk());

        mockMvc.perform(get("/api/suggest").param("q", "tuyen s").param("limit", "8"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.query").value("tuyen s"))
                .andExpect(jsonPath("$.tookMs").value(lessThan(30)))
                .andExpect(jsonPath("$.suggestions[*].text", hasItem("Tuyển sinh đại học Bách khoa Hà Nội 2025")));

        mockMvc.perform(get("/api/suggest").param("q", "cntt").param("limit", "8"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.tookMs").value(lessThan(30)))
                .andExpect(jsonPath("$.suggestions[*].source", hasItem("synonym")))
                .andExpect(jsonPath("$.suggestions[*].text", hasItem("công nghệ thông tin")));

        mockMvc.perform(get("/api/suggest").param("q", "").param("limit", "8"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.suggestions.length()").value(0))
                .andExpect(jsonPath("$.tookMs").value(greaterThanOrEqualTo(0)));
    }
}
