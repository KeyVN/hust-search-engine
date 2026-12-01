package vn.edu.hust.search.dto;

import java.util.List;

/**
 * Response payload for GET /api/facets.
 */
public record FacetsResponse(
        List<FacetBucket> subdomains,
        List<FacetBucket> docTypes
) {
    public record FacetBucket(
            String value,
            long count
    ) {
    }
}
