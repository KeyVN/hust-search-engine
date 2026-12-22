package vn.edu.hust.search.lucene;

import org.apache.lucene.document.Document;
import org.apache.lucene.document.Field;
import org.apache.lucene.document.FieldType;
import org.apache.lucene.document.LongPoint;
import org.apache.lucene.document.NumericDocValuesField;
import org.apache.lucene.document.SortedDocValuesField;
import org.apache.lucene.document.StoredField;
import org.apache.lucene.document.StringField;
import org.apache.lucene.document.TextField;
import org.apache.lucene.index.IndexOptions;
import org.apache.lucene.util.BytesRef;
import vn.edu.hust.search.dto.BatchDocumentItem;
import vn.edu.hust.search.util.VietnameseTextNormalizer;

import java.net.URI;
import java.text.Normalizer;
import java.util.Locale;
import java.util.Set;

/**
 * Lucene 10.1.0 field schema constants and document mapper for HUST crawled documents.
 */
public final class LuceneSchema {

    public static final String DOC_ID = "doc_id";
    public static final String URL = "url";
    public static final String SUBDOMAIN = "subdomain";
    public static final String DOC_TYPE = "doc_type";
    public static final String IS_SCANNED = "is_scanned";
    public static final String IS_HUB = "is_hub";
    public static final String PUBLISHED_AT = "published_at";
    public static final String CRAWLED_AT = "crawled_at";

    public static final String TITLE = "title";
    public static final String INTRO = "intro";
    public static final String CONTENT = "content";
    public static final String TITLE_ASCII = "title_ascii";
    public static final String INTRO_ASCII = "intro_ascii";
    public static final String CONTENT_ASCII = "content_ascii";

    public static final String TITLE_RAW = "title_raw";
    public static final String INTRO_RAW = "intro_raw";
    public static final String CONTENT_RAW = "content_raw";

    private static final Set<String> HUB_PATHS = Set.of(
            "", "/", "/vi", "/vi/", "/en", "/en/", "/index.html", "/index.php"
    );

    public static final FieldType CONTENT_FIELD_TYPE;

    static {
        FieldType ft = new FieldType();
        ft.setIndexOptions(IndexOptions.DOCS_AND_FREQS_AND_POSITIONS_AND_OFFSETS);
        ft.setTokenized(true);
        ft.setStored(false);
        ft.setStoreTermVectors(true);
        ft.setStoreTermVectorPositions(true);
        ft.setStoreTermVectorOffsets(true);
        ft.freeze();
        CONTENT_FIELD_TYPE = ft;
    }

    private LuceneSchema() {
    }

