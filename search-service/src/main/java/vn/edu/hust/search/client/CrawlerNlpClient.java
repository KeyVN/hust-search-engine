package vn.edu.hust.search.client;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import vn.edu.hust.search.dto.TokenizedQuery;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * HTTP client for crawler-nlp (/health and /tokenize) with 500ms timeout,
 * 2,000-entry LRU cache, and NFC + lowercase + whitespace fallback.
 */
@Component
public class CrawlerNlpClient {

    private static final Logger log = LoggerFactory.getLogger(CrawlerNlpClient.class);
    private static final int MAX_CACHE_SIZE = 2_000;
    private static final Pattern FALLBACK_TOKEN_PATTERN = Pattern.compile("[\\p{L}\\p{N}_]+");

    private final URI healthUri;
    private final URI tokenizeUri;
    private final Duration timeout;
    private final HttpClient httpClient;
    private final ObjectMapper objectMapper;
    private final Map<String, TokenizedQuery> cache;

    public CrawlerNlpClient(
            @Value("${app.crawler-nlp.base-url}") String baseUrl,
            @Value("${app.crawler-nlp.timeout-ms:500}") long timeoutMs,
            ObjectMapper objectMapper
    ) {
        String normalizedBase = baseUrl.endsWith("/") ? baseUrl.substring(0, baseUrl.length() - 1) : baseUrl;
        this.healthUri = URI.create(normalizedBase + "/health");
        this.tokenizeUri = URI.create(normalizedBase + "/tokenize");
        this.timeout = Duration.ofMillis(timeoutMs);
        this.objectMapper = objectMapper;
        this.httpClient = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .connectTimeout(this.timeout)
                .build();
        this.cache = Collections.synchronizedMap(new LinkedHashMap<>(256, 0.75f, true) {
            @Override
            protected boolean removeEldestEntry(Map.Entry<String, TokenizedQuery> eldest) {
                return size() > MAX_CACHE_SIZE;
            }
        });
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

    public TokenizedQuery tokenize(String rawText) {
        if (rawText == null || rawText.isBlank()) {
            return new TokenizedQuery("", "", List.of(), List.of(), false);
        }

        String cacheKey = VietnameseTextNormalizer.normalizeNfc(rawText.trim());
        TokenizedQuery cached = cache.get(cacheKey);
        if (cached != null) {
            return cached;
        }

        try {
            String requestJson = objectMapper.writeValueAsString(new TokenizeApiRequest(cacheKey, false));
            HttpRequest request = HttpRequest.newBuilder(tokenizeUri)
                    .timeout(timeout)
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofString(requestJson, StandardCharsets.UTF_8))
                    .build();

            HttpResponse<String> response = httpClient.send(request, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));
            if (response.statusCode() == 200 && response.body() != null) {
                TokenizeApiResponse parsed = objectMapper.readValue(response.body(), TokenizeApiResponse.class);
                List<String> tokens = parsed.tokens() != null ? List.copyOf(parsed.tokens()) : List.of();
                List<String> asciiTokens = parsed.asciiTokens() != null ? List.copyOf(parsed.asciiTokens()) : List.of();
                String segmented = parsed.segmented() != null ? parsed.segmented() : String.join(" ", tokens);
                String ascii = parsed.ascii() != null ? parsed.ascii() : String.join(" ", asciiTokens);

                TokenizedQuery result = new TokenizedQuery(segmented, ascii, tokens, asciiTokens, false);
                cache.put(cacheKey, result);
                return result;
            }
            log.warn("crawler-nlp /tokenize returned HTTP {}, falling back to local tokenization", response.statusCode());
        } catch (InterruptedException ex) {
            Thread.currentThread().interrupt();
            log.warn("crawler-nlp /tokenize interrupted, falling back to local tokenization");
        } catch (Exception ex) {
            log.warn("crawler-nlp /tokenize failed ({}), falling back to local tokenization", ex.getMessage());
        }

        return fallbackTokenize(cacheKey);
    }

    public void clearCache() {
        cache.clear();
    }

    private TokenizedQuery fallbackTokenize(String normalizedNfc) {
        String lower = normalizedNfc.toLowerCase(Locale.ROOT);
        List<String> tokens = new ArrayList<>();
        List<String> asciiTokens = new ArrayList<>();

        Matcher matcher = FALLBACK_TOKEN_PATTERN.matcher(lower);
        while (matcher.find()) {
            String tok = matcher.group();
            tokens.add(tok);
            asciiTokens.add(VietnameseTextNormalizer.stripDiacritics(tok));
        }

        return new TokenizedQuery(
                String.join(" ", tokens),
                String.join(" ", asciiTokens),
                List.copyOf(tokens),
                List.copyOf(asciiTokens),
                true
        );
    }

    private record TokenizeApiRequest(
            String text,
            @JsonProperty("remove_stopwords") boolean removeStopwords
    ) {
    }

    private record TokenizeApiResponse(
            String segmented,
            String ascii,
            List<String> tokens,
            @JsonProperty("ascii_tokens") List<String> asciiTokens
    ) {
    }
}
