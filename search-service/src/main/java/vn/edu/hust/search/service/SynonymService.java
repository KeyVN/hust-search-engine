package vn.edu.hust.search.service;

import jakarta.annotation.PreDestroy;
import org.apache.lucene.analysis.CharArraySet;
import org.apache.lucene.analysis.TokenStream;
import org.apache.lucene.analysis.synonym.SolrSynonymParser;
import org.apache.lucene.analysis.synonym.SynonymGraphFilter;
import org.apache.lucene.analysis.synonym.SynonymMap;
import org.apache.lucene.analysis.tokenattributes.CharTermAttribute;
import org.apache.lucene.analysis.tokenattributes.TypeAttribute;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.dto.SynonymReloadResponse;
import vn.edu.hust.search.lucene.VietnameseSegmentedAnalyzer;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.io.IOException;
import java.io.StringReader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.text.ParseException;
import java.time.Instant;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Manages the Solr-format synonym dictionary with strict pre-validation,
 * atomic in-memory reload, reusable analyzer, and both flat and term-scoped
 * query-time expansion via Lucene 10 SynonymGraphFilter.
 */
@Service
public class SynonymService {

    private static final Logger log = LoggerFactory.getLogger(SynonymService.class);
    private static final int MAX_SYNONYMS_PER_TERM = 6;

    public static class SynonymValidationException extends RuntimeException {
        private final Integer lineNumber;

        public SynonymValidationException(String message, Integer lineNumber) {
            super(message);
            this.lineNumber = lineNumber;
        }

        public Integer getLineNumber() {
            return lineNumber;
        }
    }

    public record SynonymTerm(String display, String lower, String asciiLower, String rawTokenizedSource) {
        public SynonymTerm(String display, String lower, String asciiLower) {
            this(display, lower, asciiLower, display);
        }
    }

    public record PhraseRule(List<String> sourceTokens, List<List<String>> targetPhrases) {
    }

    private record SynonymRule(List<SynonymTerm> inputs, List<SynonymTerm> outputs, boolean directional) {
    }

    private record SynonymSnapshot(
            SynonymMap synonymMap,
            int ruleCount,
            Instant loadedAt,
            List<SynonymRule> rules,
            Map<String, List<List<String>>> singleTermMap,
            List<PhraseRule> phraseRules
    ) {
        static final SynonymSnapshot EMPTY = new SynonymSnapshot(
                null, 0, null, List.of(), Map.of(), List.of()
        );
    }

    private final Path defaultFilePath;
    private final VietnameseSegmentedAnalyzer parserAnalyzer =
            new VietnameseSegmentedAnalyzer(CharArraySet.EMPTY_SET, false);
    private final AtomicReference<SynonymSnapshot> currentSnapshot = new AtomicReference<>(SynonymSnapshot.EMPTY);

    public SynonymService(@Value("${app.synonyms.file-path:/shared/synonyms/synonyms.txt}") String defaultPath) {
        this.defaultFilePath = Path.of(defaultPath);
        loadOnStartupIfExists();
    }

    @PreDestroy
    public void close() {
        parserAnalyzer.close();
    }

    private void loadOnStartupIfExists() {
        if (!Files.isRegularFile(defaultFilePath)) {
            log.info("Synonyms file not found at {}; starting with 0 synonym rules", defaultFilePath);
            return;
        }
        try {
            SynonymReloadResponse resp = reloadFromPath(defaultFilePath.toString());
            log.info("Loaded {} synonym rules on startup from {}", resp.ruleCount(), defaultFilePath);
        } catch (Exception ex) {
            log.warn("Failed to load synonyms on startup from {} ({}); starting with 0 rules",
                    defaultFilePath, ex.getMessage());
        }
    }

