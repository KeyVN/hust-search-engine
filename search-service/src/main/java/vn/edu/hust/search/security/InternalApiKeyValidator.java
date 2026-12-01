package vn.edu.hust.search.security;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;

/**
 * Constant-time validator for the X-Internal-Api-Key header on internal REST endpoints.
 */
@Component
public class InternalApiKeyValidator {

    public static final String HEADER_NAME = "X-Internal-Api-Key";

    private final String expectedApiKey;

    public InternalApiKeyValidator(@Value("${app.internal-api-key:}") String expectedApiKey) {
        this.expectedApiKey = expectedApiKey == null ? "" : expectedApiKey.trim();
    }

    public boolean isValid(String providedKey) {
        if (expectedApiKey.isEmpty() || providedKey == null || providedKey.isEmpty()) {
            return false;
        }
        return MessageDigest.isEqual(
                expectedApiKey.getBytes(StandardCharsets.UTF_8),
                providedKey.getBytes(StandardCharsets.UTF_8)
        );
    }
}
