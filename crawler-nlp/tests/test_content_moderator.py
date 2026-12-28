from __future__ import annotations

import json
from pathlib import Path

import pytest

from crawler_nlp.content_moderator import (
    ContentModerator,
    check_url_moderation,
    moderate_document,
    reload_default_moderator,
)


@pytest.mark.parametrize(
    "bad_url,anchor",
    [
        ("https://bme.hust.edu.vn/2022/08/29/mostbet-tr-resmi-web-sitesinde-giris-ve-kayt-olm-4/05/16/15", ""),
        ("https://bme.hust.edu.vn/2022/09/27/pin-up-casino-skachat-apk-na-androi/20/45/27", ""),
        ("https://bme.hust.edu.vn/2022/07/14/kazino-1xbet-igrat-onlajn-besplatno/13/04/35", ""),
        ("https://sce.hust.edu.vn/cam-nang/vip-game-bai-doi-thuong-bao-mat-2-lop", ""),
        ("https://nxbbk.hust.edu.vn/post/nohu-apk-bao-mat-2-lop", ""),
        ("https://sbft.hust.edu.vn/video/ok99-huong-dan-cai-apk-ios", ""),
        ("https://hust.edu.vn/wp-content/uploads/2025/shell.php", ""),
        ("https://hust.edu.vn/tin-tuc/lam-bang-gia-dai-hoc", ""),
        ("https://hust.edu.vn/bai-viet/123", "Chơi nhà cái kubet nhận code miễn phí"),
    ],
)
def test_tier1_blocks_malicious_urls_and_spam_anchors(bad_url: str, anchor: str) -> None:
    res = check_url_moderation(bad_url, anchor)
    assert res.is_blocked, f"Expected blocked for {bad_url!r} ({anchor!r}), got {res}"
    assert res.score >= 50.0
    assert res.reasons


@pytest.mark.parametrize(
    "good_url,anchor",
    [
        ("https://svbk.hust.edu.vn/vi/news/tin-hoat-dong/chuc-mung-dai-hoi-doan-truong-dai-hoc-bkhn-khoa-xxxvi-thanh-cong-tot-dep-279572.html", "Đại hội Đoàn khóa XXXVI"),
        ("https://soict.hust.edu.vn/canh-bao-tinh-trang-dang-ky-hoc-tap-chiem-slot-giua-cac-ctdt.html", "Cảnh báo chiếm slot đăng ký"),
        ("https://sme.hust.edu.vn/vi/news/tin-bai/sme-ket-thuc-vong-bang-giai-bong-da-can-bo-bach-khoa", "Vòng bảng giải bóng đá"),
        ("https://bme.hust.edu.vn/2020/12/03/ky-thuat-y-sinh-tai-dai-hoc-bach-khoa-ha-noi-co-gi-hap-dan", "Kỹ thuật Y sinh"),
        ("https://icpt.hust.edu.vn/en/article/specialist-training-2023.html", "Specialist training"),
        ("https://fpt.hust.edu.vn/en/news/socialism-and-philosophy-2024.html", "Socialism course"),
        ("https://bkcs.hust.edu.vn/courses/malware-analysis", "Malware Analysis"),
    ],
)
def test_tier1_allows_legitimate_hust_urls_without_false_positives(good_url: str, anchor: str) -> None:
    res = check_url_moderation(good_url, anchor)
    assert res.is_approved, f"False positive on {good_url!r}: {res}"
    assert res.status == "APPROVED"