    public SynonymReloadResponse reloadFromPath(String customPath) {
        Path targetPath = (customPath != null && !customPath.isBlank())
                ? Path.of(customPath.trim())
                : defaultFilePath;

        if (!Files.isRegularFile(targetPath)) {
            throw new SynonymValidationException("Synonyms file does not exist: " + targetPath, null);
        }

        String rawContent;
        try {
            rawContent = Files.readString(targetPath, StandardCharsets.UTF_8);
        } catch (IOException ex) {
            throw new SynonymValidationException("Failed to read synonyms file: " + ex.getMessage(), null);
        }

        String normalizedContent = VietnameseTextNormalizer.normalizeNfc(rawContent);
        List<SynonymRule> parsedRules = new ArrayList<>();
        int ruleCount = validateSyntax(normalizedContent, parsedRules);

        SynonymMap parsedMap;
        Map<String, List<List<String>>> singleTermMap = Map.of();
        List<PhraseRule> phraseRules = List.of();
        if (ruleCount == 0) {
            parsedMap = null;
        } else {
            try {
                SolrSynonymParser parser = new SolrSynonymParser(true, true, parserAnalyzer);
                parser.parse(new StringReader(normalizedContent));
                parsedMap = parser.build();
                Map<String, Set<List<String>>> rawSingleMap = new HashMap<>();
                List<PhraseRule> builtPhraseRules = new ArrayList<>();
                buildScopedLookup(parsedRules, rawSingleMap, builtPhraseRules);
                Map<String, List<List<String>>> immutableSingleMap = new HashMap<>(rawSingleMap.size());
                for (Map.Entry<String, Set<List<String>>> entry : rawSingleMap.entrySet()) {
                    immutableSingleMap.put(entry.getKey(), entry.getValue().stream()
                            .limit(MAX_SYNONYMS_PER_TERM)
                            .toList());
                }
                singleTermMap = Map.copyOf(immutableSingleMap);
                phraseRules = List.copyOf(builtPhraseRules);
            } catch (ParseException ex) {
                throw new SynonymValidationException(
                        "SolrSynonymParser error at offset " + ex.getErrorOffset() + ": " + ex.getMessage(),
                        null
                );
            } catch (IOException | RuntimeException ex) {
                throw new SynonymValidationException("Failed to parse synonyms file: " + ex.getMessage(), null);
            }
        }

        Instant loadedAt = Instant.now();
        currentSnapshot.set(new SynonymSnapshot(
                parsedMap, ruleCount, loadedAt, List.copyOf(parsedRules), singleTermMap, phraseRules
        ));
        return new SynonymReloadResponse("reloaded", ruleCount, loadedAt.toString());
    }

    public int getRuleCount() {
        return currentSnapshot.get().ruleCount();
    }

    /**
     * Returns scoped synonym phrases for a single source query token, preserving multi-word
     * synonym phrases intact (never flattening them into loose unigrams).
     */
    public List<List<String>> expandTermSynonyms(String rawToken) {
        if (rawToken == null || rawToken.isBlank()) {
            return List.of();
        }
        String key = VietnameseTextNormalizer.normalizeNfc(rawToken).toLowerCase(Locale.ROOT).trim();
        return currentSnapshot.get().singleTermMap().getOrDefault(key, List.of());
    }

    /**
     * Returns synonym target phrases for any multi-word rule whose source phrase matches
     * a contiguous span in {@code queryTokens}.
     */
    public List<List<String>> expandMatchedPhraseSynonyms(List<String> queryTokens) {
        if (queryTokens == null || queryTokens.size() < 2) {
            return List.of();
        }
        List<PhraseRule> phraseRules = currentSnapshot.get().phraseRules();
        if (phraseRules.isEmpty()) {
            return List.of();
        }
        List<String> lowerTokens = queryTokens.stream()
                .filter(t -> t != null && !t.isBlank())
                .map(t -> t.toLowerCase(Locale.ROOT))
                .toList();
        if (lowerTokens.size() < 2) {
            return List.of();
        }

        Set<List<String>> matched = new LinkedHashSet<>();
        for (PhraseRule rule : phraseRules) {
            List<String> src = rule.sourceTokens();
            if (src.size() > lowerTokens.size()) {
                continue;
            }
            if (containsSublist(lowerTokens, src)) {
                for (List<String> target : rule.targetPhrases()) {
                    if (!target.equals(src)) {
                        matched.add(target);
                    }
                    if (matched.size() >= MAX_SYNONYMS_PER_TERM) {
                        return List.copyOf(matched);
                    }
                }
            }
        }
        return List.copyOf(matched);
    }

