package vn.edu.hust.search.controller;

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
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.security.InternalApiKeyValidator;

import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

import static org.assertj.core.api.Assertions.assertThat;
import static org.hamcrest.Matchers.containsString;
import static org.hamcrest.Matchers.not;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class SearchControllerTest {

    private static final String TEST_API_KEY = "test-search-secret-key";

    private static HttpServer stubServer;
    private static final AtomicLong TOKENIZE_DELAY_MS = new AtomicLong(0);
    private static final AtomicInteger TOKENIZE_CALL_COUNT = new AtomicInteger(0);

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
                TOKENIZE_CALL_COUNT.incrementAndGet();
                long delayMs = TOKENIZE_DELAY_MS.get();
                if (delayMs > 0) {
                    try {
                        Thread.sleep(delayMs);
                    } catch (InterruptedException e) {
                        Thread.currentThread().interrupt();
                    }
                }
                String reqBody = new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8);
                String respJson;
                if (reqBody.contains("học bổng")) {
                    respJson = """
                            {"segmented":"học_bổng bách_khoa","ascii":"hoc_bong bach_khoa","tokens":["học_bổng","bách_khoa"],"ascii_tokens":["hoc_bong","bach_khoa"]}
                            """;
                } else if (reqBody.contains("hoc bong")) {
                    respJson = """
                            {"segmented":"hoc_bong bach_khoa","ascii":"hoc_bong bach_khoa","tokens":["hoc_bong","bach_khoa"],"ascii_tokens":["hoc_bong","bach_khoa"]}
                            """;
                } else {
                    respJson = """
                            {"segmented":"tuyển_sinh","ascii":"tuyen_sinh","tokens":["tuyển_sinh"],"ascii_tokens":["tuyen_sinh"]}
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
        registry.add("app.crawler-nlp.timeout-ms", () -> "250");
        registry.add("app.internal-api-key", () -> TEST_API_KEY);
        Path tempIndexDir = Files.createTempDirectory("hust-search-test-index");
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
    void setUp() throws Exception {
        TOKENIZE_DELAY_MS.set(0);
        TOKENIZE_CALL_COUNT.set(0);
        crawlerNlpClient.clearCache();
        indexService.deleteBatch(List.of("doc-hb-title", "doc-hb-content", "doc-ts-pdf"));

        List<Map<String, Object>> docs = List.of(
                doc("doc-hb-title", "https://ctsv.hust.edu.vn/hoc-bong-2025", "ctsv.hust.edu.vn", "html",
                        "Thông báo Học bổng Bách khoa 2025",
                        "thông_báo học_bổng bách_khoa 2025",
                        "thong_bao hoc_bong bach_khoa 2025",
                        "Sinh viên xuất sắc được xét cấp học bổng Bách khoa học kỳ 1 năm 2025.",
                        "sinh_viên xuất_sắc được xét cấp học_bổng bách_khoa học_kỳ 1 năm 2025",
                        "sinh_vien xuat_sac duoc xet cap hoc_bong bach_khoa hoc_ky 1 nam 2025",
                        1735689600000L), // 2025-01-01T00:00:00Z
                doc("doc-hb-content", "https://soict.hust.edu.vn/tin-tuc", "soict.hust.edu.vn", "html",
                        "Tin tức hoạt động sinh viên trường CNTT",
                        "tin_tức hoạt_động sinh_viên trường cntt",
                        "tin_tuc hoat_dong sinh_vien truong cntt",
                        "Chương trình hỗ trợ sinh viên và quỹ học bổng doanh nghiệp tại Bách khoa.",
                        "chương_trình hỗ_trợ sinh_viên và quỹ học_bổng doanh_nghiệp tại bách_khoa",
                        "chuong_trinh ho_tro sinh_vien va quy hoc_bong doanh_nghiep tai bach_khoa",
                        1704067200000L), // 2024-01-01T00:00:00Z
                doc("doc-ts-pdf", "https://ts.hust.edu.vn/de-an-2025.pdf", "ts.hust.edu.vn", "pdf",
                        "Đề án Tuyển sinh đại học 2025",
                        "đề_án tuyển_sinh đại_học 2025",
                        "de_an tuyen_sinh dai_hoc 2025",
                        "Chi tiết phương thức tuyển sinh và chỉ tiêu các ngành đào tạo.",
                        "chi_tiết phương_thức tuyển_sinh và chỉ_tiêu các ngành đào_tạo",
                        "chi_tiet phuong_thuc tuyen_sinh va chi_tieu cac nganh dao_tao",
                        1738368000000L)  // 2025-02-01T00:00:00Z
        );

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", docs))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(3));
    }

    @Test
    void ranksTitleMatchAboveContentMatchAndHighlightsCleanlyWithoutUnderscores() throws Exception {
        mockMvc.perform(get("/api/search")
                        .param("q", "học bổng bách khoa")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2))
                .andExpect(jsonPath("$.items[0].docId").value("doc-hb-title"))
                .andExpect(jsonPath("$.items[1].docId").value("doc-hb-content"))
                .andExpect(jsonPath("$.items[0].titleHighlighted", containsString("<mark>Học bổng</mark>")))
                .andExpect(jsonPath("$.items[0].titleHighlighted", containsString("<mark>Bách khoa</mark>")))
                .andExpect(jsonPath("$.items[0].introSnippet").value(""))
                .andExpect(jsonPath("$.items[0].snippet", containsString("<mark>học bổng</mark>")))
                .andExpect(jsonPath("$.items[0].snippet", not(containsString("_"))))
                .andExpect(jsonPath("$.debug.segmentedQuery").value("học_bổng bách_khoa"))
                .andExpect(jsonPath("$.debug.tokenizerFallback").value(false))
                .andExpect(jsonPath("$.debug.fieldBoosts.title").value(3.0))
                .andExpect(jsonPath("$.debug.fieldBoosts.intro").value(1.8))
                .andExpect(jsonPath("$.debug.fieldBoosts.content").value(1.0));

        // Second identical query should hit LRU cache and not call /tokenize again
        int callsAfterFirst = TOKENIZE_CALL_COUNT.get();
        mockMvc.perform(get("/api/search").param("q", "học bổng bách khoa"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2));
        assertThat(TOKENIZE_CALL_COUNT.get()).isEqualTo(callsAfterFirst);
    }

    @Test
    void supportsDiacriticFreeSearchViaAsciiFields() throws Exception {
        mockMvc.perform(get("/api/search")
                        .param("q", "hoc bong bach khoa")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2))
                .andExpect(jsonPath("$.items[0].docId").value("doc-hb-title"))
                .andExpect(jsonPath("$.items[0].snippet", containsString("<mark>học bổng</mark>")))
                .andExpect(jsonPath("$.debug.asciiQuery").value("hoc_bong bach_khoa"));
    }

    @Test
    void filtersBySubdomainDocTypeDateRangeAndPaginates() throws Exception {
        mockMvc.perform(get("/api/search")
                        .param("q", "học bổng bách khoa")
                        .param("subdomain", "soict.hust.edu.vn"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(1))
                .andExpect(jsonPath("$.items[0].docId").value("doc-hb-content"));

        mockMvc.perform(get("/api/search")
                        .param("q", "")
                        .param("docType", "pdf"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(1))
                .andExpect(jsonPath("$.items[0].docId").value("doc-ts-pdf"));

        mockMvc.perform(get("/api/search")
                        .param("q", "")
                        .param("fromDate", "2025-01-01")
                        .param("toDate", "2025-12-31")
                        .param("page", "0")
                        .param("size", "1"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2))
                .andExpect(jsonPath("$.items.length()").value(1))
                .andExpect(jsonPath("$.page").value(0))
                .andExpect(jsonPath("$.size").value(1));
    }

    @Test
    void returnsAccurateFacetsCounts() throws Exception {
        mockMvc.perform(get("/api/facets"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.subdomains.length()").value(3))
                .andExpect(jsonPath("$.docTypes[0].value").value("html"))
                .andExpect(jsonPath("$.docTypes[0].count").value(2))
                .andExpect(jsonPath("$.docTypes[1].value").value("pdf"))
                .andExpect(jsonPath("$.docTypes[1].count").value(1));
    }

    @Test
    void returnsCrossFilteredFacetsCounts() throws Exception {
        mockMvc.perform(get("/api/facets").param("subdomain", "ctsv.hust.edu.vn"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.subdomains.length()").value(3))
                .andExpect(jsonPath("$.docTypes.length()").value(1))
                .andExpect(jsonPath("$.docTypes[0].value").value("html"))
                .andExpect(jsonPath("$.docTypes[0].count").value(1));

        mockMvc.perform(get("/api/facets").param("docType", "pdf"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.subdomains.length()").value(1))
                .andExpect(jsonPath("$.subdomains[0].value").value("ts.hust.edu.vn"))
                .andExpect(jsonPath("$.subdomains[0].count").value(1))
                .andExpect(jsonPath("$.docTypes.length()").value(2))
                .andExpect(jsonPath("$.docTypes[0].value").value("html"))
                .andExpect(jsonPath("$.docTypes[0].count").value(2))
                .andExpect(jsonPath("$.docTypes[1].value").value("pdf"))
                .andExpect(jsonPath("$.docTypes[1].count").value(1));

        mockMvc.perform(get("/api/facets").param("q", "học bổng bách khoa"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.subdomains.length()").value(2))
                .andExpect(jsonPath("$.subdomains[0].value").value("ctsv.hust.edu.vn"))
                .andExpect(jsonPath("$.subdomains[0].count").value(1))
                .andExpect(jsonPath("$.subdomains[1].value").value("soict.hust.edu.vn"))
                .andExpect(jsonPath("$.subdomains[1].count").value(1))
                .andExpect(jsonPath("$.docTypes.length()").value(1))
                .andExpect(jsonPath("$.docTypes[0].value").value("html"))
                .andExpect(jsonPath("$.docTypes[0].count").value(2));

        mockMvc.perform(get("/api/facets")
                        .param("fromDate", "2025-01-01")
                        .param("toDate", "2025-12-31"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.subdomains.length()").value(2))
                .andExpect(jsonPath("$.docTypes.length()").value(2))
                .andExpect(jsonPath("$.docTypes[0].value").value("html"))
                .andExpect(jsonPath("$.docTypes[0].count").value(1))
                .andExpect(jsonPath("$.docTypes[1].value").value("pdf"))
                .andExpect(jsonPath("$.docTypes[1].count").value(1));
    }

    @Test
    void fallsBackGracefullyWhenTokenizerTimesOut() throws Exception {
        TOKENIZE_DELAY_MS.set(600);

        mockMvc.perform(get("/api/search")
                        .param("q", "2025")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(2))
                .andExpect(jsonPath("$.debug.tokenizerFallback").value(true))
                .andExpect(jsonPath("$.debug.segmentedQuery").value("2025"));
    }

    private Map<String, Object> doc(
            String docId,
            String url,
            String subdomain,
            String docType,
            String titleRaw,
            String titleSeg,
            String titleAscii,
            String contentRaw,
            String contentSeg,
            String contentAscii,
            long publishedAt
    ) {
        Map<String, Object> m = new HashMap<>();
        m.put("doc_id", docId);
        m.put("url", url);
        m.put("subdomain", subdomain);
        m.put("doc_type", docType);
        m.put("title_raw", titleRaw);
        m.put("title_segmented", titleSeg);
        m.put("title_ascii", titleAscii);
        m.put("content_raw", contentRaw);
        m.put("content_segmented", contentSeg);
        m.put("content_ascii", contentAscii);
        m.put("is_scanned", false);
        m.put("published_at", publishedAt);
        m.put("crawled_at", publishedAt + 1000L);
        return m;
    }
}
