package vn.edu.hust.search.controller;

import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;
import vn.edu.hust.search.client.CrawlerNlpClient;
import vn.edu.hust.search.dto.HealthResponse;

/**
 * Public health endpoint reporting service and tokenizer connectivity status.
 */
@RestController
public class HealthController {

    private final CrawlerNlpClient crawlerNlpClient;

    public HealthController(CrawlerNlpClient crawlerNlpClient) {
        this.crawlerNlpClient = crawlerNlpClient;
    }

    @GetMapping("/api/health")
    public HealthResponse health() {
        boolean reachable = crawlerNlpClient.isTokenizerReachable();
        return new HealthResponse(reachable ? "UP" : "DEGRADED", 0L, 0, reachable);
    }
}
