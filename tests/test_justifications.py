import gc
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from reportlab.pdfgen import canvas
from werkzeug.security import generate_password_hash

import app as module


def image_bytes(fmt):
    output = io.BytesIO()
    Image.new("RGB", (4, 4), "white").save(output, format=fmt)
    return output.getvalue()


def pdf_bytes():
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    pdf.drawString(40, 800, "Comprobante de prueba")
    pdf.showPage()
    pdf.save()
    return output.getvalue()


class JustificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.old_db = module.DB_PATH
        module.DB_PATH = Path(self.temp.name) / "test.db"
        module.init_db()
        module.app.config["TESTING"] = True
        self.client = module.app.test_client()
        with module.connect() as con:
            for name in ("Docente", "Otro"):
                con.execute("INSERT INTO teachers(full_name,email,password_hash) VALUES(?,?,?)",
                            (name, f"{name.lower()}@example.invalid", generate_password_hash("password123")))
            con.execute("INSERT INTO school_groups(teacher_id,code) VALUES(1,'A'),(2,'B')")
            con.execute("INSERT INTO subjects(group_id,name) VALUES(1,'Matematicas'),(2,'Historia')")
            con.execute("INSERT INTO students(group_id,control_number,list_number,full_name) VALUES(1,'123',1,'Ana'),(2,'456',1,'Luis')")
            con.execute("INSERT INTO attendance(subject_id,student_id,day,status) VALUES(1,1,'2026-03-04','Falta')")
        con.close()
        self.login("docente")

    def tearDown(self):
        module.DB_PATH = self.old_db
        gc.collect()
        self.temp.cleanup()

    def login(self, name):
        self.client.post("/login", data={"email":f"{name}@example.invalid","password":"password123"})

    def token(self):
        self.client.get("/justificantes/nuevo?subject_id=1")
        with self.client.session_transaction() as session:
            return session["csrf_token"]

    def create(self, content, filename="prueba.png", **overrides):
        fields={"csrf_token":self.token(),"subject_id":"1","student_id":"1","day":"2026-03-04",
                "document":(io.BytesIO(content),filename)}
        fields.update(overrides)
        return self.client.post("/justificantes/nuevo",data=fields,follow_redirects=True)

    def test_create_approve_history_and_no_attendance_change(self):
        content=image_bytes("PNG")
        response=self.create(content)
        self.assertIn("Justificante registrado".encode(),response.data)
        self.assertIn(b"Pendiente",response.data)
        self.assertEqual(self.client.get("/justificantes/1/archivo").data,content)
        download=self.client.get("/justificantes/1/archivo")
        self.assertEqual(download.headers["X-Content-Type-Options"],"nosniff")
        self.assertIn("no-store",download.headers["Cache-Control"])
        response=self.client.post("/justificantes/1/estado",
            data={"csrf_token":self.token(),"status":"Aprobado"},follow_redirects=True)
        self.assertIn(b"Aprobado",response.data)
        self.assertIn(b"Docente",response.data)
        self.assertIn(b"Pendiente",response.data)
        history=self.client.get("/historial/1")
        self.assertIn(b"Aprobado",history.data)
        self.assertIn(b"just-1",history.data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM attendance").fetchone()[0],"Falta")
            changes=con.execute("SELECT previous_status,new_status,teacher_id FROM justification_changes ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in changes],[(None,"Pendiente",1),("Pendiente","Aprobado",1)])
        con.close()
        self.client.get("/salir")
        self.login("docente")
        self.assertEqual(self.client.get("/justificantes/1/archivo").data,content)
        self.client.post("/justificantes/1/estado",data={"csrf_token":self.token(),"status":"Rechazado"})
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM attendance").fetchone()[0],"Falta")
            self.assertEqual(con.execute("SELECT new_status FROM justification_changes ORDER BY id DESC LIMIT 1").fetchone()[0],"Rechazado")
        con.close()

    def test_attendance_changes_only_after_explicit_confirmation(self):
        self.create(image_bytes("PNG"))
        self.client.post("/justificantes/1/estado",data={"csrf_token":self.token(),"status":"Aprobado"})
        data={"day":"2026-03-04","status_1":"Justificada","note_1":"","action":"review"}
        self.client.post("/asistencia/1",data=data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM attendance").fetchone()[0],"Falta")
        con.close()
        data["action"]="confirm"
        self.client.post("/asistencia/1",data=data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM attendance").fetchone()[0],"Justificada")
        con.close()
        history=self.client.get("/historial/1")
        self.assertIn(b"Justificada",history.data)
        self.assertIn(b"Aprobado",history.data)

    def test_supported_files_and_invalid_content_or_size(self):
        self.assertIn(b"registrado",self.create(pdf_bytes(),"prueba.pdf").data)
        self.assertIn(b"registrado",self.create(image_bytes("JPEG"),"prueba.jpg").data)
        self.assertIn(b"registrado",self.create(image_bytes("JPEG"),"prueba.jpeg").data)
        self.assertIn(b"extensi",self.create(image_bytes("PNG"),"prueba.jpg").data)
        self.assertIn(b"PDF, JPG o PNG",self.create(b"texto","prueba.txt").data)
        self.assertIn(b"comprobante",self.create(b"","prueba.pdf").data)
        self.assertIn(b"PDF",self.create(b"%PDF-no valido","prueba.pdf").data)
        self.assertIn(b"10 MB",self.create(b"x"*(module.JUSTIFICATION_MAX_BYTES+1),"grande.pdf").data)
        with module.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM justifications").fetchone()[0],3)
        con.close()

    def test_exactly_ten_megabytes_is_accepted(self):
        image=image_bytes("PNG")
        content=image+b"\0"*(module.JUSTIFICATION_MAX_BYTES-len(image))
        self.assertIn(b"registrado",self.create(content).data)
        self.assertEqual(len(self.client.get("/justificantes/1/archivo").data),module.JUSTIFICATION_MAX_BYTES)

    def test_access_csrf_and_group_validation(self):
        self.create(image_bytes("PNG"))
        self.assertEqual(self.client.post("/justificantes/1/estado",data={"status":"Aprobado"}).status_code,400)
        self.assertEqual(self.client.post("/justificantes/1/estado",data={"csrf_token":self.token(),"status":"Invalido"}).status_code,400)
        response=self.create(image_bytes("PNG"),student_id="2")
        self.assertIn(b"alumno de este grupo",response.data)
        response=self.create(image_bytes("PNG"),day="2026-02-31")
        self.assertIn("fecha válida".encode(),response.data)
        self.client.get("/salir")
        self.login("otro")
        self.assertEqual(self.client.get("/justificantes/1/archivo").status_code,404)
        self.client.get("/justificantes/nuevo?subject_id=2")
        with self.client.session_transaction() as session:
            token=session["csrf_token"]
        self.assertEqual(self.client.post("/justificantes/1/estado",data={"csrf_token":token,"status":"Aprobado"}).status_code,404)
        self.assertEqual(self.client.get("/justificantes/nuevo?subject_id=1").status_code,404)
        self.assertNotIn(b"prueba.png",self.client.get("/justificantes").data)
        self.client.get("/salir")
        self.assertEqual(self.client.get("/justificantes/1/archivo").status_code,302)


if __name__ == "__main__":
    unittest.main()