def test_group_a_rejects_pure_gambling_spam_vn_and_intl() -> None:
    vn_res = moderate_document(
        url="https://sce.hust.edu.vn/cam-nang/vip-game-bai-doi-thuong-bao-mat-2-lop-va-kiem-chung-doi",
        title="Vip game bài đổi thưởng: Bảo mật 2 lớp và kiểm chứng đối soát VietQR 30 giây",
        intro="Phân tích slot game nổ hũ và hướng dẫn nạp rút nhanh chóng.",
        content="Trang nổ hũ uy tín, game bài đổi thưởng, nhận code miễn phí tại shbet và ok99. " * 4,
    )
    assert vn_res.status == "REJECTED"
    assert vn_res.score >= 70.0
    assert any(r.startswith("group_a_") for r in vn_res.reasons)

    intl_res = moderate_document(
        url="https://bme.hust.edu.vn/2022/09/20/mostbet-tuerkiyede-casinos-mostbet-online-slotlar",
        title="Mostbet: Türkiye'de Casinos Mostbet Online Slotlar Ve Canlı-casino",
        intro="Mostbet giriş kayıt bonusu ve bedava çevirmeler.",
        content="Mostbet bahis kumarhane slotlar online casino bonus 2024. " * 6,
    )
    assert intl_res.status == "REJECTED"
    assert intl_res.score >= 70.0

    illegal_res = moderate_document(
        url="https://bme.hust.edu.vn/2022/01/01/dich-vu-nhanh",
        title="Làm bằng giả đại học uy tín, vay tiền nóng không thế chấp",
        content="Chuyên làm bằng giả, mua bằng đại học có hồ sơ gốc, thuốc kích dục, cho vay nặng lãi.",
    )
    assert illegal_res.status == "REJECTED"


def test_group_a_blocks_injected_spam_on_legitimate_hust_page() -> None:
    res = moderate_document(
        url="https://congnghegiaoduc.hust.edu.vn/",
        title="Khoa Khoa học và Công nghệ Giáo dục",
        intro="",
        content=(
            "kubet Kubet shbet.is Phương thức xét tuyển 01 Xét tuyển Tài năng theo Đề án tuyển sinh "
            "của Đại học Bách khoa Hà Nội. Trong thời đại Cách mạng Công nghiệp 4.0 sinh viên HUST "
            "được đào tạo chương trình hiện đại."
        ),
    )
    assert res.is_blocked
    assert res.status == "QUARANTINED"
    assert any("kubet" in r or "shbet" in r for r in res.reasons)


def test_group_b_detects_foreign_script_keyword_hack() -> None:
    jp_hack = moderate_document(
        url="https://bme.hust.edu.vn/2023/item-999",
        title="ブランドコピー スーパーコピー N級品 激安",
        content="高品質のスーパーコピー時計とブランドバッグのオンライン通販サイトです。" * 5,
    )
    assert jp_hack.is_blocked
    assert any("group_b_cjk_script" in r for r in jp_hack.reasons)

    thai_hack = moderate_document(
        url="https://bme.hust.edu.vn/2023/thai-slot",
        title="สล็อตเว็บตรง แตกง่าย ไม่ผ่านเอเย่นต์",
        content="เว็บพนันออนไลน์ ฝากถอนไม่มีขั้นต่ำ สมัครสมาชิกวันนี้รับโบนัสฟรี " * 5,
    )
    assert thai_hack.is_blocked
    assert any("group_b_thai_script" in r for r in thai_hack.reasons)

    cyr_casino = moderate_document(
        url="https://bme.hust.edu.vn/2022/09/24/gamma-kazino-ofitsialnyj-sajt",
        title="Гамма Казино: Официальный Сайт, Зеркало, Вход, Регистрация",
        content="Лучшие онлайн-казино и букмекерская контора с бонусами, ставки на спорт и слоты. " * 6,
    )
    assert cyr_casino.status == "REJECTED"
    assert any("group_b_cyrillic_script" in r for r in cyr_casino.reasons)

    ar_casino = moderate_document(
        url="https://bme.hust.edu.vn/2022/08/23/1xbet-85-1000-5/19/28/03",
        title="1xbet مصر دليل المصريون مكافآت تصل الى 85, 1000 جنيه",
        content="مكافآت المراهنات الرياضية اون لاين كازينو 1xbet مصر. " * 6,
    )
    assert ar_casino.status == "REJECTED"
    assert any("group_b_arabic_script" in r for r in ar_casino.reasons)


