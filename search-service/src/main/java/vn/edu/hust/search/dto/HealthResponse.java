package vn.edu.hust.search.dto;

/**
 * Response payload for GET /api/health.
 */
public record HealthResponse(
        String status,
        long docCount,
        int synonymRuleCount,
        boolean tokenizerReachable
) {
}
