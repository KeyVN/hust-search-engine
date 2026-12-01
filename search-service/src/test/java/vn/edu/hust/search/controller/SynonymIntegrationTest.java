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

import static org.hamcrest.Matchers.hasItem;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class SynonymIntegrationTest {

    private static final String TEST_API_KEY = "test-synonym-secret-key";
    private static HttpServer stubServer;
    private static Path tempSynDir;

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
                String respJson = """
                        {"segmented":"cntt","ascii":"cntt","tokens":["cntt"],"ascii_tokens":["cntt"]}
                        """;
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
        tempSynDir = Files.createTempDirectory("hust-synonyms-test");
        Path tempIndexDir = Files.createTempDirectory("hust-syn-index");
        registry.add("app.crawler-nlp.base-url",
                () -> "http://127.0.0.1:" + stubServer.getAddress().getPort());
        registry.add("app.internal-api-key", () -> TEST_API_KEY);
        registry.add("app.lucene.index-path", tempIndexDir::toString);
        registry.add("app.synonyms.file-path", () -> tempSynDir.resolve("missing.txt").toString());
    }

    @AfterAll
    static void tearDown() {
        if (stubServer != null) {
            stubServer.stop(0);
            stubServer = null;
        }
    }

    @BeforeEach
    void setupDocs() throws Exception {
        crawlerNlpClient.clearCache();
        indexService.deleteBatch(List.of("doc-soict", "doc-cntt"));

        Map<String, Object> docSoict = new HashMap<>();
        docSoict.put("doc_id", "doc-soict");
        docSoict.put("url", "https://soict.hust.edu.vn/gioi-thieu");
        docSoict.put("subdomain", "soict.hust.edu.vn");
        docSoict.put("doc_type", "html");
        docSoict.put("title_raw", "Trường Công nghệ Thông tin và Truyền thông");
        docSoict.put("title_segmented", "trường công_nghệ_thông_tin và truyền_thông");
        docSoict.put("title_ascii", "truong cong_nghe_thong_tin va truyen_thong");
        docSoict.put("content_raw", "Đào tạo kỹ sư ngành công nghệ thông tin chất lượng cao tại Bách khoa.");
        docSoict.put("content_segmented", "đào_tạo kỹ_sư ngành công_nghệ_thông_tin chất_lượng_cao tại bách_khoa");
        docSoict.put("content_ascii", "dao_tao ky_su nganh cong_nghe_thong_tin chat_luong_cao tai bach_khoa");
        docSoict.put("is_scanned", false);
        docSoict.put("published_at", 1735689600000L);
        docSoict.put("crawled_at", 1735689700000L);

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(docSoict)))))
                .andExpect(status().isOk());
    }

    @Test
    void rejectsUnauthorizedReloadAndInvalidSyntaxWhilePreservingPreviousDictionary() throws Exception {
        // Unauthorized
        mockMvc.perform(post("/internal/synonyms/reload")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{}"))
                .andExpect(status().isUnauthorized());

        // Valid reload
        Path validFile = tempSynDir.resolve("valid.txt");
        Files.writeString(validFile, """
                # HUST abbreviation rules
                cntt => công_nghệ_thông_tin, soict
                hust, đại_học_bách_khoa_hà_nội
                """, StandardCharsets.UTF_8);

        mockMvc.perform(post("/internal/synonyms/reload")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("path", validFile.toString()))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.status").value("reloaded"))
                .andExpect(jsonPath("$.ruleCount").value(2))
                .andExpect(jsonPath("$.loadedAt").isNotEmpty());

        // Health reflects ruleCount = 2
        mockMvc.perform(get("/api/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.synonymRuleCount").value(2));

        // Invalid syntax: empty LHS around =>
        Path invalidArrowFile = tempSynDir.resolve("invalid_arrow.txt");
        Files.writeString(invalidArrowFile, "=> công_nghệ_thông_tin\n", StandardCharsets.UTF_8);

        mockMvc.perform(post("/internal/synonyms/reload")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("path", invalidArrowFile.toString()))))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.line").value(1));

        // Invalid syntax: empty token around comma
        Path invalidCommaFile = tempSynDir.resolve("invalid_comma.txt");
        Files.writeString(invalidCommaFile, "cntt, , soict\n", StandardCharsets.UTF_8);

        mockMvc.perform(post("/internal/synonyms/reload")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("path", invalidCommaFile.toString()))))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.line").value(1));

        // Previous valid dictionary must remain active (ruleCount still 2)
        mockMvc.perform(get("/api/health"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.synonymRuleCount").value(2));

        // Search with useSynonyms=false should NOT match doc-soict (only has công_nghệ_thông_tin)
        mockMvc.perform(get("/api/search")
                        .param("q", "cntt")
                        .param("useSynonyms", "false")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(0))
                .andExpect(jsonPath("$.debug.expandedSynonyms.length()").value(0));

        // Search with useSynonyms=true MUST expand cntt -> công_nghệ_thông_tin, soict and find doc-soict
        mockMvc.perform(get("/api/search")
                        .param("q", "cntt")
                        .param("useSynonyms", "true")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(1))
                .andExpect(jsonPath("$.items[0].docId").value("doc-soict"))
                .andExpect(jsonPath("$.debug.expandedSynonyms", hasItem("công_nghệ_thông_tin")));
    }
}
