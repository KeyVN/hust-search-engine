package vn.edu.hust.search.client;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;

/**
 * Lightweight HTTP client for probing the crawler-nlp service health endpoint.
 */
@Component
public class CrawlerNlpClient {

    private final URI healthUri;
    private final Duration timeout;
    private final HttpClient httpClient;

    public CrawlerNlpClient(
            @Value("${app.crawler-nlp.base-url}") String baseUrl,
            @Value("${app.crawler-nlp.timeout-ms:500}") long timeoutMs
    ) {
        String normalizedBase = baseUrl.endsWith("/") ? baseUrl.substring(0, baseUrl.length() - 1) : baseUrl;
        this.healthUri = URI.create(normalizedBase + "/health");
        this.timeout = Duration.ofMillis(timeoutMs);
        this.httpClient = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(this.timeout)
                .build();
    }

    public boolean isTokenizerReachable() {
        HttpRequest request = HttpRequest.newBuilder(healthUri)
                .timeout(timeout)
                .GET()
                .build();
        try {
            HttpResponse<Void> response = httpClient.send(request, HttpResponse.BodyHandlers.discarding());
            return response.statusCode() == 200;
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            return false;
        } catch (IOException ex) {
            return false;
        }
    }
}