    /**
     * Fast in-memory lookup of HUST synonym/abbreviation phrases matching a query prefix or exact term.
     * Supports both accented and diacritic-free queries without calling external services.
     */
    public List<String> suggestPhrases(String rawQuery, int maxResults) {
        if (rawQuery == null || rawQuery.isBlank() || maxResults <= 0) {
            return List.of();
        }
        List<SynonymRule> rules = currentSnapshot.get().rules();
        if (rules.isEmpty()) {
            return List.of();
        }

        String lowerQuery = VietnameseTextNormalizer.normalizeNfc(rawQuery)
                .toLowerCase(Locale.ROOT)
                .replace('_', ' ')
                .replaceAll("\\s+", " ")
                .trim();
        String asciiQuery = VietnameseTextNormalizer.stripDiacritics(lowerQuery);

        Set<String> exactMatches = new LinkedHashSet<>();
        Set<String> prefixMatches = new LinkedHashSet<>();
        Set<String> seenKeys = new LinkedHashSet<>();

        for (SynonymRule rule : rules) {
            boolean inputExact = rule.inputs().stream()
                    .anyMatch(t -> t.lower().equals(lowerQuery) || t.asciiLower().equals(asciiQuery));
            boolean inputPrefix = !inputExact && rule.inputs().stream()
                    .anyMatch(t -> t.lower().startsWith(lowerQuery) || t.asciiLower().startsWith(asciiQuery));

            if (inputExact) {
                for (SynonymTerm out : rule.outputs()) {
                    addSuggestionCandidate(out, exactMatches, seenKeys, lowerQuery, asciiQuery);
                }
            } else if (inputPrefix) {
                for (SynonymTerm out : rule.outputs()) {
                    addSuggestionCandidate(out, prefixMatches, seenKeys, lowerQuery, asciiQuery);
                }
            }

            for (SynonymTerm out : rule.outputs()) {
                if (out.lower().equals(lowerQuery) || out.asciiLower().equals(asciiQuery)) {
                    if (!rule.directional()) {
                        for (SynonymTerm in : rule.inputs()) {
                            addSuggestionCandidate(in, exactMatches, seenKeys, lowerQuery, asciiQuery);
                        }
                    }
                } else if (out.lower().startsWith(lowerQuery) || out.asciiLower().startsWith(asciiQuery)) {
                    addSuggestionCandidate(out, prefixMatches, seenKeys, lowerQuery, asciiQuery);
                }
            }
        }

        List<String> results = new ArrayList<>(Math.min(maxResults, exactMatches.size() + prefixMatches.size()));
        for (String s : exactMatches) {
            if (results.size() >= maxResults) {
                break;
            }
            results.add(s);
        }
        for (String s : prefixMatches) {
            if (results.size() >= maxResults) {
                break;
            }
            results.add(s);
        }
        return List.copyOf(results);
    }

