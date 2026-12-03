import gc
import io
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import pdfplumber
from reportlab.lib.units import mm
from werkzeug.datastructures import MultiDict
from werkzeug.security import generate_password_hash

import app as module


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.old_db=module.DB_PATH
        module.DB_PATH=Path(self.temp.name)/"test.db"
        module.init_db()
        module.app.config["TESTING"]=True
        self.client=module.app.test_client()
        with module.connect() as con:
            con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                        ("Docente & Perez","teacher@example.invalid",generate_password_hash("password123")))
            con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                        ("Otro","other@example.invalid",generate_password_hash("password123")))
            con.execute("INSERT INTO school_groups(teacher_id,code) VALUES(1,'A1')")
            con.execute("INSERT INTO subjects(group_id,name) VALUES(1,'Ciencia & Arte')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'1001',1,'Ana & Perez')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'1002',2,'Luis Lopez')")
            rows=[(1,1,"2024-12-30","Presente"),(1,1,"2025-01-01","Falta"),
                  (1,1,"2025-01-05","Retardo"),(1,2,"2025-01-06","Justificada"),
                  (1,2,"2024-02-29","Presente")]
            con.executemany("INSERT INTO attendance(subject_id,student_id,day,status) VALUES(?,?,?,?)",rows)
        con.close()
        self.client.post("/login",data={"email":"teacher@example.invalid","password":"password123"})

    def tearDown(self):
        module.DB_PATH=self.old_db
        gc.collect()
        self.temp.cleanup()

    def pdf(self,url):
        response=self.client.get(url)
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.mimetype,"application/pdf")
        self.assertEqual(response.headers["Cache-Control"],"private, no-store")
        self.assertIn("CECY_ASISTE_",response.headers["Content-Disposition"])
        return pdfplumber.open(io.BytesIO(response.data))

    def test_date_filters_and_invalid_periods(self):
        cases=[
            ({"filtro":"dia","fecha":"2025-01-01"},("2025-01-01","2025-01-01")),
            ({"filtro":"semana","fecha":"2025-01-01"},("2024-12-30","2025-01-05")),
            ({"filtro":"mes","fecha":"2024-02-12"},("2024-02-01","2024-02-29")),
            ({"filtro":"periodo","desde":"2025-01-01","hasta":"2025-01-06"},("2025-01-01","2025-01-06")),
            ({"filtro":"periodo","desde":"2025-01-01"},("2025-01-01","")),
            ({"filtro":"periodo","hasta":"2025-01-06"},("","2025-01-06")),
            ({"filtro":"todos","desde":"2025-01-01","hasta":"2025-01-06"},("","")),
            ({"desde":"2025-01-01"},("2025-01-01","")),
        ]
        for args,expected in cases:
            with self.subTest(args=args): self.assertEqual(module.report_dates(MultiDict(args)),expected)
        for args in ({"filtro":"dia","fecha":"2025-02-29"},
                     {"filtro":"periodo","desde":"2025-03-01","hasta":"2025-02-01"},
                     {"filtro":"periodo"},
                     {"filtro":"otro"}):
            with self.subTest(args=args), self.assertRaises(ValueError): module.report_dates(MultiDict(args))

    def test_report_contains_real_statistics_and_empty_dates(self):
        with self.pdf("/imprimir/1?formato=detallado&filtro=semana&fecha=2025-01-01") as pdf:
            text="\n".join(page.extract_text() for page in pdf.pages)
        for expected in ("Docente & Perez","Ciencia & Arte","A1","2024-12-30 al 2025-01-05",
                         "Registros: 3","Presentes: 1","Faltas: 1","Retardos: 1",
                         "Justificadas: 0","33.3%","Ana & Perez","Luis Lopez","Firma del docente","CECY_ASISTE"):
            self.assertIn(expected,text)
        self.assertNotIn("2025-01-06",text)
        with self.pdf("/imprimir/1?formato=lista&filtro=dia&fecha=2026-01-01") as pdf:
            text="\n".join(page.extract_text() for page in pdf.pages)
        self.assertIn("Registros: 0",text)
        self.assertIn("Sin registros",text)
        self.assertIn("Ana & Perez",text)

    def test_real_filters_legacy_links_and_access(self):
        with self.pdf("/imprimir/1?formato=lista&filtro=mes&fecha=2024-02-12") as pdf:
            text="\n".join(page.extract_text() for page in pdf.pages)
        self.assertIn("2024-02-01 al 2024-02-29",text)
        self.assertIn("Registros: 1",text)
        for fmt in ("moderno","cecytem"):
            with self.pdf(f"/imprimir/1?formato={fmt}&desde=2025-01-01&hasta=2025-01-01") as pdf:
                self.assertIn("Registros: 1",pdf.pages[0].extract_text())
        options=self.client.get("/reportes/1?desde=2025-01-01")
        self.assertIn(b'value="periodo" selected',options.data)
        with self.pdf("/imprimir/1?formato=lista&filtro=periodo&desde=2025-01-01") as pdf:
            self.assertIn("Registros: 3",pdf.pages[0].extract_text())
        response=self.client.get("/imprimir/1?formato=detallado&filtro=periodo&desde=2025-03-01&hasta=2025-02-01",follow_redirects=True)
        self.assertIn("fecha inicial".encode(),response.data)
        self.assertIn(b'value="detallado" selected',response.data)
        self.assertIn(b'value="periodo" selected',response.data)
        self.assertIn(b'value="2025-03-01"',response.data)
        self.assertIn(b'value="2025-02-01"',response.data)
        self.client.get("/salir")
        self.client.post("/login",data={"email":"other@example.invalid","password":"password123"})
        self.assertEqual(self.client.get("/reportes/1").status_code,404)
        self.assertEqual(self.client.get("/imprimir/1").status_code,404)

    def test_large_reports_keep_text_within_margins_and_readable(self):
        with module.connect() as con:
            for i in range(3,43):
                con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,?,?,?)",
                            (str(1000+i),i,f"Alumno de prueba con nombre extenso {i}"))
            start=date(2025,2,1)
            con.executemany("INSERT INTO attendance(subject_id,student_id,day,status) VALUES(1,1,?,?)",
                            [((start+timedelta(days=i)).isoformat(),"Presente") for i in range(32)])
        con.close()
        for fmt in ("lista","detallado"):
            with self.subTest(formato=fmt), self.pdf(f"/imprimir/1?formato={fmt}&filtro=periodo&desde=2025-02-01&hasta=2025-03-04") as pdf:
                self.assertGreater(len(pdf.pages),1)
                text="\n".join(page.extract_text() for page in pdf.pages)
                self.assertIn("Registros: 32",text)
                self.assertIn("Alumno de prueba con nombre extenso 42",text)
                self.assertIn("Firma del docente",text)
                self.assertIn("01/02",text)
                self.assertIn("04/03",text)
                self.assertNotIn("Fechas ",text)
                self.assertEqual(module.STATUS_SYMBOLS["Presente"],"•")
                self.assertGreater(pdf.pages[0].width,700)
                for page in pdf.pages:
                    for char in page.chars:
                        self.assertGreaterEqual(char["x0"],11*mm)
                        self.assertLessEqual(char["x1"],page.width-11*mm)
                        self.assertGreaterEqual(char["top"],8*mm)
                        self.assertLessEqual(char["bottom"],page.height-6*mm)
                        self.assertGreaterEqual(char["size"],8)


if __name__=="__main__":
    unittest.main()
