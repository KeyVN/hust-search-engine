package vn.edu.hust.search.service;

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
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Manages the Solr-format synonym dictionary with strict pre-validation,
 * atomic in-memory reload, and query-time expansion via Lucene 10 SynonymGraphFilter.
 */
@Service
public class SynonymService {

    private static final Logger log = LoggerFactory.getLogger(SynonymService.class);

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

    private record SynonymSnapshot(
            SynonymMap synonymMap,
            int ruleCount,
            Instant loadedAt
    ) {
        static final SynonymSnapshot EMPTY = new SynonymSnapshot(null, 0, null);
    }

    private final Path defaultFilePath;
    private final AtomicReference<SynonymSnapshot> currentSnapshot = new AtomicReference<>(SynonymSnapshot.EMPTY);

    public SynonymService(@Value("${app.synonyms.file-path:/shared/synonyms/synonyms.txt}") String defaultPath) {
        this.defaultFilePath = Path.of(defaultPath);
        loadOnStartupIfExists();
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
        int ruleCount = validateSyntax(normalizedContent);

        SynonymMap parsedMap;
        if (ruleCount == 0) {
            parsedMap = null;
        } else {
            try (VietnameseSegmentedAnalyzer parserAnalyzer = new VietnameseSegmentedAnalyzer(CharArraySet.EMPTY_SET, false)) {
                SolrSynonymParser parser = new SolrSynonymParser(true, true, parserAnalyzer);
                parser.parse(new StringReader(normalizedContent));
                parsedMap = parser.build();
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
        currentSnapshot.set(new SynonymSnapshot(parsedMap, ruleCount, loadedAt));
        return new SynonymReloadResponse("reloaded", ruleCount, loadedAt.toString());
    }

    public int getRuleCount() {
        return currentSnapshot.get().ruleCount();
    }

    /**
     * Expands query tokens using Lucene's SynonymGraphFilter, returning only newly added
     * synonym tokens (TypeAttribute == SynonymGraphFilter.TYPE_SYNONYM) not present in the original query.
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

        try (VietnameseSegmentedAnalyzer baseAnalyzer = new VietnameseSegmentedAnalyzer(CharArraySet.EMPTY_SET, false);
             TokenStream baseStream = baseAnalyzer.tokenStream("synonym", joined);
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

    /**
     * Strict line-by-line pre-validator rejecting empty sides around '=>' and empty tokens around ','.
     */
    private int validateSyntax(String content) {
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

                validateCommaList(lhs, lineNum, "left-hand side");
                validateCommaList(rhs, lineNum, "right-hand side");
                ruleCount++;
            } else {
                String[] parts = trimmed.split(",", -1);
                if (parts.length < 2) {
                    throw new SynonymValidationException(
                            "Line " + lineNum + ": synonym rule must contain ',' or '=>'",
                            lineNum
                    );
                }
                validateCommaList(trimmed, lineNum, "synonym group");
                ruleCount++;
            }
        }
        return ruleCount;
    }

    private void validateCommaList(String segment, int lineNum, String context) {
        String[] parts = segment.split(",", -1);
        for (String part : parts) {
            if (part.trim().isEmpty()) {
                throw new SynonymValidationException(
                        "Line " + lineNum + ": empty token around ',' in " + context,
                        lineNum
                );
            }
        }
    }
}
