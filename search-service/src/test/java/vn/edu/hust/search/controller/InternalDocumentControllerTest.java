package vn.edu.hust.search.controller;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.lucene.document.Document;
import org.apache.lucene.index.LeafReaderContext;
import org.apache.lucene.index.NumericDocValues;
import org.apache.lucene.index.SortedDocValues;
import org.apache.lucene.index.Term;
import org.apache.lucene.index.Terms;
import org.apache.lucene.index.TermsEnum;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.TopDocs;
import org.apache.lucene.util.BytesRef;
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
import vn.edu.hust.search.lucene.LuceneSchema;
import vn.edu.hust.search.security.InternalApiKeyValidator;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.assertj.core.api.Assertions.assertThat;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.delete;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
class InternalDocumentControllerTest {

    private static final String TEST_API_KEY = "test-internal-secret-key";

    @Autowired
    private MockMvc mockMvc;

    @Autowired
    private ObjectMapper objectMapper;

    @Autowired
    private LuceneIndexService indexService;

    @DynamicPropertySource
    static void configureProperties(DynamicPropertyRegistry registry) throws IOException {
        Path tempIndexDir = Files.createTempDirectory("hust-batch-test-index");
        registry.add("app.lucene.index-path", tempIndexDir::toString);
        registry.add("app.internal-api-key", () -> TEST_API_KEY);
    }

    @BeforeEach
    void cleanIndex() {
        indexService.deleteBatch(List.of("doc-1", "doc-2", "doc-3", "doc-intro-only"));
    }

    @Test
    void rejectsMissingOrInvalidApiKeyWith401() throws Exception {
        String body = objectMapper.writeValueAsString(Map.of("documents", List.of(sampleDoc("doc-1"))));

        mockMvc.perform(post("/internal/documents/batch")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, "wrong-key")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(body))
                .andExpect(status().isUnauthorized());

