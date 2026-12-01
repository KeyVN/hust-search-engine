package vn.edu.hust.search.lucene;

import org.apache.lucene.analysis.CharArraySet;

import java.util.List;
import java.util.Set;

/**
 * Curated Vietnamese stopword set (including segmented underscore forms and common ASCII variants)
 * shared by the Lucene analyzer and PRF term filter.
 */
public final class VietnameseStopwords {

    private static final List<String> WORDS = List.of(
            "và", "của", "là", "có", "cho", "với", "trong", "được", "các", "một",
            "những", "này", "đó", "khi", "để", "từ", "về", "theo", "tại", "trên",
            "đến", "như", "nhưng", "hoặc", "hay", "vì", "do", "nên", "thì", "mà",
            "bị", "bởi", "cũng", "đã", "đang", "sẽ", "không", "chưa", "rất", "lại",
            "còn", "vào", "ra", "lên", "xuống", "sau", "trước", "giữa", "cùng", "qua",
            "nếu", "tuy", "dù", "vẫn", "chỉ", "hơn", "nhất", "nhiều", "ít", "mọi",
            "tất_cả", "khác", "nào", "gì", "ai", "đâu", "sao", "nữa", "thêm", "ngay",
            "luôn", "đều", "rằng", "bằng", "tới", "vừa", "mới", "nơi", "lúc", "này",
            "đây", "kia", "ấy", "họ", "chúng_ta", "chúng_tôi", "tôi", "bạn", "ông", "bà",
            "anh", "chị", "em", "người", "việc", "điều", "cách", "lần", "năm", "ngày",
            "tháng", "về_việc", "của_các", "cho_các", "trong_đó", "ngoài_ra", "tuy_nhiên",
            "va", "cua", "la", "co", "cho", "voi", "trong", "duoc", "cac", "mot",
            "nhung", "nay", "do", "khi", "de", "tu", "ve", "theo", "tai", "tren",
            "den", "nhu", "hoac", "hay", "vi", "nen", "thi", "ma", "bi", "boi",
            "cung", "da", "dang", "se", "khong", "chua", "rat", "lai", "con", "vao",
            "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "with", "is", "are"
    );

    private static final Set<String> WORD_SET = Set.copyOf(WORDS);

    private VietnameseStopwords() {
    }

    public static CharArraySet asCharArraySet() {
        return CharArraySet.unmodifiableSet(new CharArraySet(WORDS, true));
    }

    public static boolean isStopword(String term) {
        return term != null && WORD_SET.contains(term.toLowerCase());
    }
}
