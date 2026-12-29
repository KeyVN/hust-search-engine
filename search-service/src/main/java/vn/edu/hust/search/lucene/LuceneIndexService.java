package vn.edu.hust.search.lucene;

import jakarta.annotation.PreDestroy;
import org.apache.lucene.document.Document;
import org.apache.lucene.index.IndexWriter;
import org.apache.lucene.index.IndexWriterConfig;
import org.apache.lucene.index.Term;
import org.apache.lucene.search.IndexSearcher;
import org.apache.lucene.search.SearcherFactory;
import org.apache.lucene.search.SearcherManager;
import org.apache.lucene.search.TermQuery;
import org.apache.lucene.search.similarities.BM25Similarity;
import org.apache.lucene.search.similarities.PerFieldSimilarityWrapper;
import org.apache.lucene.search.similarities.Similarity;
import org.apache.lucene.store.Directory;
import org.apache.lucene.store.FSDirectory;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.dto.BatchUpsertResponse;

import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Set;

/**
 * Manages the Apache Lucene 10.1.0 index lifecycle, NRT SearcherManager,
 * and idempotent batch upsert/delete operations.
 */
@Service
public class LuceneIndexService {

    private static final Logger log = LoggerFactory.getLogger(LuceneIndexService.class);

    @FunctionalInterface
    public interface SearcherCallback<T> {
        T apply(IndexSearcher searcher) throws IOException;
    }

    private final VietnameseSegmentedAnalyzer analyzer;
    private final Directory directory;
    private final IndexWriter indexWriter;
    private final SearcherManager searcherManager;
    private final Similarity similarity;
    private final Object writeLock = new Object();

    @Autowired
    public LuceneIndexService(@Value("${app.lucene.index-path:./data/lucene-index}") String indexPath) {
        this(indexPath, 0.8f, 0.30f, 1.0f, 0.50f, 1.2f, 0.65f);
    }

    public LuceneIndexService(
            String indexPath,
            float titleK1,
            float titleB,
            float introK1,
            float introB,
            float contentK1,
            float contentB
    ) {
        this.analyzer = new VietnameseSegmentedAnalyzer();
        this.similarity = buildPerFieldSimilarity(titleK1, titleB, introK1, introB, contentK1, contentB);
        try {
            Path path = Path.of(indexPath).toAbsolutePath().normalize();
            Files.createDirectories(path);
            this.directory = FSDirectory.open(path);

            IndexWriterConfig config = new IndexWriterConfig(this.analyzer);
            config.setOpenMode(IndexWriterConfig.OpenMode.CREATE_OR_APPEND);
            config.setSimilarity(this.similarity);

            this.indexWriter = new IndexWriter(this.directory, config);
            this.indexWriter.commit();
            this.searcherManager = new SearcherManager(this.indexWriter, true, true, new SearcherFactory() {
                @Override
                public IndexSearcher newSearcher(org.apache.lucene.index.IndexReader reader,
                                                 org.apache.lucene.index.IndexReader previousReader) {
                    IndexSearcher searcher = new IndexSearcher(reader);
                    searcher.setSimilarity(LuceneIndexService.this.similarity);
                    return searcher;
                }
            });
            log.info("Initialized Lucene 10.1.0 index at {}", path);
        } catch (IOException ex) {
            throw new UncheckedIOException("Failed to initialize Lucene index at " + indexPath, ex);
        }
    }

    public static Similarity buildPerFieldSimilarity() {
        return buildPerFieldSimilarity(0.8f, 0.30f, 1.0f, 0.50f, 1.2f, 0.65f);
    }

    public static Similarity buildPerFieldSimilarity(
            float titleK1,
            float titleB,
            float introK1,
            float introB,
            float contentK1,
            float contentB
    ) {
        BM25Similarity titleSim = new BM25Similarity(titleK1, titleB);
        BM25Similarity introSim = new BM25Similarity(introK1, introB);
        BM25Similarity contentSim = new BM25Similarity(contentK1, contentB);
        BM25Similarity defaultSim = new BM25Similarity(1.2f, 0.75f);
        return new PerFieldSimilarityWrapper() {
            @Override
            public Similarity get(String name) {
                if (LuceneSchema.TITLE.equals(name) || LuceneSchema.TITLE_ASCII.equals(name)) {
                    return titleSim;
                }
                if (LuceneSchema.INTRO.equals(name) || LuceneSchema.INTRO_ASCII.equals(name)) {
                    return introSim;
                }
                if (LuceneSchema.CONTENT.equals(name) || LuceneSchema.CONTENT_ASCII.equals(name)) {
                    return contentSim;
                }
                return defaultSim;
            }
        };
    }

