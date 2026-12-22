package vn.edu.hust.search.controller;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.sun.net.httpserver.HttpServer;
import org.junit.jupiter.api.AfterAll;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.autoconfigure.web.servlet.AutoConfigureMockMvc;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.http.MediaType;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.MvcResult;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.security.InternalApiKeyValidator;

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;

import static org.assertj.core.api.Assertions.assertThat;
import static org.hamcrest.Matchers.containsString;
import static org.hamcrest.Matchers.not;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class ThreePartRankingIntegrationTest {

    private static final String TEST_API_KEY = "test-3part-secret-key";
    private static HttpServer stubServer;

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @Autowired
    private LuceneIndexService indexService;

    @Autowired
    private CrawlerNlpClient crawlerNlpClient;

    @DynamicPropertySource
    static void configureProperties(DynamicPropertyRegistry registry) throws IOException {
        if (stubServer == null) {
            stubServer = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
            stubServer.createContext("/health", exchange -> {
                byte[] body = "{\"status\":\"UP\"}".getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().add("Content-Type", "application/json");
                exchange.sendResponseHeaders(200, body.length);
                try (OutputStream os = exchange.getResponseBody()) {
                    os.write(body);
                }
            });
            stubServer.createContext("/tokenize", exchange -> {
                String reqBody = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                String respJson;
                if (reqBody.contains("tuyển sinh")) {
                    respJson = """
                            {"segmented":"tuyển_sinh","ascii":"tuyen_sinh","tokens":["tuyển_sinh"],"ascii_tokens":["tuyen_sinh"]}
                            """;
                } else {
                    respJson = """
                            {"segmented":"tuyen_sinh","ascii":"tuyen_sinh","tokens":["tuyen_sinh"],"ascii_tokens":["tuyen_sinh"]}
                            """;
                }
                byte[] bytes = respJson.getBytes(StandardCharsets.UTF_8);
                exchange.getResponseHeaders().add("Content-Type", "application/json");
                exchange.sendResponseHeaders(200, bytes.length);
                try (OutputStream os = exchange.getResponseBody()) {
                    os.write(bytes);
                }
            });
            stubServer.setExecutor(Executors.newCachedThreadPool());
            stubServer.start();
        }
        registry.add("app.crawler-nlp.base-url",
                () -> "http://127.0.0.1:" + stubServer.getAddress().getPort());
        registry.add("app.internal-api-key", () -> TEST_API_KEY);
        Path tempIndexDir = Files.createTempDirectory("hust-3part-test-index");
        registry.add("app.lucene.index-path", tempIndexDir::toString);
    }

    @AfterAll
    static void stopStubServer() {
        if (stubServer != null) {
            stubServer.stop(0);
            stubServer = null;
        }
    }

    @BeforeEach
    void setupDocs() throws Exception {
        crawlerNlpClient.clearCache();
        indexService.deleteBatch(List.of(
                "doc-title", "doc-intro", "doc-content", "doc-xss", "doc-legacy",
                "doc-hub-page", "doc-article-page", "doc-pdf-page"
        ));

        List<Map<String, Object>> docs = List.of(
                threePartDoc("doc-content",
                        "Thông báo đào tạo đại học", "thông_báo đào_tạo đại_học", "thong_bao dao_tao dai_hoc",
                        "Giới thiệu chương trình đào tạo", "giới_thiệu chương_trình đào_tạo", "gioi_thieu chuong_trinh dao_tao",
                        "Chi tiết tuyển sinh đại học", "chi_tiết tuyển_sinh đại_học", "chi_tiet tuyen_sinh dai_hoc"),
                threePartDoc("doc-intro",
                        "Thông báo đào tạo đại học", "thông_báo đào_tạo đại_học", "thong_bao dao_tao dai_hoc",
                        "Giới thiệu tuyển sinh đại học", "giới_thiệu tuyển_sinh đại_học", "gioi_thieu tuyen_sinh dai_hoc",
                        "Chi tiết chương trình đào tạo", "chi_tiết chương_trình đào_tạo", "chi_tiet chuong_trinh dao_tao"),
                threePartDoc("doc-title",
                        "Thông báo tuyển sinh đại học", "thông_báo tuyển_sinh đại_học", "thong_bao tuyen_sinh dai_hoc",
                        "Giới thiệu chương trình đào tạo", "giới_thiệu chương_trình đào_tạo", "gioi_thieu chuong_trinh dao_tao",
                        "Chi tiết chương trình đào tạo", "chi_tiết chương_trình đào_tạo", "chi_tiet chuong_trinh dao_tao")
        );

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", docs))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(3));
    }

    @Test
    void ranksTitleAboveIntroAboveContentForAccentedAndAsciiQueriesAndReturnsOrderedFieldBoosts() throws Exception {
        MvcResult accentedResult = mockMvc.perform(get("/api/search")
                        .param("q", "tuyển sinh")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(3))
                .andExpect(jsonPath("$.items[0].docId").value("doc-title"))
                .andExpect(jsonPath("$.items[1].docId").value("doc-intro"))
                .andExpect(jsonPath("$.items[2].docId").value("doc-content"))
                .andExpect(jsonPath("$.items[0].titleHighlighted").value("Thông báo <mark>tuyển sinh</mark> đại học"))
                .andExpect(jsonPath("$.items[1].introSnippet").value("Giới thiệu <mark>tuyển sinh</mark> đại học"))
                .andExpect(jsonPath("$.items[2].snippet").value("Chi tiết <mark>tuyển sinh</mark> đại học"))
                .andReturn();

        JsonNode root = objectMapper.readTree(accentedResult.getResponse().getContentAsString(StandardCharsets.UTF_8));
        JsonNode fieldBoosts = root.path("debug").path("fieldBoosts");
        List<String> keys = new ArrayList<>();
        fieldBoosts.fieldNames().forEachRemaining(keys::add);
        assertThat(keys).containsExactly("title", "title_ascii", "intro", "intro_ascii", "content", "content_ascii");
        assertThat(fieldBoosts.get("title").floatValue()).isEqualTo(3.0f);
        assertThat(fieldBoosts.get("title_ascii").floatValue()).isEqualTo(1.2f);
        assertThat(fieldBoosts.get("intro").floatValue()).isEqualTo(1.8f);
        assertThat(fieldBoosts.get("intro_ascii").floatValue()).isEqualTo(0.7f);
        assertThat(fieldBoosts.get("content").floatValue()).isEqualTo(1.0f);
        assertThat(fieldBoosts.get("content_ascii").floatValue()).isEqualTo(0.4f);

        // Diacritic-free query also ranks title_ascii > intro_ascii > content_ascii
        mockMvc.perform(get("/api/search")
                        .param("q", "tuyen sinh"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(3))
                .andExpect(jsonPath("$.items[0].docId").value("doc-title"))
                .andExpect(jsonPath("$.items[1].docId").value("doc-intro"))
                .andExpect(jsonPath("$.items[2].docId").value("doc-content"));
    }

    @Test
    void highlightsIntroAndTitleSafelyWithXssEscapingAndPreservesLegacyPayloadCompatibility() throws Exception {
        indexService.deleteBatch(List.of("doc-title", "doc-intro", "doc-content"));

        Map<String, Object> xssDoc = threePartDoc(
                "doc-xss",
                "Đề án <script>alert('title')</script> tuyển sinh 2025",
                "đề_án tuyển_sinh 2025",
                "de_an tuyen_sinh 2025",
                "Sapo <script>alert('intro')</script> tuyển sinh đại học Bách khoa",
                "sapo tuyển_sinh đại_học bách_khoa",
                "sapo tuyen_sinh dai_hoc bach_khoa",
                "Nội dung <script>alert('body')</script> thông tin tuyển sinh chi tiết",
                "nội_dung thông_tin tuyển_sinh chi_tiết",
                "noi_dung thong_tin tuyen_sinh chi_tiet"
        );

        Map<String, Object> legacyDoc = new HashMap<>();
        legacyDoc.put("doc_id", "doc-legacy");
        legacyDoc.put("url", "https://hust.edu.vn/legacy");
        legacyDoc.put("subdomain", "hust.edu.vn");
        legacyDoc.put("doc_type", "html");
        legacyDoc.put("title_raw", "Cổng thông tin cũ");
        legacyDoc.put("title_segmented", "cổng thông_tin cũ");
        legacyDoc.put("title_ascii", "cong thong_tin cu");
        legacyDoc.put("content_raw", "Thông tin tuyển sinh từ payload cũ không có trường intro.");
        legacyDoc.put("content_segmented", "thông_tin tuyển_sinh từ payload cũ");
        legacyDoc.put("content_ascii", "thong_tin tuyen_sinh tu payload cu");
        legacyDoc.put("is_scanned", false);
        legacyDoc.put("published_at", 1735689600000L);
        legacyDoc.put("crawled_at", 1735689700000L);

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(xssDoc, legacyDoc)))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(2));

        mockMvc.perform(get("/api/search").param("q", "tuyển sinh"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2))
                .andExpect(jsonPath("$.items[0].docId").value("doc-xss"))
                .andExpect(jsonPath("$.items[0].titleHighlighted", containsString("<mark>tuyển sinh</mark>")))
                .andExpect(jsonPath("$.items[0].titleHighlighted", containsString("&lt;script&gt;alert(&#39;title&#39;)&lt;/script&gt;")))
                .andExpect(jsonPath("$.items[0].titleHighlighted", not(containsString("<script>"))))
                .andExpect(jsonPath("$.items[0].introSnippet", containsString("<mark>tuyển sinh</mark>")))
                .andExpect(jsonPath("$.items[0].introSnippet", containsString("&lt;script&gt;alert(&#39;intro&#39;)&lt;/script&gt;")))
                .andExpect(jsonPath("$.items[0].introSnippet", not(containsString("<script>"))))
                .andExpect(jsonPath("$.items[0].snippet", containsString("<mark>tuyển sinh</mark>")))
                .andExpect(jsonPath("$.items[0].snippet", not(containsString("<script>"))))
                .andExpect(jsonPath("$.items[1].docId").value("doc-legacy"))
                .andExpect(jsonPath("$.items[1].introSnippet").value(""))
                .andExpect(jsonPath("$.items[1].titleHighlighted").value("Cổng thông tin cũ"))
                .andExpect(jsonPath("$.items[1].snippet", containsString("<mark>tuyển sinh</mark>")));
    }

    @Test
    void ranksArticlesAndPdfsAboveHubHomepagesWhileKeepingHubInResults() throws Exception {
        indexService.deleteBatch(List.of("doc-title", "doc-intro", "doc-content"));

        Map<String, Object> hubDoc = threePartDoc(
                "doc-hub-page",
                "Cổng thông tin tuyển sinh tuyển sinh tuyển sinh",
                "cổng thông_tin tuyển_sinh tuyển_sinh tuyển_sinh",
                "cong thong_tin tuyen_sinh tuyen_sinh tuyen_sinh",
                "Tuyển sinh đại học tuyển sinh",
                "tuyển_sinh đại_học tuyển_sinh",
                "tuyen_sinh dai_hoc tuyen_sinh",
                "Tuyển sinh Bách khoa Hà Nội tuyển sinh",
                "tuyển_sinh bách_khoa hà_nội tuyển_sinh",
                "tuyen_sinh bach_khoa ha_noi tuyen_sinh"
        );
        hubDoc.put("url", "https://ts-hn.hust.edu.vn/");
        hubDoc.put("subdomain", "ts-hn.hust.edu.vn");

        Map<String, Object> articleDoc = threePartDoc(
                "doc-article-page",
                "Thông báo tuyển sinh đại học 2026",
                "thông_báo tuyển_sinh đại_học 2026",
                "thong_bao tuyen_sinh dai_hoc 2026",
                "Chi tiết chỉ tiêu các ngành",
                "chi_tiết chỉ_tiêu các ngành",
                "chi_tiet chi_tieu cac nganh",
                "Hướng dẫn đăng ký xét tuyển tại Bách khoa Hà Nội",
                "hướng_dẫn đăng_ký xét tuyển tại bách_khoa hà_nội",
                "huong_dan dang_ky xet tuyen tai bach_khoa ha_noi"
        );
        articleDoc.put("url", "https://ts.hust.edu.vn/tin-tuc/thong-bao-tuyen-sinh-2026.html");
        articleDoc.put("subdomain", "ts.hust.edu.vn");

        Map<String, Object> pdfDoc = threePartDoc(
                "doc-pdf-page",
                "Đề án tuyển sinh năm 2026",
                "đề_án tuyển_sinh năm 2026",
                "de_an tuyen_sinh nam 2026",
                "Văn bản chính thức",
                "văn_bản chính_thức",
                "van_ban chinh_thuc",
                "Nội dung đề án chi tiết",
                "nội_dung đề_án chi_tiết",
                "noi_dung de_an chi_tiet"
        );
        pdfDoc.put("url", "https://ts.hust.edu.vn/uploads/de-an-tuyen-sinh-2026.pdf");
        pdfDoc.put("subdomain", "ts.hust.edu.vn");
        pdfDoc.put("doc_type", "pdf");

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(hubDoc, articleDoc, pdfDoc)))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(3));

        mockMvc.perform(get("/api/search").param("q", "tuyển sinh"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(3))
                .andExpect(jsonPath("$.items[2].docId").value("doc-hub-page"));
    }

    private Map<String, Object> threePartDoc(
            String docId,
            String titleRaw, String titleSeg, String titleAscii,
            String introRaw, String introSeg, String introAscii,
            String contentRaw, String contentSeg, String contentAscii
    ) {
        Map<String, Object> m = new HashMap<>();
        m.put("doc_id", docId);
        m.put("url", "https://ts.hust.edu.vn/" + docId);
        m.put("subdomain", "ts.hust.edu.vn");
        m.put("doc_type", "html");
        m.put("title_raw", titleRaw);
        m.put("title_segmented", titleSeg);
        m.put("title_ascii", titleAscii);
        m.put("intro_raw", introRaw);
        m.put("intro_segmented", introSeg);
        m.put("intro_ascii", introAscii);
        m.put("content_raw", contentRaw);
        m.put("content_segmented", contentSeg);
        m.put("content_ascii", contentAscii);
        m.put("is_scanned", false);
        m.put("published_at", 1735689600000L);
        m.put("crawled_at", 1735689700000L);
        return m;
    }
}
