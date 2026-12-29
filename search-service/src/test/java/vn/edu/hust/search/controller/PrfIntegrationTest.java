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
import static org.hamcrest.Matchers.not;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class PrfIntegrationTest {

    private static final String TEST_API_KEY = "test-prf-secret-key";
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
                        {"segmented":"học_bổng","ascii":"hoc_bong","tokens":["học_bổng"],"ascii_tokens":["hoc_bong"]}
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
        tempSynDir = Files.createTempDirectory("hust-prf-syn");
        Path synFile = tempSynDir.resolve("synonyms.txt");
        Files.writeString(synFile, "học_bổng => trợ_cấp\n", StandardCharsets.UTF_8);

        Path tempIndexDir = Files.createTempDirectory("hust-prf-index");
        registry.add("app.crawler-nlp.base-url",
                () -> "http://127.0.0.1:" + stubServer.getAddress().getPort());
        registry.add("app.internal-api-key", () -> TEST_API_KEY);
        registry.add("app.lucene.index-path", tempIndexDir::toString);
        registry.add("app.synonyms.file-path", synFile::toString);
    }

    @AfterAll
    static void tearDown() {
        if (stubServer != null) {
            stubServer.stop(0);
            stubServer = null;
        }
    }

    @BeforeEach
    void setupCorpus() throws Exception {
        crawlerNlpClient.clearCache();
        indexService.deleteBatch(List.of("doc-prf-1", "doc-prf-2", "doc-prf-intro", "doc-noise-1", "doc-noise-2", "doc-noise-3"));

        // 5 docs total: "bách_khoa" appears in 4/5 docs (df/N = 0.8 > 0.5 -> must be filtered out by PRF!)
        // doc-prf-1 has học_bổng + trợ_cấp + điểm_rèn_luyện + khuyến_khích + 2025 + a
        // doc-prf-2 has điểm_rèn_luyện + khuyến_khích (no học_bổng, no trợ_cấp) -> only retrieved via PRF Pass 2!
        List<Map<String, Object>> docs = List.of(
                doc("doc-prf-1", "Hướng dẫn xét học bổng",
                        "hướng_dẫn xét học_bổng", "huong_dan xet hoc_bong",
                        "Sinh viên Bách khoa nộp hồ sơ xét học bổng trợ cấp căn cứ điểm rèn luyện và khuyến khích 2025 a.",
                        "bách_khoa học_bổng trợ_cấp điểm_rèn_luyện điểm_rèn_luyện khuyến_khích khuyến_khích 2025 a",
                        "bach_khoa hoc_bong tro_cap diem_ren_luyen khuyen_khich 2025 a"),
                doc("doc-prf-2", "Quy định tính điểm rèn luyện và mức khuyến khích",
                        "quy_định tính điểm_rèn_luyện mức khuyến_khích", "quy_dinh tinh diem_ren_luyen muc khuyen_khich",
                        "Bảng tiêu chí đánh giá điểm rèn luyện và mức khuyến khích cho từng học kỳ.",
                        "tiêu_chí đánh_giá điểm_rèn_luyện mức khuyến_khích học_kỳ",
                        "tieu_chi danh_gia diem_ren_luyen muc khuyen_khich hoc_ky"),
                doc("doc-noise-1", "Lịch nghỉ lễ Bách khoa",
                        "lịch nghỉ_lễ bách_khoa", "lich nghi_le bach_khoa",
                        "Thông báo lịch nghỉ lễ toàn trường Bách khoa.",
                        "bách_khoa lịch nghỉ_lễ toàn_trường", "bach_khoa lich nghi_le toan_truong"),
                doc("doc-noise-2", "Bản đồ khuôn viên Bách khoa",
                        "bản_đồ khuôn_viên bách_khoa", "ban_do khuon_vien bach_khoa",
                        "Sơ đồ giảng đường và thư viện Bách khoa.",
                        "bách_khoa sơ_đồ giảng_đường thư_viện", "bach_khoa so_do giang_duong thu_vien"),
                doc("doc-noise-3", "Lịch sử phát triển Bách khoa",
                        "lịch_sử phát_triển bách_khoa", "lich_su phat_trien bach_khoa",
                        "Truyền thống đào tạo kỹ sư Bách khoa.",
                        "bách_khoa truyền_thống đào_tạo kỹ_sư", "bach_khoa truyen_thong dao_tao ky_su")
        );

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", docs))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(5));
    }

    @Test
    void prfPass2BoostsMatchingDocumentsWithoutQueryDriftAndExcludesNoiseTerms() throws Exception {
        // Without PRF: only doc-prf-1 matches "học bổng"
        mockMvc.perform(get("/api/search")
                        .param("q", "học bổng")
                        .param("useSynonyms", "true")
                        .param("usePrf", "false")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(1))
                .andExpect(jsonPath("$.items[0].docId").value("doc-prf-1"))
                .andExpect(jsonPath("$.debug.prfTerms.length()").value(0));

        // With PRF enabled (RM3 + MUST anti-drift): extracts điểm_rèn_luyện & khuyến_khích,
        // excludes học_bổng, trợ_cấp (synonym), bách_khoa (df/N = 0.8 > 0.5), 2025 (pure digits),
        // a (length < 2), and MUST NOT allow doc-prf-2 (zero match on base query) to drift into results!
        mockMvc.perform(get("/api/search")
                        .param("q", "học bổng")
                        .param("useSynonyms", "true")
                        .param("usePrf", "true")
                        .param("prfK", "5")
                        .param("prfM", "5")
                        .param("debug", "true"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.totalHits").value(1))
                .andExpect(jsonPath("$.items[0].docId").value("doc-prf-1"))
                .andExpect(jsonPath("$.items[*].docId", not(hasItem("doc-prf-2"))))
                .andExpect(jsonPath("$.debug.expandedSynonyms", hasItem("trợ_cấp")))
                .andExpect(jsonPath("$.debug.prfTerms", hasItem("điểm_rèn_luyện")))
                .andExpect(jsonPath("$.debug.prfTerms", hasItem("khuyến_khích")))
                .andExpect(jsonPath("$.debug.prfTerms", not(hasItem("học_bổng"))))
                .andExpect(jsonPath("$.debug.prfTerms", not(hasItem("trợ_cấp"))))
                .andExpect(jsonPath("$.debug.prfTerms", not(hasItem("bách_khoa"))))
                .andExpect(jsonPath("$.debug.prfTerms", not(hasItem("2025"))))
                .andExpect(jsonPath("$.debug.prfTerms", not(hasItem("a"))));
    }

    @Test
    void prfPass2ReranksDocsMatchingBaseQueryAndPrfTermsInIntroField() throws Exception {
        Map<String, Object> introDoc = doc(
                "doc-prf-intro",
                "Thông báo hỗ trợ học bổng sinh viên",
                "thông_báo hỗ_trợ học_bổng sinh_viên",
                "thong_bao ho_tro hoc_bong sinh_vien",
                "Nội dung hướng dẫn nộp hồ sơ trực tuyến.",
                "nội_dung hướng_dẫn nộp hồ_sơ trực_tuyến",
                "noi_dung huong_dan nop ho_so truc_tuyen"
        );
        introDoc.put("intro_raw", "Liên kết giới thiệu tiêu chí điểm rèn luyện và mức khuyến khích.");
        introDoc.put("intro_segmented", "liên_kết giới_thiệu tiêu_chí điểm_rèn_luyện và mức khuyến_khích");
        introDoc.put("intro_ascii", "lien_ket gioi_thieu tieu_chi diem_ren_luyen va muc khuyen_khich");

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(introDoc)))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(1));

        try {
            mockMvc.perform(get("/api/search")
                            .param("q", "học bổng")
                            .param("useSynonyms", "true")
                            .param("usePrf", "true")
                            .param("prfK", "5")
                            .param("prfM", "5")
                            .param("debug", "true"))
                    .andExpect(status().isOk())
                    .andExpect(jsonPath("$.totalHits").value(2))
                    .andExpect(jsonPath("$.items[*].docId", hasItem("doc-prf-1")))
                    .andExpect(jsonPath("$.items[*].docId", hasItem("doc-prf-intro")))
                    .andExpect(jsonPath("$.items[*].docId", not(hasItem("doc-prf-2"))));
        } finally {
            indexService.deleteBatch(List.of("doc-prf-intro"));
        }
    }

    private Map<String, Object> doc(
            String docId,
            String titleRaw,
            String titleSeg,
            String titleAscii,
            String contentRaw,
            String contentSeg,
            String contentAscii
    ) {
        Map<String, Object> m = new HashMap<>();
        m.put("doc_id", docId);
        m.put("url", "https://ctsv.hust.edu.vn/" + docId);
        m.put("subdomain", "ctsv.hust.edu.vn");
        m.put("doc_type", "html");
        m.put("title_raw", titleRaw);
        m.put("title_segmented", titleSeg);
        m.put("title_ascii", titleAscii);
        m.put("content_raw", contentRaw);
        m.put("content_segmented", contentSeg);
        m.put("content_ascii", contentAscii);
        m.put("is_scanned", false);
        m.put("published_at", 1735689600000L);
        m.put("crawled_at", 1735689700000L);
        return m;
    }
}