def test_group_c_rejects_deface_directory_listing_errors_and_server_placeholders() -> None:
    defaced = moderate_document(
        url="https://soict.hust.edu.vn/index.html",
        title="Hacked by DarkCyberTeam",
        content="Hacked by DarkCyberTeam. Đại học Bách khoa Hà Nội HUST.",
    )
    assert defaced.status == "REJECTED"
    assert any("group_c_deface" in r for r in defaced.reasons)

    dir_list = moderate_document(
        url="https://research.hust.edu.vn/uploads/",
        title="Index of /uploads/",
        content="Index of /uploads/ Parent Directory backup.sql config.php",
    )
    assert dir_list.status == "REJECTED"
    assert any("group_c_directory_listing" in r for r in dir_list.reasons)

    php_err = moderate_document(
        url="https://sme.hust.edu.vn/page.php",
        title="Error",
        content="Fatal error: Uncaught PDOException: SQLSTATE[HY000] [1045] in /var/www/html/db.php on line 42 Stack trace: #0 main",
    )
    assert php_err.status == "REJECTED"
    assert any("group_c_tech_error" in r for r in php_err.reasons)

    web_placeholder = moderate_document(
        url="https://hosting-cwp152.hust.edu.vn/",
        title="Web server",
        content="The web server is working No website is configured at this address. If you are the owner of this site, check that the domain points to the right server.",
    )
    assert web_placeholder.status == "REJECTED"
    assert any("group_c_server_placeholder" in r for r in web_placeholder.reasons)

    tomcat_placeholder = moderate_document(
        url="https://csvc.hust.edu.vn/",
        title="Apache Tomcat/10.1.55",
        content="If you're seeing this, you've successfully installed Tomcat. Congratulations!",
    )
    assert tomcat_placeholder.status == "REJECTED"
    assert any("group_c_server_placeholder" in r for r in tomcat_placeholder.reasons)


def test_group_d_detects_external_link_farm_but_ignores_internal_hust_hub() -> None:
    ext_links = [f"https://spam-site-{i}.xyz/buy-now" for i in range(25)]
    farm_res = moderate_document(
        url="https://bme.hust.edu.vn/links-page",
        title="Useful links directory",
        content="Check out these great offers: " + " ".join(ext_links),
        outlinks=ext_links,
    )
    assert farm_res.is_blocked
    assert any("group_d_link_farm" in r for r in farm_res.reasons)

    internal_links = [f"https://scls.hust.edu.vn/vi/news/article-{i}.html" for i in range(300)]
    hub_res = moderate_document(
        url="https://scls.hust.edu.vn/vi/news",
        title="Tin tức - Trường Hóa và Khoa học sự sống HUST",
        content="Danh sách tin tức sự kiện đào tạo sinh viên Đại học Bách khoa Hà Nội " * 10,
        outlinks=internal_links,
    )
    assert hub_res.status == "APPROVED"


