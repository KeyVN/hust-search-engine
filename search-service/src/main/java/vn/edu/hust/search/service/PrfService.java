package vn.edu.hust.search.service;

import org.apache.lucene.index.IndexReader;
import org.apache.lucene.index.Term;
import org.apache.lucene.index.Terms;
import org.apache.lucene.index.TermsEnum;
import org.apache.lucene.search.ScoreDoc;
import org.apache.lucene.util.BytesRef;
import org.springframework.stereotype.Service;
import vn.edu.hust.search.lucene.LuceneSchema;
import vn.edu.hust.search.lucene.VietnameseStopwords;

import java.io.IOException;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Pseudo-Relevance Feedback (PRF) term extractor based on Lucene 10 TermVectors.
 * Scores candidate terms from Top-K Pass 1 documents using:
 *   score(t) = (1 / K) * sum_{d in TopK}(tf(t, d) * idf(t))
 * while filtering stopwords, pure numbers, length < 2, df / N > 0.5,
 * and excluding both original query tokens and expanded synonyms.
 */
@Service
public class PrfService {

    public static final int MIN_K = 1;
    public static final int MAX_K = 20;
    public static final int MIN_M = 1;
    public static final int MAX_M = 15;
    public static final float PRF_BETA = 0.35f;
    private static final double MAX_DF_RATIO = 0.5;

    public int clampK(int prfK) {
        return Math.max(MIN_K, Math.min(MAX_K, prfK));
    }

    public int clampM(int prfM) {
        return Math.max(MIN_M, Math.min(MAX_M, prfM));
    }

    public List<String> extractExpansionTerms(
            IndexReader reader,
            ScoreDoc[] pass1Hits,
            int k,
            int m,
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms
    ) throws IOException {
        int totalDocs = reader.numDocs();
        if (totalDocs <= 0 || pass1Hits == null || pass1Hits.length == 0) {
            return List.of();
        }

        Set<String> excluded = new HashSet<>();
        addLowercased(excluded, queryTokens);
        addLowercased(excluded, asciiTokens);
        addLowercased(excluded, expandedSynonyms);

        int limitK = Math.min(k, pass1Hits.length);
        Map<String, Double> termScores = new HashMap<>();
        Map<String, Integer> dfCache = new HashMap<>();

        for (int i = 0; i < limitK; i++) {
            int docId = pass1Hits[i].doc;
            Terms tv = reader.termVectors().get(docId, LuceneSchema.CONTENT);
            if (tv == null) {
                continue;
            }
            TermsEnum termsEnum = tv.iterator();
            BytesRef bytesRef;
            while ((bytesRef = termsEnum.next()) != null) {
                String term = bytesRef.utf8ToString().toLowerCase(Locale.ROOT);
                if (!isEligibleTerm(term, excluded)) {
                    continue;
                }

                int df = dfCache.computeIfAbsent(term, t -> {
                    try {
                        return reader.docFreq(new Term(LuceneSchema.CONTENT, t));
                    } catch (IOException ex) {
                        return totalDocs;
                    }
                });
                if (df <= 0 || ((double) df / totalDocs) > MAX_DF_RATIO) {
                    continue;
                }

                long tf = Math.max(1L, termsEnum.totalTermFreq());
                double idf = Math.log((totalDocs + 1.0) / (df + 1.0)) + 1.0;
                double contribution = (tf * idf) / k;
                termScores.merge(term, contribution, Double::sum);
            }
        }

        return termScores.entrySet().stream()
                .sorted(Comparator.<Map.Entry<String, Double>>comparingDouble(Map.Entry::getValue).reversed()
                        .thenComparing(Map.Entry::getKey))
                .limit(m)
                .map(Map.Entry::getKey)
                .toList();
    }

    private boolean isEligibleTerm(String term, Set<String> excluded) {
        if (term == null || term.length() < 2) {
            return false;
        }
        if (excluded.contains(term)) {
            return false;
        }
        if (VietnameseStopwords.isStopword(term)) {
            return false;
        }
        boolean allDigits = true;
        for (int i = 0; i < term.length(); i++) {
            if (!Character.isDigit(term.charAt(i))) {
                allDigits = false;
                break;
            }
        }
        return !allDigits;
    }

    private void addLowercased(Set<String> target, List<String> terms) {
        if (terms == null) {
            return;
        }
        for (String term : terms) {
            if (term != null && !term.isBlank()) {
                target.add(term.toLowerCase(Locale.ROOT));
            }
        }
    }
}
