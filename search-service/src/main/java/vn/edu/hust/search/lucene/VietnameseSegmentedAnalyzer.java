package vn.edu.hust.search.lucene;

import org.apache.lucene.analysis.Analyzer;
import org.apache.lucene.analysis.CharArraySet;
import org.apache.lucene.analysis.LowerCaseFilter;
import org.apache.lucene.analysis.StopFilter;
import org.apache.lucene.analysis.TokenStream;
import org.apache.lucene.analysis.Tokenizer;
import org.apache.lucene.analysis.util.CharTokenizer;

import java.io.IOException;
import java.io.Reader;
import java.io.StringReader;
import java.io.UncheckedIOException;
import java.text.Normalizer;

/**
 * Lucene 10 analyzer for PyVi-segmented Vietnamese text.
 * Preserves underscore-joined compound tokens (e.g. "sinh_viên"), applies NFC normalization
 * before tokenization, lowercases tokens, and removes Vietnamese stopwords.
 */
public class VietnameseSegmentedAnalyzer extends Analyzer {

    private final CharArraySet stopwords;
    private final boolean applyStopFilter;

    public VietnameseSegmentedAnalyzer() {
        this(VietnameseStopwords.asCharArraySet(), true);
    }

    public VietnameseSegmentedAnalyzer(CharArraySet stopwords, boolean applyStopFilter) {
        this.stopwords = stopwords;
        this.applyStopFilter = applyStopFilter;
    }

    @Override
    protected Reader initReader(String fieldName, Reader reader) {
        try {
            StringBuilder buffer = new StringBuilder();
            char[] chunk = new char[4096];
            int read;
            while ((read = reader.read(chunk)) != -1) {
                buffer.append(chunk, 0, read);
            }
            String normalized = Normalizer.normalize(buffer.toString(), Normalizer.Form.NFC);
            return new StringReader(normalized);
        } catch (IOException ex) {
            throw new UncheckedIOException("Failed to normalize input reader to Unicode NFC", ex);
        }
    }

    @Override
    protected TokenStreamComponents createComponents(String fieldName) {
        Tokenizer tokenizer = new CharTokenizer() {
            @Override
            protected boolean isTokenChar(int c) {
                return Character.isLetterOrDigit(c) || c == '_';
            }
        };
        TokenStream stream = new LowerCaseFilter(tokenizer);
        if (applyStopFilter && stopwords != null && !stopwords.isEmpty()) {
            stream = new StopFilter(stream, stopwords);
        }
        return new TokenStreamComponents(tokenizer, stream);
    }
}
