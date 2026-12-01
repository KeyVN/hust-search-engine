package vn.edu.hust.search.controller;

import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import vn.edu.hust.search.dto.SynonymReloadRequest;
import vn.edu.hust.search.dto.SynonymReloadResponse;
import vn.edu.hust.search.security.InternalApiKeyValidator;
import vn.edu.hust.search.service.SynonymService;

import java.util.LinkedHashMap;
import java.util.Map;

/**
 * Internal endpoint for atomic hot-reload of the Solr-format synonym dictionary.
 */
@RestController
@RequestMapping("/internal/synonyms")
public class InternalSynonymController {

    private final SynonymService synonymService;
    private final InternalApiKeyValidator apiKeyValidator;

    public InternalSynonymController(SynonymService synonymService, InternalApiKeyValidator apiKeyValidator) {
        this.synonymService = synonymService;
        this.apiKeyValidator = apiKeyValidator;
    }

    @PostMapping("/reload")
    public ResponseEntity<?> reload(
            @RequestHeader(value = InternalApiKeyValidator.HEADER_NAME, required = false) String apiKey,
            @RequestBody(required = false) SynonymReloadRequest request
    ) {
        if (!apiKeyValidator.isValid(apiKey)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED)
                    .body(Map.of("error", "Invalid or missing X-Internal-Api-Key"));
        }

        String customPath = request != null ? request.path() : null;
        try {
            SynonymReloadResponse response = synonymService.reloadFromPath(customPath);
            return ResponseEntity.ok(response);
        } catch (SynonymService.SynonymValidationException ex) {
            Map<String, Object> body = new LinkedHashMap<>();
            body.put("error", ex.getMessage());
            if (ex.getLineNumber() != null) {
                body.put("line", ex.getLineNumber());
            }
            return ResponseEntity.badRequest().body(body);
        }
    }
}
