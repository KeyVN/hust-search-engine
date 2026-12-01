package vn.edu.hust.search.controller;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.DeleteMapping;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import vn.edu.hust.search.dto.BatchDeleteRequest;
import vn.edu.hust.search.dto.BatchDeleteResponse;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.dto.BatchUpsertResponse;
import vn.edu.hust.search.lucene.LuceneIndexService;
import vn.edu.hust.search.security.InternalApiKeyValidator;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Internal batch document upsert/delete endpoints protected by X-Internal-Api-Key.
 */
@RestController
@RequestMapping("/internal/documents/batch")
public class InternalDocumentController {

    public static final int MAX_BATCH_SIZE = 100;

    private final LuceneIndexService indexService;
    private final InternalApiKeyValidator apiKeyValidator;
    private final ObjectMapper objectMapper;

    public InternalDocumentController(
            LuceneIndexService indexService,
            InternalApiKeyValidator apiKeyValidator,
            ObjectMapper objectMapper
    ) {
        this.indexService = indexService;
        this.apiKeyValidator = apiKeyValidator;
        this.objectMapper = objectMapper;
    }

    @PostMapping
    public ResponseEntity<?> upsertBatch(
            @RequestHeader(value = InternalApiKeyValidator.HEADER_NAME, required = false) String apiKey,
            @RequestBody(required = false) JsonNode payload
    ) {
        if (!apiKeyValidator.isValid(apiKey)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED)
                    .body(Map.of("error", "Invalid or missing X-Internal-Api-Key"));
        }
        if (payload == null || payload.isNull()) {
            return ResponseEntity.badRequest()
                    .body(Map.of("error", "Request body must contain a documents array"));
        }

        JsonNode docsNode;
        if (payload.isArray()) {
            docsNode = payload;
        } else if (payload.isObject() && payload.has("documents") && payload.get("documents").isArray()) {
            docsNode = payload.get("documents");
        } else {
            return ResponseEntity.badRequest()
                    .body(Map.of("error", "Request body must be a JSON array or an object with a 'documents' array"));
        }

        if (docsNode.size() > MAX_BATCH_SIZE) {
            return ResponseEntity.badRequest()
                    .body(Map.of("error", "Batch size exceeds maximum limit of " + MAX_BATCH_SIZE));
        }

        List<BatchDocumentItem> items = new ArrayList<>(docsNode.size());
        for (JsonNode node : docsNode) {
            try {
                items.add(objectMapper.treeToValue(node, BatchDocumentItem.class));
            } catch (Exception ex) {
                items.add(null);
            }
        }

        BatchUpsertResponse response = indexService.upsertBatch(items);
        return ResponseEntity.ok(response);
    }

    @DeleteMapping
    public ResponseEntity<?> deleteBatch(
            @RequestHeader(value = InternalApiKeyValidator.HEADER_NAME, required = false) String apiKey,
            @RequestBody(required = false) BatchDeleteRequest request
    ) {
        if (!apiKeyValidator.isValid(apiKey)) {
            return ResponseEntity.status(HttpStatus.UNAUTHORIZED)
                    .body(Map.of("error", "Invalid or missing X-Internal-Api-Key"));
        }
        if (request == null || request.docIds() == null) {
            return ResponseEntity.badRequest()
                    .body(Map.of("error", "Request body must contain 'doc_ids' array"));
        }
        if (request.docIds().size() > MAX_BATCH_SIZE) {
            return ResponseEntity.badRequest()
                    .body(Map.of("error", "Batch size exceeds maximum limit of " + MAX_BATCH_SIZE));
        }

        int deleted = indexService.deleteBatch(request.docIds());
        return ResponseEntity.ok(new BatchDeleteResponse(deleted));
    }
}
