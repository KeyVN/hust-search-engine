package vn.edu.hust.search.controller;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.dto.HealthResponse;
import vn.edu.hust.search.lucene.LuceneIndexService;

/**
 * Public health endpoint reporting service and tokenizer connectivity status.
 */
@RestController
public class HealthController {

    private final CrawlerNlpClient crawlerNlpClient;
    private final LuceneIndexService indexService;

    public HealthController(CrawlerNlpClient crawlerNlpClient, LuceneIndexService indexService) {
        this.crawlerNlpClient = crawlerNlpClient;
        this.indexService = indexService;
    }

    @GetMapping("/api/health")
    public HealthResponse health() {
        boolean reachable = crawlerNlpClient.isTokenizerReachable();
        long docCount = indexService.getDocCount();
        return new HealthResponse(reachable ? "UP" : "DEGRADED", docCount, 0, reachable);
    }
}
