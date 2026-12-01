package vn.edu.hust.search.util;

import java.text.Normalizer;

/**
 * Unicode NFC and Vietnamese diacritic-stripping utilities matching crawler-nlp behavior.
 */
public final class VietnameseTextNormalizer {

    private VietnameseTextNormalizer() {
    }

    public static String normalizeNfc(String text) {
        if (text == null || text.isEmpty()) {
            return "";
        }
        return Normalizer.normalize(text, Normalizer.Form.NFC);
    }

    /**
     * Strips Vietnamese diacritics including explicit 'đ'/'Đ' -> 'd'/'D' mapping.
     */
    public static String stripDiacritics(String text) {
        if (text == null || text.isEmpty()) {
            return "";
        }
        String mapped = text.replace('đ', 'd').replace('Đ', 'D');
        String nfd = Normalizer.normalize(mapped, Normalizer.Form.NFD);
        StringBuilder sb = new StringBuilder(nfd.length());
        for (int i = 0; i < nfd.length(); i++) {
            char ch = nfd.charAt(i);
            if (Character.getType(ch) != Character.NON_SPACING_MARK) {
                sb.append(ch);
            }
        }
        return Normalizer.normalize(sb.toString(), Normalizer.Form.NFC);
    }

    /**
     * Maps a single NFC character to its lowercase ASCII base character (1-to-1 length preserving).
     */
    public static char toAsciiBaseLower(char ch) {
        if (ch == 'đ' || ch == 'Đ') {
            return 'd';
        }
        if (ch < 128) {
            return Character.toLowerCase(ch);
        }
        String nfd = Normalizer.normalize(String.valueOf(ch), Normalizer.Form.NFD);
        for (int i = 0; i < nfd.length(); i++) {
            char c = nfd.charAt(i);
            if (Character.getType(c) != Character.NON_SPACING_MARK) {
                return Character.toLowerCase(c);
            }
        }
        return Character.toLowerCase(ch);
    }
}
