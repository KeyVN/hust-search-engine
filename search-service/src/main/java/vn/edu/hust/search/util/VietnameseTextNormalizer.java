package vn.edu.hust.search.util;

import java.text.Normalizer;

/**
 * Unicode NFC and Vietnamese diacritic-stripping utilities matching crawler-nlp behavior.
 */
public final class VietnameseTextNormalizer {

    private static final int LOOKUP_TABLE_SIZE = 0x1F00;
    private static final char[] ASCII_LOWER_TABLE = buildAsciiLowerTable();

    private VietnameseTextNormalizer() {
    }

    private static char[] buildAsciiLowerTable() {
        char[] table = new char[LOOKUP_TABLE_SIZE];
        for (int i = 0; i < LOOKUP_TABLE_SIZE; i++) {
            char ch = (char) i;
            if (ch == 'đ' || ch == 'Đ') {
                table[i] = 'd';
            } else if (ch < 128) {
                table[i] = Character.toLowerCase(ch);
            } else {
                String nfd = Normalizer.normalize(String.valueOf(ch), Normalizer.Form.NFD);
                char mapped = Character.toLowerCase(ch);
                for (int j = 0; j < nfd.length(); j++) {
                    char c = nfd.charAt(j);
                    if (Character.getType(c) != Character.NON_SPACING_MARK) {
                        mapped = Character.toLowerCase(c);
                        break;
                    }
                }
                table[i] = mapped;
            }
        }
        return table;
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
        if (ch < LOOKUP_TABLE_SIZE) {
            return ASCII_LOWER_TABLE[ch];
        }
        if (ch == 'đ' || ch == 'Đ') {
            return 'd';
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
