import gc
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

import app as module


def make_pdf(pages):
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    for lines in pages:
        text = pdf.beginText(40, 800)
        for line in lines:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()
    output.seek(0)
    return output


def make_aligned_header_pdf():
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(40, 790, "CARRERA:")
    pdf.drawString(300, 790, "ASIGNATURA:")
    pdf.drawString(40, 777, "Programacion")
    pdf.drawString(300, 777, "Cultura Digital")
    for x, label in ((40, "PERIODO:"), (130, "SEMESTRE:"), (230, "GRUPO:"),
                     (300, "TURNO:"), (390, "PROFESOR:")):
        pdf.drawString(x, 755, label)
    for x, value in ((40, "2026-2027"), (130, "1"), (230, "101"),
                     (300, "Matutino"), (390, "Docente")):
        pdf.drawString(x, 742, value)
    pdf.drawString(40, 720, "1 1234567 Ana Perez")
    pdf.save()
    output.seek(0)
    return output


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_paths = module.INSTANCE, module.UPLOADS, module.DB_PATH
        module.INSTANCE = Path(self.temp.name)
        module.UPLOADS = module.INSTANCE / "uploads"
        module.UPLOADS.mkdir()
        module.DB_PATH = module.INSTANCE / "test.db"
        module.init_db()
        module.app.config["TESTING"] = True
        self.client = module.app.test_client()
        with module.connect() as con:
            con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES('Docente','test@example.invalid','hash')")
        con.close()
        with self.client.session_transaction() as session:
            session["teacher_id"] = 1
            session["teacher_name"] = "Docente"

    def tearDown(self):
        module.INSTANCE, module.UPLOADS, module.DB_PATH = self.old_paths
        gc.collect()
        self.temp.cleanup()

    def upload(self, pages):
        return self.client.post("/importar", data={"pdf": (make_pdf(pages), "lista original.pdf")})

    def pending(self):
        with self.client.session_transaction() as session:
            token = session["pending_import_token"]
        return token, json.loads((module.INSTANCE / f"preview_{token}.json").read_text(encoding="utf-8"))

    def form(self, token, data):
        fields = {"token": token, "action": "confirm"}
        for i, student in enumerate(data["students"]):
            for field in module.IMPORT_FIELDS:
                fields[f"{field}_{i}"] = str(student[field])
        return fields

    def test_extracts_independent_headers_and_keeps_incomplete_rows(self):
        self.upload([["Grupo: A1", "Materia: Matematicas", "1 1234567 Ana Perez", "2 Luis Lopez"]])
        token, pending = self.pending()
        students = pending["data"]["students"]
        self.assertEqual([(s["group"], s["subject"], s["control_number"], s["full_name"]) for s in students],
                         [("A1", "Matematicas", "1234567", "Ana Perez"), ("A1", "Matematicas", "", "Luis Lopez")])
        response = self.client.get("/importar/vista-previa")
        self.assertIn("Falta matrícula".encode(), response.data)
        self.assertIn(b"2 Luis Lopez", response.data)
        self.assertTrue(token)

    def test_corrects_incomplete_row_and_saves_without_subject(self):
        self.upload([["Grupo: A1", "1 Ana Perez"]])
        token, pending = self.pending()
        form = self.form(token, pending["data"])
        response = self.client.post("/importar/vista-previa", data=form)
        self.assertIn("Falta matrícula".encode(), response.data)
        self.assertIn(b"1 Ana Perez", response.data)
        form["control_number_0"] = "1234567"
        form["full_name_0"] = "Ana Maria Perez"
        response = self.client.post("/importar/vista-previa", data=form, follow_redirects=True)
        self.assertIn("Importación completada".encode(), response.data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT full_name FROM students").fetchone()[0], "Ana Maria Perez")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM subjects").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT filename FROM import_logs").fetchone()[0], "lista original.pdf")
        con.close()
        self.assertFalse((module.INSTANCE / f"preview_{token}.json").exists())
        self.assertEqual(list(module.UPLOADS.iterdir()), [])

    def test_deduplicates_without_overwriting_and_keeps_subjects(self):
        with module.connect() as con:
            con.execute("INSERT INTO school_groups(teacher_id,code,career,semester,shift,period) VALUES(1,'A1','','','','')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'ABC123',7,'Nombre existente')")
        con.close()
        self.upload([["Grupo: A1", "Materia: Historia", "1 abc123 Nombre del PDF",
                      "Materia: Ciencias", "1 abc123 Nombre del PDF"]])
        token, pending = self.pending()
        response = self.client.post("/importar/vista-previa", data=self.form(token, pending["data"]), follow_redirects=True)
        self.assertIn("Importación completada".encode(), response.data)
        with module.connect() as con:
            self.assertEqual(tuple(con.execute("SELECT full_name,list_number FROM students").fetchone()), ("Nombre existente", 7))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM students").fetchone()[0], 1)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM subjects").fetchone()[0], 2)
        con.close()

    def test_conflicting_duplicates_are_not_imported(self):
        self.upload([["Grupo: A1", "1 1234567 Ana Perez", "1 1234567 Otra Persona"]])
        token, pending = self.pending()
        response = self.client.post("/importar/vista-previa", data=self.form(token, pending["data"]))
        self.assertIn("misma matrícula".encode(), response.data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM students").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM import_logs").fetchone()[0], 0)
        con.close()

    def test_cancel_and_stale_preview(self):
        self.upload([["Grupo: A1", "1 1234567 Ana Perez"]])
        token, pending = self.pending()
        form = self.form(token, pending["data"])
        form["token"] = "stale"
        self.assertEqual(self.client.post("/importar/vista-previa", data=form).status_code, 302)
        form["token"] = token
        form["action"] = "cancel"
        response = self.client.post("/importar/vista-previa", data=form, follow_redirects=True)
        self.assertIn("Importación cancelada".encode(), response.data)
        self.assertEqual(list(module.UPLOADS.iterdir()), [])
        self.assertFalse((module.INSTANCE / f"preview_{token}.json").exists())
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM import_logs").fetchone()[0], 0)
        con.close()

    def test_scan_warning_and_invalid_pdf(self):
        output = io.BytesIO()
        pdf = canvas.Canvas(output)
        pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 40, 700)
        pdf.save()
        output.seek(0)
        response = self.client.post("/importar", data={"pdf": (output, "scan.pdf")})
        response = self.client.get(response.location, follow_redirects=True)
        self.assertIn(b"OCR", response.data)
        response = self.client.post("/importar", data={"pdf": (io.BytesIO(b"no es pdf"), "bad.pdf")}, follow_redirects=True)
        self.assertIn("No se pudo analizar el PDF".encode(), response.data)
        self.assertEqual(list(module.UPLOADS.iterdir()), [])

    def test_scanned_list_with_text_header_warns_about_ocr(self):
        output = io.BytesIO()
        pdf = canvas.Canvas(output)
        pdf.drawString(40, 800, "Grupo: A")
        pdf.drawImage(ImageReader(Image.new("RGB", (20, 20), "white")), 40, 700)
        pdf.save()
        output.seek(0)
        response = self.client.post("/importar", data={"pdf": (output, "scan.pdf")}, follow_redirects=True)
        self.assertIn(b"OCR", response.data)

    def test_multiple_pages_preserve_warnings_and_do_not_invent_new_subject(self):
        self.upload([["CARRERA: Sistemas ASIGNATURA: Redes",
                      "PERIODO: 2026 SEMESTRE: 1 GRUPO: A TURNO: Matutino PROFESOR: Docente PARCIAL: 1",
                      "1 1234567 Ana Perez"],
                     [],
                     ["GRUPO: B", "2 7654321 Luis Lopez"]])
        _, pending = self.pending()
        students = pending["data"]["students"]
        self.assertEqual((students[0]["subject"], students[0]["group"]), ("Redes", "A"))
        self.assertEqual((students[1]["subject"], students[1]["group"]), ("", "B"))
        self.assertEqual(students[1]["career"], "")
        self.assertIn("OCR", pending["data"]["warnings"][0])

    def test_extracts_metadata_from_aligned_institutional_headers(self):
        response = self.client.post(
            "/importar",
            data={"pdf": (make_aligned_header_pdf(), "lista.pdf")},
        )
        self.assertEqual(response.status_code, 302)
        _, pending = self.pending()
        student = pending["data"]["students"][0]
        self.assertEqual(
            (student["career"], student["subject"], student["period"], student["semester"],
             student["group"], student["shift"], student["teacher"]),
            ("Programacion", "Cultura Digital", "2026-2027", "1", "101", "Matutino", "Docente"),
        )
        self.assertEqual(pending["data"]["groups"][0]["student_count"], 1)

    def test_group_summary_counts_unique_students_and_keeps_source_rows(self):
        data = {"students": [
            {"group": "306", "career": "Programacion", "semester": "3", "shift": "Matutino",
             "period": "2026-2027", "subject": "Materia A", "control_number": "123", "full_name": "Ana"},
            {"group": "306", "career": "Programacion", "semester": "3", "shift": "Matutino",
             "period": "2026-2027", "subject": "Materia B", "control_number": "123", "full_name": "Ana"},
        ]}
        module.update_import_groups(data)
        group = data["groups"][0]
        self.assertEqual((group["student_count"], group["row_count"], group["subjects"]),
                         (1, 2, ["Materia A", "Materia B"]))

    def test_preview_groups_students_by_pdf_headers_and_keeps_unknown_group_visible(self):
        self.upload([["Grupo: A1", "Materia: Matematicas", "1 1234567 Ana Perez",
                      "Grupo: B2", "Materia: Historia", "1 7654321 Luis Lopez",
                      "Grupo:", "Materia:", "3 3333333 Maria Gomez"]])
        _,pending=self.pending()
        groups=pending["data"]["groups"]
        self.assertEqual([(group["code"],group["student_count"],group["student_indexes"])
                          for group in groups],
                         [("A1",1,[0]),("B2",1,[1]),("",1,[2])])
        self.assertEqual(groups[0]["subjects"],["Matematicas"])
        self.assertEqual(groups[1]["subjects"],["Historia"])
        self.assertEqual(groups[2]["subjects"],[])
        response=self.client.get("/importar/vista-previa")
        self.assertIn(b"2 grupos con nombre detectado",response.data)
        self.assertIn(b"GRUPO A1",response.data)
        self.assertIn(b"GRUPO B2",response.data)
        self.assertIn(b"GRUPO SIN DETECTAR",response.data)
        self.assertLess(response.data.index(b"Ana Perez"),response.data.index(b"Luis Lopez"))
        self.assertLess(response.data.index(b"Luis Lopez"),response.data.index(b"Maria Gomez"))
        self.assertIn(b"name=\"group_2\" value=\"\"",response.data)

    def test_import_saves_students_under_their_detected_groups(self):
        self.upload([["Grupo: A1", "Materia: Matematicas", "1 1234567 Ana Perez",
                      "Grupo: B2", "Materia: Historia", "1 7654321 Luis Lopez"]])
        token,pending=self.pending()
        response=self.client.post("/importar/vista-previa",
                                  data=self.form(token,pending["data"]),follow_redirects=True)
        self.assertIn("Importación completada: 2 grupos".encode(),response.data)
        with module.connect() as con:
            rows=con.execute("""SELECT g.code,s.full_name FROM students s
                JOIN school_groups g ON g.id=s.group_id ORDER BY g.code""").fetchall()
            subjects=con.execute("""SELECT g.code,sub.name FROM subjects sub
                JOIN school_groups g ON g.id=sub.group_id ORDER BY g.code""").fetchall()
        self.assertEqual([tuple(row) for row in rows],[("A1","Ana Perez"),("B2","Luis Lopez")])
        self.assertEqual([tuple(row) for row in subjects],[("A1","Matematicas"),("B2","Historia")])

    def test_replacing_preview_cleans_old_files(self):
        self.upload([["Grupo: A", "1 1234567 Ana Perez"]])
        first, _ = self.pending()
        self.upload([["Grupo: B", "1 7654321 Luis Lopez"]])
        second, _ = self.pending()
        self.assertNotEqual(first, second)
        self.assertFalse((module.INSTANCE / f"preview_{first}.json").exists())
        self.assertEqual(list(module.UPLOADS.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