def test_academic_whitelist_prevents_false_positives_on_hust_research_and_language_docs() -> None:
    # 1. Cybersecurity / malware analysis course
    sec_res = moderate_document(
        url="https://bkcs.hust.edu.vn/courses/malware-analysis",
        title="Malware Analysis – Bach Khoa Cybersecurity Center",
        content=(
            "Học phần an toàn thông tin tại Đại học Bách khoa Hà Nội (HUST). "
            "Sinh viên nghiên cứu về SQL injection, phishing, stack trace analysis, "
            "penetration testing và vulnerability assessment."
        ),
    )
    assert sec_res.status == "APPROVED", f"Cybersecurity course falsely flagged: {sec_res}"

    # 2. Probability & statistics / game theory
    prob_res = moderate_document(
        url="https://fami.hust.edu.vn/de-cuong-xac-suat-thong-ke",
        title="Đề cương học phần Xác suất thống kê và Lý thuyết trò chơi",
        content=(
            "Giảng viên Đại học Bách khoa Hà Nội giảng dạy xác suất thống kê, mô phỏng Monte Carlo, "
            "chuỗi Markov và lý thuyết trò chơi ngẫu nhiên cho sinh viên Toán - Tin."
        ),
    )
    assert prob_res.status == "APPROVED", f"Probability course falsely flagged: {prob_res}"

    # 3. Legitimate faculty CV with CJK publications
    cv_res = moderate_document(
        url="https://sep.hust.edu.vn/can-bo/ts-tran-kim-tuan.html",
        title="TS. Trần Kim Tuấn | Khoa Vật lý kỹ thuật - Đại học Bách khoa Hà Nội",
        content=(
            "Giảng viên Đại học Bách khoa Hà Nội. Quá trình đào tạo, nghiên cứu khoa học, "
            "công bố IEEE, Springer, luận văn thạc sĩ và luận án tiến sĩ. "
            "日本語論文: 光学薄膜の特性評価と応用に関する研究 (2022). "
            "Tạp chí khoa học vật lý kỹ thuật, hướng dẫn sinh viên làm đồ án tốt nghiệp. " * 6
        ),
    )
    assert cv_res.status == "APPROVED", f"Faculty CV with CJK paper falsely flagged: {cv_res}"

    # 4. International summer school PDF (PKU)
    pku_res = moderate_document(
        url="https://soict.hust.edu.vn/wp-content/uploads/PKU-CS-Summer-School-2026.pdf",
        title="PKU CS Summer School 2026",
        content=(
            "International Summer School in Computer Science for HUST students. "
            "University exchange program, syllabus, scholarship and abstract submission. "
            "北京大学计算机学院暑期学校欢迎各位同学申请参加课程交流项目。 "
            "Courses cover AI, systems, and cybersecurity research." * 4
        ),
    )
    assert pku_res.status == "APPROVED", f"PKU exchange PDF falsely flagged: {pku_res}"

    # 5. Template with XXX placeholders & Roman numeral XXXVI
    union_res = moderate_document(
        url="https://svbk.hust.edu.vn/vi/news/tin-hoat-dong/dai-hoi-doan-khoa-xxxvi.html",
        title="Chúc mừng Đại hội Đoàn Trường ĐHBK Hà Nội khóa XXXVI",
        content=(
            "Đại hội đại biểu Đoàn Thanh niên Cộng sản Hồ Chí Minh Đại học Bách khoa Hà Nội "
            "khóa XXXVI thành công tốt đẹp. Mẫu báo cáo có mã số XXX-2025."
        ),
    )
    assert union_res.status == "APPROVED", f"Student union page falsely flagged: {union_res}"


def test_custom_rules_file_and_reload(tmp_path: Path) -> None:
    custom_rules = {
        "version": 1,
        "thresholds": {"quarantine": 20.0, "reject": 50.0, "url_block": 30.0},
        "url_rules": {
            "custom_bad": {
                "weight": 40.0,
                "category": "url_custom",
                "patterns": ["forbidden-token"],
            }
        },
        "content_rules": {
            "group_a_seo_spam": {
                "title_intro_multiplier": 1.5,
                "categories": {
                    "custom_spam": {
                        "weight_per_match": 30.0,
                        "unique_bonus": 0.0,
                        "max_score": 100.0,
                        "terms": ["secretspamword"],
                    }
                },
            }
        },
        "academic_whitelist": {"context_terms": [], "protected_subdomains": [], "max_discount": 0.0},
    }
    rules_file = tmp_path / "custom_rules.json"
    rules_file.write_text(json.dumps(custom_rules), encoding="utf-8")

    mod = ContentModerator.from_rules_file(rules_file)
    assert mod.check_url_moderation("https://hust.edu.vn/forbidden-token").status == "QUARANTINED"
    assert mod.moderate_document("https://hust.edu.vn/x", title="secretspamword").status == "QUARANTINED"

    # Reload default restores standard rules.
    try:
        reload_default_moderator(rules_file)
        assert check_url_moderation("https://hust.edu.vn/forbidden-token").is_blocked
    finally:
        reload_default_moderator()
