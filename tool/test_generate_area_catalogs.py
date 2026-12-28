"""Unit tests for tool/generate_area_catalogs.py (stdlib only)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate_area_catalogs as gen  # noqa: E402

SAMPLE_HASH = "a" * 64


class GenerateAreaCatalogsTest(unittest.TestCase):
    def test_area_slug_turkish_parity(self) -> None:
        self.assertEqual(gen.area_slug("Muhasebe ve Finansman"), "muhasebe-ve-finansman")
        self.assertEqual(gen.area_slug("Bilişim Teknolojileri"), "bilisim-teknolojileri")
        self.assertEqual(
            gen.area_slug("Güzellik ve Saç Bakım Hizmetleri"),
            "guzellik-ve-sac-bakim-hizmetleri",
        )
        self.assertEqual(gen.area_slug("İnşaat Teknolojisi"), "insaat-teknolojisi")
        self.assertEqual(gen.area_slug("Elektrik-Elektronik"), "elektrik-elektronik")

    def test_loads_all_61_areas(self) -> None:
        areas = gen.load_area_courses()
        self.assertEqual(len(areas), 61)
        self.assertIn("Muhasebe ve Finansman", areas)
        self.assertIn("Bilişim Teknolojileri", areas)

    def test_parse_dbf_and_book_html(self) -> None:
        dbf_html = """
        <div class="card">
          <a href="upload/dbf9/pazarlama.rar" target="_blank">
            <img src="upload/img_cop2/pazarlama.png" alt="Pazarlama ve Perakende" />
          </a>
          <a href="upload/dbf9/pazarlama.rar" target="_blank">
            <ul class="list-group">
              <li><b>Pazarlama ve Perakende</b></li>
              <li>07.09.2026</li>
            </ul>
          </a>
        </div>
        <ul>
          <li><a href="https://meslek.meb.gov.tr/upload/dbf9/bilisim.rar">Bilişim Teknolojileri</a>
          <span>07.09.2026</span></li>
          <li><a href="/upload/dbf9/muhasebe.rar">Muhasebe ve Finansman</a>
          <span>14.09.2026</span></li>
        </ul>
        """
        links = gen.parse_dbf_list_html(dbf_html, 9)
        self.assertEqual(len(links), 3)
        self.assertEqual(links[0].path, "/upload/dbf9/pazarlama.rar")
        self.assertEqual(links[0].title, "Pazarlama ve Perakende")
        self.assertEqual(links[0].date, "07.09.2026")
        self.assertEqual(links[1].path, "/upload/dbf9/bilisim.rar")
        self.assertEqual(links[1].date, "07.09.2026")
        self.assertEqual(links[2].path, "/upload/dbf9/muhasebe.rar")
        self.assertEqual(links[2].date, "14.09.2026")
        matched = gen._match_dbf_link("Pazarlama ve Perakende", links)
        self.assertIsNotNone(matched)
        self.assertEqual(matched.path, "/upload/dbf9/pazarlama.rar")

        book_html = """
        <div class="card">
          <a href="/upload/dersmateryali/pdf/PROGRAMLAMA 9 (Bilisim).pdf" target="_blank">
            <img alt="Bilişim Teknolojileri" />
          </a>
          <a href="/upload/dersmateryali/pdf/PROGRAMLAMA 9 (Bilisim).pdf" target="_blank">
            <ul><li><b>Programlama 9</b></li><li>15.09.2026</li></ul>
          </a>
        </div>
        <tr><td><a href="/upload/dersmateryali/pdf/../evil.pdf">Bad</a></td></tr>
        """
        books = gen.parse_book_list_html(book_html, 9)
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0].path, "/upload/dersmateryali/pdf/PROGRAMLAMA 9 (Bilisim).pdf")
        self.assertEqual(books[0].title, "Programlama 9")
        self.assertEqual(books[0].area_hint, "Bilişim Teknolojileri")
        self.assertEqual(books[0].date, "15.09.2026")

    def test_parse_classic_and_maarif_rows(self) -> None:
        classic_rows = [
            ["Ünite Adı", "Konu", "Süre", "Oran"],
            ["Algoritmaya Giriş", "1", "12", "50"],
            ["Veri Yapıları", "2", "12", "50"],
            ["TOPLAM", "", "24", "100"],
            ["1. Akış Şemaları\n2. Değişkenler", "1. Akış şeması çizer.\n2. Değişken tanımlar."],
            ["1. Listeler\n2. Sözlükler", "1. Liste oluşturur.\n2. Sözlük kullanır."],
        ]
        classic = gen.parse_dbf_rows(
            classic_rows,
            pdf_name="PROGRAMLAMA 10",
            source_url="https://meslek.meb.gov.tr/upload/dbf10/bilisim.rar",
            grade="10",
            pdf_hash=SAMPLE_HASH,
            form_date="10.07.2025",
        )
        self.assertEqual(classic["model"], "classic")
        self.assertEqual(len(classic["units"]), 2)
        self.assertEqual(classic["units"][0]["hours"], "12")
        self.assertIn("Akış Şemaları", classic["units"][0]["E"])

        maarif_rows = [
            ["DERSİN ADI", "BİLİŞİM TEKNOLOJİLERİNİN TEMELLERİ"],
            ["DERSİN SINIFI", "9. Sınıf"],
            ["Donanım", "12/12"],
            ["Yazılım", "12/12"],
            ["TOPLAM", "24/24"],
            ["ÖĞRENME BİRİMİ", "ÖĞRENME ÇIKTISI GRUBU", "İÇERİK ÇERÇEVESİ"],
            ["Donanım", "Donanım bileşenlerini sınıflandırabilme.", "İçerik", "1. Kasa\n2. Bellek"],
            ["Yazılım", "İşletim sistemi kurulumunu yapabilme.", "İçerik", "1. Sistemler\n2. Kurulum"],
            ["ÖĞRENME BİRİMİ", "UYGULAMA FAALİYETLERİ", "İLİŞKİLİ BİLEŞENLER"],
            ["Donanım", "Kasa montajı yapar.", "SDB2.1 D3.3 OB1"],
            ["Yazılım", "İşletim sistemi kurar.", "SDB3.3 D4.2 OB2"],
        ]
        maarif = gen.parse_dbf_rows(
            maarif_rows,
            pdf_name="BTT",
            source_url="https://meslek.meb.gov.tr/upload/dbf9/bilisim.rar",
            grade="9",
            pdf_hash=SAMPLE_HASH,
            form_date="07.09.2026",
        )
        self.assertEqual(maarif["model"], "maarif")
        self.assertEqual(maarif["name"], "BİLİŞİM TEKNOLOJİLERİNİN TEMELLERİ 9")
        self.assertEqual(len(maarif["units"]), 2)
        self.assertEqual(maarif["units"][0]["skills"], "SDB2.1")
        self.assertEqual(maarif["units"][0]["values"], "D3.3")
        self.assertEqual(maarif["units"][0]["literacy"], "OB1")

    def test_toc_pages_and_isbn(self) -> None:
        self.assertEqual(gen.extract_isbn("ISBN: 978-625-5498-90-8"), "978-625-5498-90-8")
        toc = """
        1. Algoritmaya Giriş .......... 14
        2. Veri Yapıları .............. 52
        """
        ranges = gen.parse_toc_pages(toc, ["Algoritmaya Giriş", "Veri Yapıları"])
        self.assertEqual(ranges, {"Algoritmaya Giriş": "14–51", "Veri Yapıları": "52"})

    def test_validate_catalog_and_write_outputs(self) -> None:
        course = {
            "name": "PROGRAMLAMA 10",
            "model": "classic",
            "source": "https://meslek.meb.gov.tr/upload/dbf10/bilisim.rar",
            "units": [{"theme": "Giriş", "hours": "12", "E": "Algoritma", "D": "Açıklar"}],
            "hash": SAMPLE_HASH,
            "formDate": "10.07.2025",
            "grade": "10",
            "schoolType": "MTAL",
            "year": "2026-2027",
            "revision": 1,
            "book": "/upload/dersmateryali/pdf/PROGRAMLAMA 10.pdf",
            "bookDate": "14.09.2026",
        }
        bilisim = {
            "schema": 1,
            "version": 1,
            "area": "Bilişim Teknolojileri",
            "courses": [course],
        }
        muhasebe = {
            "schema": 1,
            "version": 2,
            "area": "Muhasebe ve Finansman",
            "courses": [{**course, "name": "EKONOMİ 9", "grade": "9"}],
        }
        self.assertEqual(gen.validate_catalog(bilisim, "Bilişim Teknolojileri"), [])
        self.assertTrue(gen.validate_catalog(bilisim, "Adalet"))
        bad = {**bilisim, "courses": [{**course, "book": "/evil/path.pdf"}]}
        self.assertTrue(gen.validate_catalog(bad))

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "catalog"
            index = gen.write_catalog_outputs(out, [bilisim])
            self.assertTrue((out / "areas" / "bilisim-teknolojileri.json").exists())
            self.assertEqual(len(index["areas"]), 1)

            index2 = gen.write_catalog_outputs(out, [muhasebe])
            self.assertTrue((out / "muhasebe.json").exists())
            self.assertTrue((out / "areas" / "muhasebe-ve-finansman.json").exists())
            self.assertEqual(len(index2["areas"]), 2)
            loaded = json.loads((out / "index.json").read_text(encoding="utf-8"))
            self.assertEqual(loaded["schema"], 1)
            self.assertEqual(
                [a["slug"] for a in loaded["areas"]],
                ["bilisim-teknolojileri", "muhasebe-ve-finansman"],
            )

    def test_expand_unit_from_dbf_bullets(self) -> None:
        unit = {
            "theme": "Stok Takibi ve Cari İşlemler",
            "hours": "30",
            "E": "Stok Programları\nCari Programlar",
            "D": "Stok programını kullanır.\nCari programını kullanır.",
        }
        bullets = [
            [
                "Stok kavramı açıklanır.",
                "Stok kartı açılır.",
                "Stok kartı açılış işlemleri açıklanır.",
                "Stok hareketleri işlenir.",
                "Stok rapor dökümleri alınır.",
            ],
            [
                "Cari kavramı açıklanır.",
                "Cari kart açılır.",
                "Cari kart açılır.",  # duplicate across page break
                "Cari hareketleri işlenir.",
                "Cari rapor dökümleri alınır.",
            ],
        ]
        changed = gen._expand_unit_from_dbf_bullets(unit, bullets)
        self.assertTrue(changed)
        e_lines = unit["E"].splitlines()
        d_lines = unit["D"].splitlines()
        self.assertEqual(len(e_lines), len(d_lines))
        self.assertGreaterEqual(len(e_lines), 4)
        self.assertTrue(any("Stok Programları –" in ln for ln in e_lines))
        self.assertTrue(any("Cari Programlar –" in ln for ln in e_lines))
        self.assertNotIn("açıklanır", unit["E"].lower())

    def test_toc_structure_and_enrich_no_pages(self) -> None:
        toc_text = """
        İÇİNDEKİLER
        2. STOK TAKİBİ VE CARİ İŞLEMLER ................................ 35
        2.1. STOK PROGRAMI .............................................. 36
        2.1.1. Stok Kavramı ............................................. 39
        2.1.2. Stok Kartı Açma İşlemleri ................................ 42
        2.1.3. Stok Hareketleri ......................................... 52
        2.1.4. Stok Raporları ........................................... 64
        2.2. CARİ PROGRAMLAR ............................................ 69
        2.2.1. Cari Kavramı ............................................. 69
        2.2.2. Cari Hesap Kartları ...................................... 71
        2. ÖLÇME VE DEĞERLENDİRME ....................................... 79
        """
        toc_units = gen.parse_toc_structure(toc_text)
        self.assertEqual(len(toc_units), 1)
        course = {
            "name": "PERAKENDE PAKET PROGRAMLARI 11",
            "units": [
                {
                    "theme": "Stok Takibi ve Cari İşlemler",
                    "hours": "30",
                    "E": "Stok Programları\nCari Programlar",
                    "D": "Stok programını kullanır.\nCari programını kullanır.",
                    "pages": "35–79",
                    "topicPages": "36–68\n69–78",
                }
            ],
        }
        count = gen.enrich_course_with_book_toc(course, toc_units)
        self.assertEqual(count, 1)
        u = course["units"][0]
        e_lines = u["E"].splitlines()
        self.assertEqual(len(e_lines), 6)
        self.assertIn("2.1.", u["E"])
        self.assertIn("2.1.1.", u["E"])
        self.assertIn("2.2.", u["E"])
        self.assertIn("2.2.2.", u["E"])
        self.assertIn("Stok Kavramı", u["E"])
        self.assertIn("Cari Hesap Kartları", u["E"])
        self.assertNotIn("39", u["E"])
        self.assertNotIn("69", u["E"])
        self.assertNotIn("79", u["E"])
        self.assertNotIn("ÖLÇME", u["E"].upper())
        self.assertIn("weights", u)
        self.assertEqual(len(u["weights"].split(",")), len(e_lines))

    def test_toc_preserves_depth4_hierarchy(self) -> None:
        toc_text = """
        İÇİNDEKİLER
        2. STOK TAKİBİ VE CARİ İŞLEMLER ................................ 35
        2.1. STOK PROGRAMI .............................................. 36
        2.1.1. Stok Kavramı ............................................. 39
        2.1.6. Paket Programda Stok Kartı Açma İşlemleri ................ 40
        2.1.6.1. Varyant Tanımlama ...................................... 41
        2.1.6.2. Stok Kartı Açma ........................................ 41
        2.1.6.3. Ürünlere Varyant Atama ................................. 42
        """
        toc_units = gen.parse_toc_structure(toc_text)
        self.assertEqual(len(toc_units), 1)
        course = {
            "name": "PERAKENDE PAKET PROGRAMLARI 11",
            "units": [
                {
                    "theme": "Stok Takibi ve Cari İşlemler",
                    "hours": "20",
                    "E": "Stok Programı",
                    "D": "Stok kartı açar.",
                }
            ],
        }
        gen.enrich_course_with_book_toc(course, toc_units)
        e_text = course["units"][0]["E"]
        self.assertIn("2.1. Stok Programı – 2.1.1. Stok Kavramı", e_text)
        self.assertIn(
            "2.1. Stok Programı – 2.1.6. Paket Programda Stok Kartı Açma İşlemleri – 2.1.6.1. Varyant Tanımlama",
            e_text,
        )
        self.assertIn("2.1.6.2. Stok Kartı Açma", e_text)
        self.assertNotIn("41", e_text)

    def test_toc_fractional_page_weights(self) -> None:
        toc_text = """
        İÇİNDEKİLER
        2. STOK TAKİBİ VE CARİ İŞLEMLER ................................ 35
        2.1. Stok Kavramı ............................................... 39
        2.2. Stok Kartı Kullanım Amacı .................................. 39
        2.3. Stok Hareketleri ........................................... 40
        2. ÖLÇME VE DEĞERLENDİRME ....................................... 46
        """
        toc_units = gen.parse_toc_structure(toc_text)
        self.assertEqual(toc_units[0].get("end_page"), 46)
        labels, weights = gen._collapse_toc_items(
            toc_units[0]["items"],
            6,
            unit_end_page=toc_units[0].get("end_page"),
        )
        self.assertEqual(len(labels), 3)
        # 2 items share page 39 -> 5 each; 1 item spans pages 40..46 -> 60.
        self.assertEqual(weights, [5, 5, 60])

    def test_classic_rows_repairs_truncated_theme_from_detail(self) -> None:
        rows = [
            ["DERSİN KAZANIM TABLOSU", "Muhasebe Hakkında Genel Bilgiler", "2", "21", "10"],
            ["", "Muhasebe Sürecinin", "3", "42", "20"],
            ["TOPLAM", "", "5", "63", "100"],
            [
                "1. Muhasebe Hakkında Genel Bilgiler",
                "1. Muhasebe kavramı\n2. Temel tablolar",
                "1. Muhasebe kavramını açıklar.\n2. Temel tabloları düzenler.",
            ],
            [
                "2. Muhasebe Süreci",
                "1. Açılış bilançosu\n2. Defterlere kayıt\n3. Aylık mizan",
                "1. Açılış bilançosu düzenler.\n2. Defterlere kayıt yapar.\n3. Aylık mizan düzenler.",
            ],
        ]
        _, units, _ = gen._parse_classic_rows(rows, "GENEL MUHASEBE 10")
        self.assertEqual(units[0]["theme"], "Muhasebe Hakkında Genel Bilgiler")
        self.assertEqual(units[1]["theme"], "Muhasebe Süreci")

    def test_shard_and_rebuild_index_only(self) -> None:
        all_areas = sorted(gen.load_area_courses().keys())
        shards = [gen.apply_shard(all_areas, f"{i}/4") for i in range(4)]
        combined = [a for s in shards for a in s]
        self.assertEqual(len(combined), 61)
        self.assertEqual(len(set(combined)), 61)
        with self.assertRaises(ValueError):
            gen.apply_shard(all_areas, "4/4")

        sample_course = {
            "name": "DENEME 10",
            "model": "classic",
            "source": "https://meslek.meb.gov.tr/upload/dbf10/adalet.rar",
            "units": [{"theme": "Ünite 1", "hours": "10", "E": "Konu", "D": "Açıklar"}],
            "hash": SAMPLE_HASH,
            "formDate": "10.07.2025",
            "grade": "10",
            "schoolType": "MTAL",
            "year": "2026-2027",
            "revision": 1,
        }
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "areas").mkdir(parents=True)
            (out / "muhasebe.json").write_text(
                json.dumps({"schema": 1, "version": 1, "area": "Muhasebe ve Finansman", "courses": [sample_course]}),
                encoding="utf-8",
            )
            (out / "areas" / "adalet.json").write_text(
                json.dumps({"schema": 1, "version": 2, "area": "Adalet", "courses": [sample_course]}),
                encoding="utf-8",
            )
            idx = gen.rebuild_index_from_dir(out)
            self.assertEqual([a["slug"] for a in idx["areas"]], ["adalet", "muhasebe-ve-finansman"])
            self.assertEqual(idx["areas"][0]["version"], 2)
            self.assertEqual(idx["areas"][1]["file"], "muhasebe.json")

            mesem_html = '<a href="upload/dbf9_mem/bilisim_mem9.rar"><img alt="Bilişim Teknolojileri" /></a>'
            mesem_links = gen.parse_dbf_list_html(mesem_html, 9)
            self.assertEqual(len(mesem_links), 1)
            self.assertEqual(mesem_links[0].path, "/upload/dbf9_mem/bilisim_mem9.rar")

            (out / "areas" / "mesem").mkdir(parents=True)
            (out / "areas" / "mesem" / "bilisim-teknolojileri.json").write_text(
                json.dumps({
                    "schema": 1,
                    "version": 1,
                    "area": "Bilişim Teknolojileri",
                    "courses": [{**sample_course, "schoolType": "MESEM"}],
                }),
                encoding="utf-8",
            )
            m_idx = gen.rebuild_index_from_dir(out, school_type="MESEM")
            self.assertEqual(m_idx["areas"][0]["file"], "areas/mesem/bilisim-teknolojileri.json")
            self.assertTrue((out / "index_mesem.json").exists())

    def test_parse_mesem_docx_formats_and_grade_path(self) -> None:
        self.assertEqual(
            gen.infer_grade_from_path(Path("bilisim_mem9/11.sınıf/1.AÇIK KAYNAK.docx"), "9"),
            "11",
        )
        self.assertFalse(gen._is_valid_course_doc(Path("11.sınıf/~$TABELA.docx")))
        self.assertTrue(gen._is_valid_course_doc(Path("11.sınıf/TABELA.docx")))
        self.assertTrue(gen._is_valid_course_doc(Path("12.sınıf/MALİYET.doc")))

        # Format A: MODÜLLER + KAZANIM/BAŞARIM ÖLÇÜTLERİ
        modul_tables = [
            [
                ["MUHASEBEYE GİRİŞ"],
                ["MODÜLLER", "KONULAR", "KAZANIM SAYISI", "SÜRE"],
                ["", "", "Modülün", "Dersin", "Ders Saati", "Ağırlık (%)"],
                ["İş Güvenliği", "Temel kavramlar\nMeslek hastalıkları", "3", "2", "40/8", "11,1"],
                ["Defter ve Belgeler", "Ticari defterler\nTasdik işlemleri", "3", "1", "40 / 14", "88,9"],
                ["TOPLAM", "6", "3", "80/22", "100"],
            ],
            [
                ["KAZANIM", "BAŞARIM ÖLÇÜTLERİ"],
                ["A", "BİLGİ", "İş sağlığı kavramlarını açıklar."],
                ["", "BECERİ", "Güvenlik tedbirlerini alır."],
            ],
            [
                ["KAZANIM", "BAŞARIM ÖLÇÜTLERİ"],
                ["A", "BİLGİ", "Ticari defterleri sınıflandırır."],
            ],
        ]
        course_a = gen.parse_docx_tables(
            modul_tables,
            doc_name="MUHASEBEYE GİRİŞ",
            source_url="https://meslek.meb.gov.tr/upload/dbf9_mem/muhasebe_mem9.rar",
            grade="9",
            file_hash=SAMPLE_HASH,
            form_date="10.07.2025",
            school_type="MESEM",
        )
        self.assertEqual(course_a["name"], "MUHASEBEYE GİRİŞ 9")
        self.assertEqual(course_a["schoolType"], "MESEM")
        self.assertEqual(len(course_a["units"]), 2)
        self.assertEqual(course_a["units"][0]["hours"], "8")
        self.assertEqual(course_a["units"][1]["hours"], "14")
        self.assertIn("İş sağlığı kavramlarını açıklar.", course_a["units"][0]["D"])

        # Format B: DERSİN ADI + KAZANIM SAYISI VE SÜRE TABLOSU
        classic_docx_tables = [
            [
                ["DERSİN ADI", "GRAFİK VE CANLANDIRMA"],
                ["DERSİN SINIFI", "11. Sınıf"],
                ["KAZANIM SAYISI VE SÜRE TABLOSU", "ÖĞRENME BİRİMİ", "KAZANIM SAYISI", "DERS SAATİ", "ORAN (%)"],
                ["", "Görüntü İşleme", "10", "32", "50"],
                ["", "Maskeleme Teknikleri", "3", "32", "50"],
                ["TOPLAM", "13", "64", "100"],
            ],
            [
                ["ÖĞRENME BİRİMİ", "KONULAR", "ÖĞRENME BİRİMİ KAZANIMLARI"],
                ["Görüntü İşleme", "Temel Komutlar\nBoyutlandırma", "Temel komutları uygular.\nBoyut ayarı yapar."],
                ["Maskeleme Teknikleri", "Yeşil Perde\nRoto Brush", "Maskeleme katmanı oluşturur."],
                ["UYGULAMA FAALİYETLERİ/TEMRİNLER"],
                ["Görüntü İşleme", "1. Dosya yükler."],
            ],
        ]
        course_b = gen.parse_docx_tables(
            classic_docx_tables,
            doc_name="Grafik ve Canlandırma",
            source_url="https://meslek.meb.gov.tr/upload/dbf9_mem/bilisim_mem9.rar",
            grade="11",
            file_hash=SAMPLE_HASH,
            form_date="10.07.2025",
            school_type="MESEM",
        )
        self.assertEqual(course_b["name"], "GRAFİK VE CANLANDIRMA 11")
        self.assertEqual(course_b["grade"], "11")
        self.assertEqual(len(course_b["units"]), 2)
        self.assertIn("Temel Komutlar", course_b["units"][0]["E"])
        self.assertIn("Maskeleme katmanı oluşturur.", course_b["units"][1]["D"])


if __name__ == "__main__":
    unittest.main()