    /**
     * Expands query tokens using Lucene's SynonymGraphFilter, returning only newly added
     * synonym tokens (TypeAttribute == SynonymGraphFilter.TYPE_SYNONYM) not present in the original query.
     * Kept for debug payload transparency and API compatibility.
     */
    public List<String> expandSynonyms(List<String> queryTokens) {
        SynonymMap map = currentSnapshot.get().synonymMap();
        if (map == null || queryTokens == null || queryTokens.isEmpty()) {
            return List.of();
        }

        Set<String> originalSet = new LinkedHashSet<>();
        for (String token : queryTokens) {
            if (token != null && !token.isBlank()) {
                originalSet.add(token.toLowerCase(Locale.ROOT));
            }
        }
        if (originalSet.isEmpty()) {
            return List.of();
        }

        String joined = String.join(" ", queryTokens);
        Set<String> expanded = new LinkedHashSet<>();

        try (TokenStream baseStream = parserAnalyzer.tokenStream("synonym", joined);
             SynonymGraphFilter synFilter = new SynonymGraphFilter(baseStream, map, true)) {

            CharTermAttribute termAttr = synFilter.addAttribute(CharTermAttribute.class);
            TypeAttribute typeAttr = synFilter.addAttribute(TypeAttribute.class);
            synFilter.reset();
            while (synFilter.incrementToken()) {
                if (SynonymGraphFilter.TYPE_SYNONYM.equals(typeAttr.type())) {
                    String synTerm = termAttr.toString().toLowerCase(Locale.ROOT);
                    if (!synTerm.isBlank() && !originalSet.contains(synTerm)) {
                        expanded.add(synTerm);
                    }
                }
            }
            synFilter.end();
        } catch (IOException ex) {
            log.warn("Failed to run SynonymGraphFilter expansion: {}", ex.getMessage());
            return List.of();
        }

        return List.copyOf(expanded);
    }

    private void buildScopedLookup(
            List<SynonymRule> rules,
            Map<String, Set<List<String>>> singleTermMap,
            List<PhraseRule> phraseRules
    ) throws IOException {
        for (SynonymRule rule : rules) {
            List<List<String>> inputTokenLists = new ArrayList<>(rule.inputs().size());
            for (SynonymTerm in : rule.inputs()) {
                List<String> toks = tokenizeRuleTerm(in.rawTokenizedSource());
                if (!toks.isEmpty()) {
                    inputTokenLists.add(toks);
                }
            }
            List<List<String>> outputTokenLists = new ArrayList<>(rule.outputs().size());
            for (SynonymTerm out : rule.outputs()) {
                List<String> toks = tokenizeRuleTerm(out.rawTokenizedSource());
                if (!toks.isEmpty()) {
                    outputTokenLists.add(toks);
                }
            }

            if (rule.directional()) {
                registerMappings(inputTokenLists, outputTokenLists, singleTermMap, phraseRules);
            } else {
                // Symmetric group: each member maps to all other members
                for (int i = 0; i < inputTokenLists.size(); i++) {
                    List<String> src = inputTokenLists.get(i);
                    List<List<String>> others = new ArrayList<>(inputTokenLists.size() - 1);
                    for (int j = 0; j < inputTokenLists.size(); j++) {
                        if (i != j && !inputTokenLists.get(j).equals(src)) {
                            others.add(inputTokenLists.get(j));
                        }
                    }
                    registerMappings(List.of(src), others, singleTermMap, phraseRules);
                }
            }
        }
    }

    private void registerMappings(
            List<List<String>> sources,
            List<List<String>> targets,
            Map<String, Set<List<String>>> singleTermMap,
            List<PhraseRule> phraseRules
    ) {
        if (targets.isEmpty()) {
            return;
        }
        for (List<String> src : sources) {
            if (src.size() == 1) {
                String key = src.get(0);
                Set<List<String>> dest = singleTermMap.computeIfAbsent(key, k -> new LinkedHashSet<>());
                for (List<String> target : targets) {
                    if (!target.equals(src) && dest.size() < MAX_SYNONYMS_PER_TERM) {
                        dest.add(target);
                    }
                }
            } else if (src.size() >= 2) {
                List<List<String>> filtered = targets.stream()
                        .filter(t -> !t.equals(src))
                        .limit(MAX_SYNONYMS_PER_TERM)
                        .toList();
                if (!filtered.isEmpty()) {
                    phraseRules.add(new PhraseRule(src, filtered));
                }
            }
        }
    }

    private List<String> tokenizeRuleTerm(String raw) throws IOException {
        List<String> tokens = new ArrayList<>();
        try (TokenStream ts = parserAnalyzer.tokenStream("synonym", raw)) {
            CharTermAttribute termAttr = ts.addAttribute(CharTermAttribute.class);
            ts.reset();
            while (ts.incrementToken()) {
                String tok = termAttr.toString().toLowerCase(Locale.ROOT);
                if (!tok.isBlank()) {
                    tokens.add(tok);
                }
            }
            ts.end();
        }
        return List.copyOf(tokens);
    }

