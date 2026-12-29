package vn.edu.hust.search.controller;

import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.ExceptionHandler;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;
import vn.edu.hust.search.dto.FacetsResponse;
import vn.edu.hust.search.dto.SearchResponse;
import vn.edu.hust.search.dto.SuggestResponse;
import vn.edu.hust.search.service.SearchService;
import vn.edu.hust.search.service.SuggestService;

import java.util.Map;

/**
 * Public search and facet endpoints (/api/search, /api/facets).
 */
@RestController
@RequestMapping("/api")
public class SearchController {

    private final SearchService searchService;
    private final SuggestService suggestService;

    public SearchController(SearchService searchService, SuggestService suggestService) {
        this.searchService = searchService;
        this.suggestService = suggestService;
    }

    @GetMapping("/search")
    public SearchResponse search(
            @RequestParam(name = "q", defaultValue = "") String q,
            @RequestParam(name = "subdomain", required = false) String subdomain,
            @RequestParam(name = "docType", required = false) String docType,
            @RequestParam(name = "fromDate", required = false) String fromDate,
            @RequestParam(name = "toDate", required = false) String toDate,
            @RequestParam(name = "page", defaultValue = "0") int page,
            @RequestParam(name = "size", defaultValue = "10") int size,
            @RequestParam(name = "useSynonyms", defaultValue = "true") boolean useSynonyms,
            @RequestParam(name = "usePrf", defaultValue = "false") boolean usePrf,
            @RequestParam(name = "prfK", defaultValue = "5") int prfK,
            @RequestParam(name = "prfM", defaultValue = "5") int prfM,
            @RequestParam(name = "debug", defaultValue = "false") boolean debug
    ) {
        return searchService.search(q, subdomain, docType, fromDate, toDate, page, size, useSynonyms, usePrf, prfK, prfM, debug);
    }

    @GetMapping("/facets")
    public FacetsResponse facets(
            @RequestParam(name = "q", defaultValue = "") String q,
            @RequestParam(name = "subdomain", required = false) String subdomain,
            @RequestParam(name = "docType", required = false) String docType,
            @RequestParam(name = "fromDate", required = false) String fromDate,
            @RequestParam(name = "toDate", required = false) String toDate,
            @RequestParam(name = "useSynonyms", defaultValue = "true") boolean useSynonyms
    ) {
        return searchService.getFacets(q, subdomain, docType, fromDate, toDate, useSynonyms);
    }

    @GetMapping("/suggest")
    public SuggestResponse suggest(
            @RequestParam(name = "q", defaultValue = "") String q,
            @RequestParam(name = "limit", defaultValue = "8") int limit
    ) {
        return suggestService.suggest(q, limit);
    }

    @ExceptionHandler(IllegalArgumentException.class)
    public ResponseEntity<Map<String, String>> handleBadRequest(IllegalArgumentException ex) {
        return ResponseEntity.badRequest().body(Map.of("error", ex.getMessage()));
    }
}
