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
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;

/**
 * Pseudo-Relevance Feedback (PRF) term extractor based on RM3-style language modeling
 * over Lucene 10 TermVectors:
 *   - Uses sublinear term frequency: stf(t, d) = 1 + log(tf(t, d))
 *   - Normalizes by document sublinear TF mass: P(t | D) = stf(t, d) / sum_w stf(w, d)
 *   - Weights feedback documents by normalized Pass 1 score: P(D | Q)
 *   - Applies IDF damping while filtering stopwords, digits, length &lt; 2, df / N &gt; 0.5,
 *     original query tokens, and expanded synonyms.
 */
@Service
public class PrfService {

    public record WeightedTerm(String term, double weight) {
    }

    public static final int MIN_K = 1;
    public static final int MAX_K = 20;
    public static final int MIN_M = 1;
    public static final int MAX_M = 15;
    public static final float PRF_BETA = 0.45f;
    private static final double MAX_DF_RATIO = 0.5;
    private static final int MAX_CANDIDATES_PER_DOC = 150;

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
        return extractWeightedExpansionTerms(reader, pass1Hits, k, m, queryTokens, asciiTokens, expandedSynonyms)
                .stream()
                .map(WeightedTerm::term)
                .toList();
    }

    public List<WeightedTerm> extractWeightedExpansionTerms(
            IndexReader reader,
            ScoreDoc[] pass1Hits,
            int k,
            int m,
            List<String> queryTokens,
            List<String> asciiTokens,
            List<String> expandedSynonyms
    ) throws IOException {
        int totalDocs = reader.numDocs();
        if (totalDocs <= 0 || pass1Hits == null || pass1Hits.length == 0 || k <= 0 || m <= 0) {
            return List.of();
        }

        Set<String> excluded = new HashSet<>();
        addLowercased(excluded, queryTokens);
        addLowercased(excluded, asciiTokens);
        addLowercased(excluded, expandedSynonyms);

        int limitK = Math.min(k, pass1Hits.length);
        double[] docWeights = computeDocWeights(pass1Hits, limitK);

        Map<String, Double> termScores = new HashMap<>();
        Map<String, Integer> dfCache = new HashMap<>();

        for (int i = 0; i < limitK; i++) {
            double docWeight = docWeights[i];
            if (docWeight <= 0.0) {
                continue;
            }
            int docId = pass1Hits[i].doc;
            Terms tv = reader.termVectors().get(docId, LuceneSchema.CONTENT);
            if (tv == null) {
                continue;
            }

            List<TermTf> candidates = new ArrayList<>();
            double totalSublinearTf = 0.0;
            TermsEnum termsEnum = tv.iterator();
            BytesRef bytesRef;
            while ((bytesRef = termsEnum.next()) != null) {
                String term = bytesRef.utf8ToString().toLowerCase(Locale.ROOT);
                if (!isEligibleTerm(term, excluded)) {
                    continue;
                }
                long tf = Math.max(1L, termsEnum.totalTermFreq());
                double stf = 1.0 + Math.log(tf);
                totalSublinearTf += stf;
                candidates.add(new TermTf(term, stf));
            }

            if (candidates.isEmpty() || totalSublinearTf <= 0.0) {
                continue;
            }

            if (candidates.size() > MAX_CANDIDATES_PER_DOC) {
                candidates.sort(Comparator.comparingDouble(TermTf::stf).reversed());
                candidates = candidates.subList(0, MAX_CANDIDATES_PER_DOC);
            }

            for (TermTf cand : candidates) {
                int df = dfCache.computeIfAbsent(cand.term(), t -> {
                    try {
                        return reader.docFreq(new Term(LuceneSchema.CONTENT, t));
                    } catch (IOException ex) {
                        return totalDocs;
                    }
                });
                if (df <= 0 || ((double) df / totalDocs) > MAX_DF_RATIO) {
                    continue;
                }

                double probTermGivenDoc = cand.stf() / totalSublinearTf;
                double idf = Math.log((totalDocs + 1.0) / (df + 1.0)) + 1.0;
                double contribution = docWeight * probTermGivenDoc * idf;
                termScores.merge(cand.term(), contribution, Double::sum);
            }
        }

        List<Map.Entry<String, Double>> topEntries = termScores.entrySet().stream()
                .sorted(Comparator.<Map.Entry<String, Double>>comparingDouble(Map.Entry::getValue).reversed()
                        .thenComparing(Map.Entry::getKey))
                .limit(m)
                .toList();

        if (topEntries.isEmpty()) {
            return List.of();
        }

        double maxScore = topEntries.get(0).getValue();
        if (maxScore <= 0.0) {
            return List.of();
        }

        List<WeightedTerm> weighted = new ArrayList<>(topEntries.size());
        for (Map.Entry<String, Double> entry : topEntries) {
            weighted.add(new WeightedTerm(entry.getKey(), entry.getValue() / maxScore));
        }
        return List.copyOf(weighted);
    }

    private double[] computeDocWeights(ScoreDoc[] hits, int limitK) {
        double[] weights = new double[limitK];
        double sumScore = 0.0;
        for (int i = 0; i < limitK; i++) {
            double s = Float.isFinite(hits[i].score) ? Math.max(0.0, hits[i].score) : 0.0;
            weights[i] = s;
            sumScore += s;
        }
        if (sumScore <= 0.0) {
            double uniform = 1.0 / limitK;
            for (int i = 0; i < limitK; i++) {
                weights[i] = uniform;
            }
            return weights;
        }
        for (int i = 0; i < limitK; i++) {
            weights[i] /= sumScore;
        }
        return weights;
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

    private record TermTf(String term, double stf) {
    }
}