    public static Document toLuceneDocument(BatchDocumentItem item) {
        Document doc = new Document();

        String docId = item.docId().trim();
        String url = item.url().trim();
        String subdomain = item.subdomain().trim().toLowerCase();
        String docType = item.docType().trim().toLowerCase();

        doc.add(new StringField(DOC_ID, docId, Field.Store.YES));
        doc.add(new StringField(URL, url, Field.Store.YES));

        doc.add(new StringField(SUBDOMAIN, subdomain, Field.Store.YES));
        doc.add(new SortedDocValuesField(SUBDOMAIN, new BytesRef(subdomain)));

        doc.add(new StringField(DOC_TYPE, docType, Field.Store.YES));
        doc.add(new SortedDocValuesField(DOC_TYPE, new BytesRef(docType)));

        boolean isScanned = Boolean.TRUE.equals(item.isScanned());
        doc.add(new StringField(IS_SCANNED, Boolean.toString(isScanned), Field.Store.YES));

        boolean isHub = isHubUrl(url);
        doc.add(new StringField(IS_HUB, Boolean.toString(isHub), Field.Store.YES));

        if (item.publishedAt() != null) {
            long publishedAt = item.publishedAt();
            doc.add(new LongPoint(PUBLISHED_AT, publishedAt));
            doc.add(new NumericDocValuesField(PUBLISHED_AT, publishedAt));
            doc.add(new StoredField(PUBLISHED_AT, publishedAt));
        }

        if (item.crawledAt() != null) {
            long crawledAt = item.crawledAt();
            doc.add(new LongPoint(CRAWLED_AT, crawledAt));
            doc.add(new NumericDocValuesField(CRAWLED_AT, crawledAt));
            doc.add(new StoredField(CRAWLED_AT, crawledAt));
        }

        String titleRaw = normalizeNfc(item.titleRaw());
        String introRaw = normalizeNfc(item.introRaw());
        String contentRaw = normalizeNfc(item.contentRaw());
        String titleSegmented = normalizeNfc(nonBlankOrFallback(item.titleSegmented(), titleRaw));
        String introSegmented = normalizeNfc(nonBlankOrFallback(item.introSegmented(), introRaw));
        String contentSegmented = normalizeNfc(nonBlankOrFallback(item.contentSegmented(), contentRaw));
        String titleAscii = normalizeAsciiField(item.titleAscii());
        String introAscii = (item.introAscii() != null && !item.introAscii().isBlank())
                ? normalizeAsciiField(item.introAscii())
                : (!introSegmented.isBlank()
                    ? normalizeAsciiField(VietnameseTextNormalizer.stripDiacritics(introSegmented))
                    : "");
        String contentAscii = normalizeAsciiField(item.contentAscii());

        doc.add(new TextField(TITLE, titleSegmented, Field.Store.NO));
        doc.add(new TextField(TITLE_ASCII, titleAscii, Field.Store.NO));
        doc.add(new StoredField(TITLE_RAW, titleRaw));

        doc.add(new TextField(INTRO, introSegmented, Field.Store.NO));
        doc.add(new TextField(INTRO_ASCII, introAscii, Field.Store.NO));
        doc.add(new StoredField(INTRO_RAW, introRaw));

        doc.add(new Field(CONTENT, contentSegmented, CONTENT_FIELD_TYPE));
        doc.add(new TextField(CONTENT_ASCII, contentAscii, Field.Store.NO));
        doc.add(new StoredField(CONTENT_RAW, contentRaw));

        return doc;
    }

    public static boolean isHubUrl(String rawUrl) {
        if (rawUrl == null || rawUrl.isBlank()) {
            return false;
        }
        String trimmed = rawUrl.trim();
        String path;
        String query;
        String fragment;
        try {
            URI uri = URI.create(trimmed);
            path = uri.getRawPath();
            query = uri.getRawQuery();
            fragment = uri.getRawFragment();
        } catch (IllegalArgumentException ex) {
            int hashIdx = trimmed.indexOf('#');
            fragment = hashIdx >= 0 ? trimmed.substring(hashIdx + 1) : null;
            String withoutFrag = hashIdx >= 0 ? trimmed.substring(0, hashIdx) : trimmed;
            int queryIdx = withoutFrag.indexOf('?');
            query = queryIdx >= 0 ? withoutFrag.substring(queryIdx + 1) : null;
            String withoutQuery = queryIdx >= 0 ? withoutFrag.substring(0, queryIdx) : withoutFrag;
            int schemeIdx = withoutQuery.indexOf("://");
            if (schemeIdx >= 0) {
                int slashIdx = withoutQuery.indexOf('/', schemeIdx + 3);
                path = slashIdx >= 0 ? withoutQuery.substring(slashIdx) : "";
            } else {
                path = withoutQuery;
            }
        }
        if ((query != null && !query.isBlank()) || (fragment != null && fragment.startsWith("/"))) {
            return false;
        }
        String normalizedPath = path == null ? "" : path.trim().toLowerCase(Locale.ROOT);
        return HUB_PATHS.contains(normalizedPath);
    }

    private static String normalizeNfc(String value) {
        if (value == null || value.isEmpty()) {
            return "";
        }
        return Normalizer.normalize(value, Normalizer.Form.NFC);
    }

    /**
     * Normalizes *_ascii fields to NFC and splits PyVi underscore-joined compound tokens
     * into space-separated single words so diacritic-free queries match reliably.
     */
    public static String normalizeAsciiField(String value) {
        if (value == null || value.isBlank()) {
            return "";
        }
        return normalizeNfc(value)
                .replace('_', ' ')
                .replaceAll("\\s+", " ")
                .trim();
    }

    private static String nonBlankOrFallback(String primary, String fallback) {
        if (primary != null && !primary.isBlank()) {
            return primary;
        }
        return nullToEmpty(fallback);
    }

    private static String nullToEmpty(String value) {
        return value == null ? "" : value;
    }
}