    public Similarity getSimilarity() {
        return similarity;
    }

    public VietnameseSegmentedAnalyzer getAnalyzer() {
        return analyzer;
    }

    public BatchUpsertResponse upsertBatch(List<BatchDocumentItem> items) {
        int indexed = 0;
        List<BatchUpsertResponse.FailedItem> failed = new ArrayList<>();

        synchronized (writeLock) {
            try {
                for (BatchDocumentItem item : items) {
                    String validationError = validateItem(item);
                    if (validationError != null) {
                        String docId = (item != null && item.docId() != null) ? item.docId() : "";
                        failed.add(new BatchUpsertResponse.FailedItem(docId, validationError));
                        continue;
                    }
                    try {
                        Document doc = LuceneSchema.toLuceneDocument(item);
                        Term idTerm = new Term(LuceneSchema.DOC_ID, item.docId().trim());
                        indexWriter.updateDocument(idTerm, doc);
                        indexed++;
                    } catch (Exception ex) {
                        failed.add(new BatchUpsertResponse.FailedItem(item.docId(), ex.getMessage()));
                    }
                }
                if (indexed > 0) {
                    indexWriter.commit();
                    searcherManager.maybeRefreshBlocking();
                }
            } catch (IOException ex) {
                throw new UncheckedIOException("Failed to commit batch upsert to Lucene index", ex);
            }
        }

        return new BatchUpsertResponse(indexed, failed);
    }

    public int deleteBatch(List<String> docIds) {
        if (docIds == null || docIds.isEmpty()) {
            return 0;
        }
        Set<String> uniqueIds = new LinkedHashSet<>();
        for (String id : docIds) {
            if (id != null && !id.isBlank()) {
                uniqueIds.add(id.trim());
            }
        }
        if (uniqueIds.isEmpty()) {
            return 0;
        }

        synchronized (writeLock) {
            try {
                int existingCount = executeWithSearcher(searcher -> {
                    int count = 0;
                    for (String id : uniqueIds) {
                        if (searcher.count(new TermQuery(new Term(LuceneSchema.DOC_ID, id))) > 0) {
                            count++;
                        }
                    }
                    return count;
                });

                Term[] terms = uniqueIds.stream()
                        .map(id -> new Term(LuceneSchema.DOC_ID, id))
                        .toArray(Term[]::new);
                indexWriter.deleteDocuments(terms);
                indexWriter.commit();
                searcherManager.maybeRefreshBlocking();
                return existingCount;
            } catch (IOException ex) {
                throw new UncheckedIOException("Failed to delete batch from Lucene index", ex);
            }
        }
    }

    public long getDocCount() {
        return executeWithSearcher(searcher -> (long) searcher.getIndexReader().numDocs());
    }

    public <T> T executeWithSearcher(SearcherCallback<T> callback) {
        IndexSearcher searcher = null;
        try {
            searcherManager.maybeRefresh();
            searcher = searcherManager.acquire();
            return callback.apply(searcher);
        } catch (IOException ex) {
            throw new UncheckedIOException("Lucene search execution failed", ex);
        } finally {
            if (searcher != null) {
                try {
                    searcherManager.release(searcher);
                } catch (IOException ex) {
                    log.warn("Failed to release IndexSearcher", ex);
                }
            }
        }
    }

    private String validateItem(BatchDocumentItem item) {
        if (item == null) {
            return "Document payload must not be null";
        }
        if (item.docId() == null || item.docId().isBlank()) {
            return "doc_id is required";
        }
        if (item.url() == null || item.url().isBlank()) {
            return "url is required";
        }
        if (item.subdomain() == null || item.subdomain().isBlank()) {
            return "subdomain is required";
        }
        if (item.docType() == null || item.docType().isBlank()) {
            return "doc_type is required";
        }
        return null;
    }

    @PreDestroy
    public void close() {
        synchronized (writeLock) {
            try {
                searcherManager.close();
            } catch (IOException ex) {
                log.warn("Error closing SearcherManager", ex);
            }
            try {
                indexWriter.commit();
                indexWriter.close();
            } catch (IOException ex) {
                log.warn("Error committing/closing IndexWriter", ex);
            }
            try {
                directory.close();
            } catch (IOException ex) {
                log.warn("Error closing Lucene Directory", ex);
            }
            analyzer.close();
        }
    }
}