    private boolean containsSublist(List<String> haystack, List<String> needle) {
        int maxStart = haystack.size() - needle.size();
        for (int i = 0; i <= maxStart; i++) {
            boolean ok = true;
            for (int j = 0; j < needle.size(); j++) {
                if (!haystack.get(i + j).equals(needle.get(j))) {
                    ok = false;
                    break;
                }
            }
            if (ok) {
                return true;
            }
        }
        return false;
    }

    private void addSuggestionCandidate(
            SynonymTerm term,
            Set<String> target,
            Set<String> seenKeys,
            String lowerQuery,
            String asciiQuery
    ) {
        if (term.asciiLower().equals(asciiQuery) && term.lower().equals(lowerQuery)) {
            return;
        }
        if (seenKeys.add(term.asciiLower())) {
            target.add(term.display());
        }
    }

    private SynonymTerm toSynonymTerm(String raw) {
        String rawNormalized = VietnameseTextNormalizer.normalizeNfc(raw).trim();
        String display = rawNormalized
                .replace('_', ' ')
                .replaceAll("\\s+", " ")
                .trim();
        String lower = display.toLowerCase(Locale.ROOT);
        String asciiLower = VietnameseTextNormalizer.stripDiacritics(lower);
        return new SynonymTerm(display, lower, asciiLower, rawNormalized);
    }

    /**
     * Strict line-by-line pre-validator rejecting empty sides around '=>' and empty tokens around ','.
     */
    private int validateSyntax(String content, List<SynonymRule> collectedRules) {
        String[] lines = content.split("\\R", -1);
        int ruleCount = 0;

        for (int i = 0; i < lines.length; i++) {
            int lineNum = i + 1;
            String trimmed = lines[i].trim();
            if (trimmed.isEmpty() || trimmed.startsWith("#")) {
                continue;
            }

            if (trimmed.contains("=>")) {
                int firstArrow = trimmed.indexOf("=>");
                int lastArrow = trimmed.lastIndexOf("=>");
                if (firstArrow != lastArrow) {
                    throw new SynonymValidationException(
                            "Line " + lineNum + ": multiple '=>' operators are not allowed",
                            lineNum
                    );
                }

                String lhs = trimmed.substring(0, firstArrow).trim();
                String rhs = trimmed.substring(firstArrow + 2).trim();
                if (lhs.isEmpty()) {
                    throw new SynonymValidationException(
                            "Line " + lineNum + ": left-hand side of '=>' must not be empty",
                            lineNum
                    );
                }
                if (rhs.isEmpty()) {
                    throw new SynonymValidationException(
                            "Line " + lineNum + ": right-hand side of '=>' must not be empty",
                            lineNum
                    );
                }

                List<SynonymTerm> inputs = validateCommaList(lhs, lineNum, "left-hand side");
                List<SynonymTerm> outputs = validateCommaList(rhs, lineNum, "right-hand side");
                collectedRules.add(new SynonymRule(inputs, outputs, true));
                ruleCount++;
            } else {
                String[] parts = trimmed.split(",", -1);
                if (parts.length < 2) {
                    throw new SynonymValidationException(
                            "Line " + lineNum + ": synonym rule must contain ',' or '=>'",
                            lineNum
                    );
                }
                List<SynonymTerm> group = validateCommaList(trimmed, lineNum, "synonym group");
                collectedRules.add(new SynonymRule(group, group, false));
                ruleCount++;
            }
        }
        return ruleCount;
    }

    private List<SynonymTerm> validateCommaList(String segment, int lineNum, String context) {
        String[] parts = segment.split(",", -1);
        List<SynonymTerm> terms = new ArrayList<>(parts.length);
        for (String part : parts) {
            if (part.trim().isEmpty()) {
                throw new SynonymValidationException(
                        "Line " + lineNum + ": empty token around ',' in " + context,
                        lineNum
                );
            }
            terms.add(toSynonymTerm(part));
        }
        return List.copyOf(terms);
    }
}