        mockMvc.perform(delete("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, "wrong-key")
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"doc_ids\":[\"doc-1\"]}"))
                .andExpect(status().isUnauthorized());
    }

    @Test
    void rejectsBatchOver100DocumentsWith400() throws Exception {
        List<Map<String, Object>> docs = new ArrayList<>();
        for (int i = 0; i < 101; i++) {
            docs.add(sampleDoc("doc-overflow-" + i));
        }

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", docs))))
                .andExpect(status().isBadRequest());
    }

    @Test
    void upsertsIdempotentlyReportsPartialFailuresStoresTermVectorsAndDocValuesAndDeletes() throws Exception {
        Map<String, Object> validDoc = sampleDoc("doc-1");
        Map<String, Object> invalidDoc = new HashMap<>(sampleDoc("doc-bad"));
        invalidDoc.put("url", "");

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(validDoc, invalidDoc)))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(1))
                .andExpect(jsonPath("$.failed.length()").value(1))
                .andExpect(jsonPath("$.failed[0].doc_id").value("doc-bad"));

        assertThat(indexService.getDocCount()).isEqualTo(1L);

        // Verify TermVectors, StoredFields, SortedDocValues and NumericDocValues via Lucene 10 APIs
        indexService.executeWithSearcher(searcher -> {
            TopDocs topDocs = searcher.search(new TermQuery(new Term(LuceneSchema.DOC_ID, "doc-1")), 5);
            assertThat(topDocs.totalHits.value()).isEqualTo(1L);
            int luceneDocId = topDocs.scoreDocs[0].doc;

            Document stored = searcher.getIndexReader().storedFields().document(luceneDocId);
            assertThat(stored.get(LuceneSchema.TITLE_RAW)).isEqualTo("Thông báo học bổng khuyến khích học tập");
            assertThat(stored.get(LuceneSchema.INTRO_RAW)).isEmpty();
            assertThat(stored.get(LuceneSchema.SUBDOMAIN)).isEqualTo("ctsv.hust.edu.vn");

            Terms termVector = searcher.getIndexReader().termVectors().get(luceneDocId, LuceneSchema.CONTENT);
            assertThat(termVector).isNotNull();
            Set<String> terms = new HashSet<>();
            TermsEnum termsEnum = termVector.iterator();
            BytesRef term;
            while ((term = termsEnum.next()) != null) {
                terms.add(term.utf8ToString());
            }
            assertThat(terms).contains("học_bổng", "sinh_viên", "bách_khoa");

            boolean foundDocValues = false;
            for (LeafReaderContext leaf : searcher.getIndexReader().leaves()) {
                int localDocId = luceneDocId - leaf.docBase;
                if (localDocId >= 0 && localDocId < leaf.reader().maxDoc()) {
                    SortedDocValues subDv = leaf.reader().getSortedDocValues(LuceneSchema.SUBDOMAIN);
                    assertThat(subDv).isNotNull();
                    assertThat(subDv.advanceExact(localDocId)).isTrue();
                    assertThat(subDv.lookupOrd(subDv.ordValue()).utf8ToString()).isEqualTo("ctsv.hust.edu.vn");

                    SortedDocValues typeDv = leaf.reader().getSortedDocValues(LuceneSchema.DOC_TYPE);
                    assertThat(typeDv).isNotNull();
                    assertThat(typeDv.advanceExact(localDocId)).isTrue();
                    assertThat(typeDv.lookupOrd(typeDv.ordValue()).utf8ToString()).isEqualTo("pdf");

                    NumericDocValues pubDv = leaf.reader().getNumericDocValues(LuceneSchema.PUBLISHED_AT);
                    assertThat(pubDv).isNotNull();
                    assertThat(pubDv.advanceExact(localDocId)).isTrue();
                    assertThat(pubDv.longValue()).isEqualTo(1700000000000L);
                    foundDocValues = true;
                }
            }
            assertThat(foundDocValues).isTrue();
            return null;
        });

        // Idempotent re-upsert with updated title_raw
        Map<String, Object> updatedDoc = new HashMap<>(validDoc);
        updatedDoc.put("title_raw", "Thông báo học bổng cập nhật");
        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(List.of(updatedDoc))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(1));

        assertThat(indexService.getDocCount()).isEqualTo(1L);

        // Delete batch reflects immediately in NRT reader
        mockMvc.perform(delete("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content("{\"doc_ids\":[\"doc-1\",\"non-existent\"]}"))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.deleted").value(1));

        assertThat(indexService.getDocCount()).isEqualTo(0L);
    }

    @Test
    void upsertsIntroFieldsAndAppliesFallbackToIntroAndIntroAscii() throws Exception {
        Map<String, Object> docWithIntroRawOnly = new HashMap<>(sampleDoc("doc-intro-only"));
        docWithIntroRawOnly.put("intro_raw", "Giới thiệu học bổng khuyến khích");
        docWithIntroRawOnly.put("intro_segmented", "");

        mockMvc.perform(post("/internal/documents/batch")
                        .header(InternalApiKeyValidator.HEADER_NAME, TEST_API_KEY)
                        .contentType(MediaType.APPLICATION_JSON)
                        .content(objectMapper.writeValueAsString(Map.of("documents", List.of(docWithIntroRawOnly)))))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.indexed").value(1));

        indexService.executeWithSearcher(searcher -> {
            TopDocs introMatch = searcher.search(new TermQuery(new Term(LuceneSchema.INTRO, "bổng")), 5);
            assertThat(introMatch.totalHits.value()).isEqualTo(1L);

            TopDocs introAsciiMatch = searcher.search(new TermQuery(new Term(LuceneSchema.INTRO_ASCII, "bong")), 5);
            assertThat(introAsciiMatch.totalHits.value()).isEqualTo(1L);

            Document stored = searcher.getIndexReader().storedFields().document(introMatch.scoreDocs[0].doc);
            assertThat(stored.get(LuceneSchema.INTRO_RAW)).isEqualTo("Giới thiệu học bổng khuyến khích");
            return null;
        });
    }

    private Map<String, Object> sampleDoc(String docId) {
        Map<String, Object> doc = new HashMap<>();
        doc.put("doc_id", docId);
        doc.put("url", "https://ctsv.hust.edu.vn/thong-bao/" + docId);
        doc.put("subdomain", "ctsv.hust.edu.vn");
        doc.put("doc_type", "pdf");
        doc.put("title_raw", "Thông báo học bổng khuyến khích học tập");
        doc.put("title_segmented", "thông_báo học_bổng khuyến_khích học_tập");
        doc.put("title_ascii", "thong_bao hoc_bong khuyen_khich hoc_tap");
        doc.put("content_raw", "Sinh viên Đại học Bách khoa Hà Nội nộp hồ sơ xét học bổng.");
        doc.put("content_segmented", "sinh_viên đại_học bách_khoa hà_nội nộp hồ_sơ xét học_bổng");
        doc.put("content_ascii", "sinh_vien dai_hoc bach_khoa ha_noi nop ho_so xet hoc_bong");
        doc.put("is_scanned", false);
        doc.put("published_at", 1700000000000L);
        doc.put("crawled_at", 1700000500000L);
        return doc;
    }
}
