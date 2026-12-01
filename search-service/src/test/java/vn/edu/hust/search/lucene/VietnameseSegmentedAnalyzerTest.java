package vn.edu.hust.search.lucene;

import org.apache.lucene.analysis.TokenStream;
import org.apache.lucene.analysis.tokenattributes.CharTermAttribute;
import org.junit.jupiter.api.Test;

import java.io.IOException;
import java.text.Normalizer;
import java.util.ArrayList;
import java.util.List;

import static org.assertj.core.api.Assertions.assertThat;

class VietnameseSegmentedAnalyzerTest {

    @Test
    void preservesUnderscoreCompoundTokensAndRemovesStopwords() throws IOException {
        try (VietnameseSegmentedAnalyzer analyzer = new VietnameseSegmentedAnalyzer()) {
            List<String> tokens = tokenize(analyzer, "Học_bổng của Sinh_viên Đại_học Bách_khoa K68!");
            assertThat(tokens).containsExactly("học_bổng", "sinh_viên", "đại_học", "bách_khoa", "k68");
        }
    }

    @Test
    void normalizesNfdAndNfcToIdenticalTokens() throws IOException {
        String nfc = Normalizer.normalize("sinh_viên đại_học", Normalizer.Form.NFC);
        String nfd = Normalizer.normalize("sinh_viên đại_học", Normalizer.Form.NFD);
        assertThat(nfd).isNotEqualTo(nfc);

        try (VietnameseSegmentedAnalyzer analyzer = new VietnameseSegmentedAnalyzer()) {
            List<String> nfcTokens = tokenize(analyzer, nfc);
            List<String> nfdTokens = tokenize(analyzer, nfd);
            assertThat(nfdTokens).isEqualTo(nfcTokens);
            assertThat(nfcTokens).containsExactly("sinh_viên", "đại_học");
        }
    }

    private List<String> tokenize(VietnameseSegmentedAnalyzer analyzer, String text) throws IOException {
        List<String> result = new ArrayList<>();
        try (TokenStream stream = analyzer.tokenStream("content", text)) {
            CharTermAttribute termAttr = stream.addAttribute(CharTermAttribute.class);
            stream.reset();
            while (stream.incrementToken()) {
                result.add(termAttr.toString());
            }
            stream.end();
        }
        return result;
    }
}
